"""FastAPI ICD-10-CM validation, FTS5 search, and FY 2027 rules service."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from scraper.config import DEFAULT_DB_PATH
from scraper.db import (
    get_table_counts,
    lookup_icd10_code,
    query_fy2027_changes,
    search_icd10_fts,
    search_terminology,
    validate_icd10_batch,
)
from scraper.quality import run_health_check

_VALID_CHANGE_TYPES = frozenset({"ADDED", "DELETED", "REVISED"})


def get_db_path() -> Path:
    """Resolve the active SQLite database path from `MEDCODE_DB_PATH`."""
    return Path(os.environ.get("MEDCODE_DB_PATH", str(DEFAULT_DB_PATH)))


def get_db() -> Iterator[sqlite3.Connection]:
    """Open a read-only SQLite connection for each request."""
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
    try:
        yield conn
    finally:
        conn.close()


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


class ICD10SearchResponse(BaseModel):
    query: str
    billable_only: bool
    total: int
    limit: int
    offset: int
    results: list[ICD10SearchItem]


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


app = FastAPI(
    title="medcode-pipeline API",
    description=(
        "Fast ICD-10-CM FY 2027 validation, clinical rules lookup, FTS5 search, "
        "FY 2027 addenda tracking, and medical terminology crosswalk service."
    ),
    version="2.1.0",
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


@app.get("/v1/health/quality", tags=["system"])
def health_quality(
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Run the automated Data Health & Quality Gate against the active SQLite DB."""
    return run_health_check(conn, output_path=None)


# Register static /v1/icd10/search and /v1/icd10/validate-batch BEFORE /v1/icd10/{code}.
@app.get("/v1/icd10/search", response_model=ICD10SearchResponse, tags=["icd10"])
def search_icd10(
    q: str = Query(..., min_length=1, description="Free-text FTS5 search query."),
    billable_only: bool = Query(False, description="Restrict results to billable codes."),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    conn: sqlite3.Connection = Depends(get_db),
) -> ICD10SearchResponse:
    """Full-text search across ICD-10-CM FY 2027 descriptions and inclusion terms."""
    try:
        total, rows = search_icd10_fts(
            conn,
            query=q,
            billable_only=billable_only,
            limit=limit,
            offset=offset,
        )
    except sqlite3.OperationalError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "fts_index_unavailable",
                "message": (
                    f"FTS5 search index unavailable ({exc}). "
                    "Run `python main.py --build-index`."
                ),
            },
        ) from exc

    return ICD10SearchResponse(
        query=q,
        billable_only=billable_only,
        total=total,
        limit=limit,
        offset=offset,
        results=[ICD10SearchItem(**r) for r in rows],
    )


@app.post(
    "/v1/icd10/validate-batch",
    response_model=BatchValidateResponse,
    tags=["icd10"],
)
def validate_batch(
    payload: BatchValidateRequest,
    conn: sqlite3.Connection = Depends(get_db),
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
    conn: sqlite3.Connection = Depends(get_db),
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
    conn: sqlite3.Connection = Depends(get_db),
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
    conn: sqlite3.Connection = Depends(get_db),
) -> TerminologySearchResponse:
    """Search clinical terminology and return mapped ICD-10-CM codes with billable status."""
    rows = search_terminology(conn, query=q, limit=limit)
    return TerminologySearchResponse(
        query=q,
        total=len(rows),
        results=[TerminologySearchItem(**r) for r in rows],
    )
