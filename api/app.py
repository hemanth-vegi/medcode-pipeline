"""FastAPI ICD-10-CM validation, HCPCS lookup, Claim Scrubber, and Web UI service."""

from __future__ import annotations

import csv
import io
import os
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from api.observability import (
    CLAIMS_SCRUBBED_TOTAL,
    CODE_FIRST_VIOLATIONS_TOTAL,
    EXCLUDES1_CONFLICTS_TOTAL,
    FTS_SEARCH_DURATION_SECONDS,
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_TOTAL,
    HYBRID_SEARCH_DURATION_SECONDS,
    REGISTRY,
    configure_json_logging,
    get_trace_context,
    get_tracer,
    refresh_dataset_gauges,
    setup_telemetry,
)
from scraper.config import DEFAULT_DB_PATH
from scraper.db import (
    get_table_counts,
    lookup_hcpcs_code,
    lookup_icd10_code,
    query_fy2027_changes,
    search_hcpcs,
    search_icd10_fts,
    search_terminology,
    validate_icd10_batch,
)
from scraper.hybrid_search import hybrid_search_icd10
from scraper.quality import run_health_check
from scraper.scrubber import (
    get_scrubbed_csv_fieldnames,
    scrub_claim,
    scrub_csv_rows,
    split_code_field,
)

_access_logger = configure_json_logging()

_VALID_CHANGE_TYPES = frozenset({"ADDED", "DELETED", "REVISED"})
_STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"
_MAX_CSV_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB safety limit
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def get_db_path() -> Path:
    """Resolve the active SQLite database path from `MEDCODE_DB_PATH`."""
    return Path(os.environ.get("MEDCODE_DB_PATH", str(DEFAULT_DB_PATH)))


def _open_readonly_db() -> sqlite3.Connection:
    """Open a read-only SQLite connection or raise HTTP 503 if missing."""
    db_path = get_db_path()
    if not db_path.exists():
        raise HTTPException(
            status_code=503,
            detail={
                "error": "database_unavailable",
                "message": f"SQLite database not found at {db_path}.",
            },
        )
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def get_db() -> Iterator[sqlite3.Connection]:
    """Open a read-only SQLite connection for each request."""
    conn = _open_readonly_db()
    try:
        yield conn
    finally:
        conn.close()


_DB_DEP = Depends(get_db)
_FILE_DEP = File(...)


class HealthResponse(BaseModel):
    status: str
    db_path: str
    db_exists: bool
    table_counts: dict[str, int]


class FY2027ChangeItem(BaseModel):
    code: str
    change_type: str
    description: str
    section_context: str


class ICD10DetailResponse(BaseModel):
    valid: bool
    code: str
    code_nodot: str
    is_billable: bool
    short_description: str
    long_description: str
    chapter_desc: str
    includes: str
    inclusion_terms: str
    excludes1: str
    excludes2: str
    code_first: str
    use_additional_code: str
    fy2027_changes: list[FY2027ChangeItem]
    fetched_at: str


class BatchValidateRequest(BaseModel):
    codes: list[str] = Field(..., min_length=1, max_length=500)


class BatchValidateItem(BaseModel):
    input_code: str
    normalized_code: str | None
    valid: bool
    is_billable: bool
    warning: str | None
    description: str | None


class BatchValidateResponse(BaseModel):
    total: int
    valid_count: int
    billable_count: int
    results: list[BatchValidateItem]


class ICD10SearchItem(BaseModel):
    code: str
    code_nodot: str
    is_billable: bool
    short_description: str
    long_description: str
    chapter_desc: str
    inclusion_terms: str
    excludes1: str = ""
    excludes2: str = ""


class ICD10SearchResponse(BaseModel):
    query: str
    billable_only: bool
    total: int
    limit: int
    offset: int
    results: list[ICD10SearchItem]


class HybridSearchItem(BaseModel):
    code: str
    code_nodot: str
    billable: bool
    short_description: str
    long_description: str
    chapter_desc: str
    excludes1: str = ""
    excludes2: str = ""
    rrf_score: float
    match_reasons: list[str]


class HybridSearchResponse(BaseModel):
    query: str
    normalized_query: str
    corrected_terms: list[str]
    expanded_terms: list[str]
    billable_only: bool
    total: int
    latency_ms: float
    items: list[HybridSearchItem]


class HCPCSDetailResponse(BaseModel):
    valid: bool
    code: str
    description: str
    fetched_at: str


class HCPCSSearchItem(BaseModel):
    code: str
    description: str
    fetched_at: str


class HCPCSSearchResponse(BaseModel):
    query: str
    total: int
    limit: int
    offset: int
    results: list[HCPCSSearchItem]


class FY2027ChangesResponse(BaseModel):
    change_type: str | None
    prefix: str | None
    total: int
    limit: int
    offset: int
    results: list[FY2027ChangeItem]


class MappedICD10Code(BaseModel):
    code: str
    is_billable: bool | None
    official_description: str | None


class TerminologySearchItem(BaseModel):
    primary_name: str
    consumer_name: str
    synonyms: str
    mapped_icd10_codes: list[MappedICD10Code]


class TerminologySearchResponse(BaseModel):
    query: str
    total: int
    results: list[TerminologySearchItem]


class ClaimScrubRequest(BaseModel):
    icd10_codes: list[str] = Field(default_factory=list, max_length=200)
    hcpcs_codes: list[str] = Field(default_factory=list, max_length=200)


app = FastAPI(
    title="medcode-pipeline API",
    description=(
        "Fast ICD-10-CM FY 2027 validation, HCPCS Level II catalog search, "
        "pairwise Excludes1 claim scrubbing, FTS5 search, FY 2027 addenda "
        "tracking, and interactive web dashboard."
    ),
    version="3.0.0",
)


def _resolve_route_template(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    return "unmatched"


@app.middleware("http")
async def observability_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Record low-cardinality HTTP metrics, access logs, and X-Trace-Id header."""
    start = time.perf_counter()
    status_code = 500
    response: Response | None = None
    try:
        response = await call_next(request)
        status_code = response.status_code
        trace_id, _ = get_trace_context()
        if trace_id:
            response.headers["X-Trace-Id"] = trace_id
        return response
    finally:
        duration_sec = time.perf_counter() - start
        route = _resolve_route_template(request)
        if request.url.path != "/metrics" and route != "/metrics":
            HTTP_REQUESTS_TOTAL.labels(
                method=request.method,
                route=route,
                status_code=str(status_code),
            ).inc()
            HTTP_REQUEST_DURATION_SECONDS.labels(
                method=request.method,
                route=route,
            ).observe(duration_sec)
            _access_logger.info(
                "http_request",
                extra={
                    "method": request.method,
                    "route": route,
                    "status_code": status_code,
                    "duration_ms": round(duration_sec * 1000.0, 3),
                },
            )


def _sanitize_download_name(filename: str | None) -> str:
    raw = Path(filename or "claims.csv").name
    cleaned = _SAFE_FILENAME_RE.sub("_", raw).strip("._") or "claims.csv"
    if not cleaned.lower().endswith(".csv"):
        cleaned = f"{cleaned}.csv"
    if cleaned.startswith("scrubbed_"):
        return cleaned
    return f"scrubbed_{cleaned}"


@app.get("/", include_in_schema=False)
def serve_dashboard() -> FileResponse:
    """Serve the self-contained interactive medcode-pipeline Web UI."""
    if not _STATIC_INDEX_PATH.exists():
        raise HTTPException(
            status_code=500,
            detail={
                "error": "ui_missing",
                "message": f"Static UI file not found at {_STATIC_INDEX_PATH}.",
            },
        )
    return FileResponse(
        _STATIC_INDEX_PATH,
        media_type="text/html; charset=utf-8",
        headers={
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
        },
    )


@app.get("/health", response_model=HealthResponse, tags=["system"])
def health_check() -> HealthResponse:
    """Report service health, SQLite availability, and table row counts."""
    db_path = get_db_path()
    if not db_path.exists():
        return HealthResponse(
            status="degraded",
            db_path=str(db_path),
            db_exists=False,
            table_counts={},
        )

    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        counts = get_table_counts(conn)
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "database_error",
                "message": str(exc),
            },
        ) from exc
    finally:
        conn.close()

    return HealthResponse(
        status="ok",
        db_path=str(db_path),
        db_exists=True,
        table_counts=counts,
    )


@app.get("/metrics", tags=["system"])
def prometheus_metrics() -> Response:
    """Expose Prometheus metrics for scraping, refreshing dataset gauges read-only."""
    refresh_dataset_gauges(get_db_path())
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.get("/v1/health/quality", tags=["system"])
def health_quality(
    conn: sqlite3.Connection = _DB_DEP,
) -> dict[str, Any]:
    """Run the automated Data Health & Quality Gate against the active SQLite DB."""
    return run_health_check(conn, output_path=None)


# Register static /v1/icd10/search and /v1/icd10/validate-batch BEFORE /v1/icd10/{code}.
@app.get("/v1/icd10/search", response_model=ICD10SearchResponse, tags=["icd10"])
def search_icd10(
    q: str = Query(..., min_length=1, description="Free-text FTS5 search query."),
    billable_only: bool = Query(False, description="Restrict results to billable codes."),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    conn: sqlite3.Connection = _DB_DEP,
) -> ICD10SearchResponse:
    """Full-text search across ICD-10-CM FY 2027 descriptions and inclusion terms."""
    fts_start = time.perf_counter()
    try:
        with get_tracer().start_as_current_span("sqlite.fts5_search") as span:
            span.set_attribute("query_len", len(q))
            span.set_attribute("billable_only", billable_only)
            total, rows = search_icd10_fts(
                conn,
                query=q,
                billable_only=billable_only,
                limit=limit,
                offset=offset,
            )
            span.set_attribute("result_count", total)
    except sqlite3.OperationalError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "fts_index_unavailable",
                "message": (
                    f"FTS5 search index unavailable ({exc}). Run `python main.py --build-index`."
                ),
            },
        ) from exc
    finally:
        FTS_SEARCH_DURATION_SECONDS.observe(time.perf_counter() - fts_start)

    return ICD10SearchResponse(
        query=q,
        billable_only=billable_only,
        total=total,
        limit=limit,
        offset=offset,
        results=[ICD10SearchItem(**r) for r in rows],
    )


@app.get("/v1/icd10/hybrid-search", response_model=HybridSearchResponse, tags=["icd10"])
def search_icd10_hybrid(
    q: str = Query(
        ...,
        min_length=1,
        description="Clinical, lay-symptom, or typo-tolerant hybrid RRF search query.",
    ),
    billable_only: bool = Query(False, description="Restrict results to billable codes."),
    limit: int = Query(10, ge=1, le=100),
    conn: sqlite3.Connection = _DB_DEP,
) -> HybridSearchResponse:
    """3-signal Hybrid Clinical Search (FTS5 BM25 + Terminology Bridge + Trigram Typo RRF)."""
    hybrid_start = time.perf_counter()
    try:
        with get_tracer().start_as_current_span("search.hybrid_rrf") as span:
            span.set_attribute("query_len", len(q))
            span.set_attribute("billable_only", billable_only)
            payload = hybrid_search_icd10(
                conn,
                query=q,
                billable_only=billable_only,
                limit=limit,
            )
            span.set_attribute("result_count", len(payload["items"]))
            span.set_attribute("corrected_count", len(payload["corrected_terms"]))
            span.set_attribute("expanded_count", len(payload["expanded_terms"]))
    finally:
        HYBRID_SEARCH_DURATION_SECONDS.observe(time.perf_counter() - hybrid_start)

    return HybridSearchResponse(
        query=payload["query"],
        normalized_query=payload["normalized_query"],
        corrected_terms=payload["corrected_terms"],
        expanded_terms=payload["expanded_terms"],
        billable_only=payload["billable_only"],
        total=payload["total"],
        latency_ms=payload["latency_ms"],
        items=[HybridSearchItem(**item) for item in payload["items"]],
    )


@app.post(
    "/v1/icd10/validate-batch",
    response_model=BatchValidateResponse,
    tags=["icd10"],
)
def validate_batch(
    payload: BatchValidateRequest,
    conn: sqlite3.Connection = _DB_DEP,
) -> BatchValidateResponse:
    """Validate up to 500 ICD-10-CM codes (dotted or dotless) in one request."""
    rows = validate_icd10_batch(conn, payload.codes)
    valid_count = sum(1 for r in rows if r["valid"])
    billable_count = sum(1 for r in rows if r["is_billable"])
    return BatchValidateResponse(
        total=len(rows),
        valid_count=valid_count,
        billable_count=billable_count,
        results=[BatchValidateItem(**r) for r in rows],
    )


@app.get("/v1/icd10/{code}", response_model=ICD10DetailResponse, tags=["icd10"])
def get_icd10_code(
    code: str,
    conn: sqlite3.Connection = _DB_DEP,
) -> ICD10DetailResponse:
    """Validate and return FY 2027 clinical rules for a single ICD-10-CM code."""
    record = lookup_icd10_code(conn, code)
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "code_not_found",
                "code": code,
                "message": f"ICD-10-CM code '{code}' was not found in FY 2027 rules.",
            },
        )
    return ICD10DetailResponse(**record)


# Register static /v1/hcpcs/search BEFORE /v1/hcpcs/{code}.
@app.get("/v1/hcpcs/search", response_model=HCPCSSearchResponse, tags=["hcpcs"])
def search_hcpcs_codes(
    q: str = Query(..., min_length=1, description="HCPCS code prefix or description keyword."),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    conn: sqlite3.Connection = _DB_DEP,
) -> HCPCSSearchResponse:
    """Search the HCPCS Level II billing catalog by code or keyword."""
    total, rows = search_hcpcs(conn, query=q, limit=limit, offset=offset)
    return HCPCSSearchResponse(
        query=q,
        total=total,
        limit=limit,
        offset=offset,
        results=[HCPCSSearchItem(**r) for r in rows],
    )


@app.get("/v1/hcpcs/{code}", response_model=HCPCSDetailResponse, tags=["hcpcs"])
def get_hcpcs_code(
    code: str,
    conn: sqlite3.Connection = _DB_DEP,
) -> HCPCSDetailResponse:
    """Look up a single HCPCS Level II billing code."""
    record = lookup_hcpcs_code(conn, code)
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "code_not_found",
                "code": code,
                "message": f"HCPCS code '{code}' was not found in hcpcs_billing.",
            },
        )
    return HCPCSDetailResponse(**record)


@app.post("/v1/claims/scrub", tags=["claims"])
def scrub_single_claim(
    payload: ClaimScrubRequest,
    conn: sqlite3.Connection = _DB_DEP,
) -> dict[str, Any]:
    """Audit a single claim for unknown, deleted FY 2027, header, and Excludes1 errors."""
    has_icd = any(c and c.strip() for c in payload.icd10_codes)
    has_hcpcs = any(c and c.strip() for c in payload.hcpcs_codes)
    if not has_icd and not has_hcpcs:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "empty_claim",
                "message": "Provide at least one ICD-10-CM or HCPCS code to scrub.",
            },
        )
    with get_tracer().start_as_current_span("scrubber.scrub_claim") as span:
        result = scrub_claim(
            conn,
            icd10_codes=payload.icd10_codes,
            hcpcs_codes=payload.hcpcs_codes,
        )
        claim_status = result["claim_status"]
        excludes1_conflicts = len(result.get("conflicts", []))
        code_first_violations = sum(
            1 for iss in result.get("issues", []) if iss.get("rule") == "CODE_FIRST_VIOLATION"
        )
        denial_risk_score = int(result.get("denial_risk_score", 0))
        span.set_attribute("icd10_count", len(payload.icd10_codes))
        span.set_attribute("hcpcs_count", len(payload.hcpcs_codes))
        span.set_attribute("claim_status", claim_status)
        span.set_attribute("error_count", result["error_count"])
        span.set_attribute("excludes1_conflicts", excludes1_conflicts)
        span.set_attribute("code_first_violations", code_first_violations)
        span.set_attribute("denial_risk_score", denial_risk_score)

    CLAIMS_SCRUBBED_TOTAL.labels(claim_status=claim_status).inc()
    if excludes1_conflicts > 0:
        EXCLUDES1_CONFLICTS_TOTAL.inc(excludes1_conflicts)
    if code_first_violations > 0:
        CODE_FIRST_VIOLATIONS_TOTAL.inc(code_first_violations)

    return result


def _scrub_csv_in_worker(
    text: str,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Parse and scrub CSV rows inside a single worker thread with its own DB connection."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "icd10_codes" not in reader.fieldnames:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "missing_columns",
                "message": (
                    "CSV must contain an 'icd10_codes' header column "
                    "(recommended: claim_id,icd10_codes,hcpcs_codes)."
                ),
            },
        )

    conn = _open_readonly_db()
    try:
        fieldnames = get_scrubbed_csv_fieldnames(reader.fieldnames)
        audited_rows: list[dict[str, Any]] = []
        tracer = get_tracer()
        for row in reader:
            icd_count = len(split_code_field(row.get("icd10_codes", "")))
            hcpcs_count = len(split_code_field(row.get("hcpcs_codes", "")))
            with tracer.start_as_current_span("scrubber.scrub_claim") as span:
                out_row = scrub_csv_rows(conn, [row])[0]
                claim_status = str(out_row["claim_status"])
                error_count = int(out_row["error_count"])
                conflicts_text = str(out_row.get("conflicts") or "")
                excludes1_conflicts = len(
                    [part for part in conflicts_text.split(";") if part.strip()]
                )
                issue_summary_text = str(out_row.get("issue_summary") or "")
                code_first_violations = issue_summary_text.count("CODE_FIRST_VIOLATION:")
                denial_risk_score = int(out_row.get("denial_risk_score", 0))
                span.set_attribute("icd10_count", icd_count)
                span.set_attribute("hcpcs_count", hcpcs_count)
                span.set_attribute("claim_status", claim_status)
                span.set_attribute("error_count", error_count)
                span.set_attribute("excludes1_conflicts", excludes1_conflicts)
                span.set_attribute("code_first_violations", code_first_violations)
                span.set_attribute("denial_risk_score", denial_risk_score)
            CLAIMS_SCRUBBED_TOTAL.labels(claim_status=claim_status).inc()
            if excludes1_conflicts > 0:
                EXCLUDES1_CONFLICTS_TOTAL.inc(excludes1_conflicts)
            if code_first_violations > 0:
                CODE_FIRST_VIOLATIONS_TOTAL.inc(code_first_violations)
            audited_rows.append(out_row)
    finally:
        conn.close()
    return fieldnames, audited_rows


@app.post("/v1/claims/scrub-csv", tags=["claims"])
async def scrub_claims_csv(
    file: UploadFile = _FILE_DEP,
) -> Response:
    """Upload a claims CSV and return an audited CSV attachment."""
    raw_bytes = await file.read(_MAX_CSV_UPLOAD_BYTES + 1)
    if len(raw_bytes) > _MAX_CSV_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "file_too_large",
                "message": "CSV upload exceeds the 5 MB limit.",
            },
        )
    if not raw_bytes.strip():
        raise HTTPException(
            status_code=400,
            detail={
                "error": "empty_file",
                "message": "Uploaded CSV file is empty.",
            },
        )

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_encoding",
                "message": "CSV file must be UTF-8 encoded.",
            },
        ) from exc

    fieldnames, audited_rows = await run_in_threadpool(_scrub_csv_in_worker, text)

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(audited_rows)

    download_name = _sanitize_download_name(file.filename)
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get(
    "/v1/fy2027/changes",
    response_model=FY2027ChangesResponse,
    tags=["fy2027"],
)
def list_fy2027_changes(
    change_type: str | None = Query(
        None,
        description="Optional filter: ADDED, DELETED, or REVISED.",
    ),
    prefix: str | None = Query(
        None,
        description="Optional ICD-10-CM code prefix filter (e.g., M67 or Z87).",
    ),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    conn: sqlite3.Connection = _DB_DEP,
) -> FY2027ChangesResponse:
    """Query official CDC FY 2027 added, deleted, and revised ICD-10-CM codes."""
    norm_type = change_type.strip().upper() if change_type else None
    if norm_type and norm_type not in _VALID_CHANGE_TYPES:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_change_type",
                "message": (
                    f"Unsupported change_type '{change_type}'. "
                    "Allowed values: ADDED, DELETED, REVISED."
                ),
            },
        )

    total, rows = query_fy2027_changes(
        conn,
        change_type=norm_type,
        prefix=prefix,
        limit=limit,
        offset=offset,
    )
    return FY2027ChangesResponse(
        change_type=norm_type,
        prefix=prefix,
        total=total,
        limit=limit,
        offset=offset,
        results=[FY2027ChangeItem(**r) for r in rows],
    )


@app.get(
    "/v1/terminology/search",
    response_model=TerminologySearchResponse,
    tags=["terminology"],
)
def search_medical_terminology(
    q: str = Query(..., min_length=1, description="Condition, synonym, or code query."),
    limit: int = Query(20, ge=1, le=100),
    conn: sqlite3.Connection = _DB_DEP,
) -> TerminologySearchResponse:
    """Search clinical terminology and return mapped ICD-10-CM codes with billable status."""
    rows = search_terminology(conn, query=q, limit=limit)
    return TerminologySearchResponse(
        query=q,
        total=len(rows),
        results=[TerminologySearchItem(**r) for r in rows],
    )


# Instrument after HTTP middleware registration so OpenTelemetry runs outermost
# and populates active trace_id/span_id inside observability_middleware.
setup_telemetry(app)
