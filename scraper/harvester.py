"""HTTP client and harvesters for the NIH/NLM Clinical Tables v3 APIs."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

import requests

from .config import (
    BACKOFF_BASE_SECONDS,
    CONDITIONS_DISPLAY_FIELDS,
    CONDITIONS_ENDPOINT,
    CONDITIONS_EXTRA_FIELDS,
    DEFAULT_CONDITIONS_MAX_LIST,
    DEFAULT_HEADERS,
    DEFAULT_MAX_LIST,
    HCPCS_DISPLAY_FIELDS,
    HCPCS_ENDPOINT,
    HCPCS_SEARCH_FIELDS,
    ICD10_DISPLAY_FIELDS,
    ICD10_ENDPOINT,
    ICD10_SEARCH_FIELDS,
    MAX_RETRIES,
    NLM_MAX_OFFSET,
    NLM_PAGE_SIZE,
    REQUEST_DELAY_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    RETRYABLE_STATUS_CODES,
)
from .db import (
    backfill_icd10_from_fy2027,
    get_missing_terminology_icd10_codes,
    get_table_counts,
    upsert_hcpcs_records,
    upsert_icd10_records,
    upsert_terminology_records,
)

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_CODE_SPLIT_RE = re.compile(r"[,;]+")


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format ending with 'Z'."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def clean_cell(value: Any) -> str:
    """Normalize a single NLM API cell value (joining list items with '; ')."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        parts = [clean_cell(item) for item in value]
        return "; ".join(p for p in parts if p)
    return _WHITESPACE_RE.sub(" ", str(value)).strip()


def normalize_code_list(value: Any) -> str:
    """Split, strip, deduplicate, and join a list or string of ICD-10-CM codes."""
    raw = clean_cell(value)
    if not raw:
        return ""
    seen: set[str] = set()
    codes: list[str] = []
    for token in _CODE_SPLIT_RE.split(raw):
        code = token.strip().rstrip("?").strip()
        if not code:
            continue
        key = code.upper()
        if key not in seen:
            seen.add(key)
            codes.append(code)
    return "; ".join(codes)


def extract_category_prefix(code: str) -> str:
    """Extract the ICD-10-CM category prefix before the decimal point."""
    return code.strip().split(".", 1)[0]


def _parse_terminology_rows(
    rows: Sequence[Any],
    extra_fields: dict[str, list[Any]] | None,
    fetched_at: str,
) -> list[dict[str, str]]:
    """Parse NLM Conditions display rows and dict extra_fields into records."""
    ef_icd10 = (
        extra_fields.get("icd10cm_codes") if isinstance(extra_fields, dict) else None
    )
    ef_synonyms = (
        extra_fields.get("synonyms") if isinstance(extra_fields, dict) else None
    )
    records: list[dict[str, str]] = []

    for idx, row in enumerate(rows):
        if not isinstance(row, list) or not row:
            continue
        primary_name = clean_cell(row[0])
        if not primary_name:
            continue
        consumer_name = clean_cell(row[1]) if len(row) > 1 else ""
        raw_codes = row[2] if len(row) > 2 else ""
        raw_synonyms = row[3] if len(row) > 3 else ""

        # Prefer structured list values from `ef=synonyms` when available.
        synonyms = ""
        if isinstance(ef_synonyms, list) and idx < len(ef_synonyms):
            synonyms = clean_cell(ef_synonyms[idx])
        if not synonyms:
            synonyms = clean_cell(raw_synonyms)

        icd10_codes = normalize_code_list(raw_codes)
        if not icd10_codes and isinstance(ef_icd10, list) and idx < len(ef_icd10):
            icd10_codes = normalize_code_list(ef_icd10[idx])

        records.append(
            {
                "primary_name": primary_name,
                "consumer_name": consumer_name,
                "icd10_codes": icd10_codes,
                "synonyms": synonyms,
                "fetched_at": fetched_at,
            }
        )

    return records


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        delay = float(header_value.strip())
    except ValueError:
        return None
    return max(delay, 0.0)


class ClinicalTablesClient:
    """Polite HTTP client with rate limiting and exponential backoff retries."""

    def __init__(
        self,
        session: requests.Session | None = None,
        headers: Mapping[str, str] | None = None,
        delay_seconds: float = REQUEST_DELAY_SECONDS,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        max_retries: int = MAX_RETRIES,
        backoff_base: float = BACKOFF_BASE_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.session = session or requests.Session()
        self.headers = dict(headers or DEFAULT_HEADERS)
        self.delay_seconds = delay_seconds
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._last_request_at: float | None = None

    def _apply_rate_limit(self) -> None:
        if self._last_request_at is not None and self.delay_seconds > 0:
            elapsed = self._clock() - self._last_request_at
            remaining = self.delay_seconds - elapsed
            if remaining > 0:
                self._sleep(remaining)

    def search(
        self,
        endpoint: str,
        params: Mapping[str, Any],
    ) -> tuple[int, list[str], dict[str, list[Any]] | None, list[list[Any]]]:
        """Execute a search request and return parsed NLM tuple components."""
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self._apply_rate_limit()
            self._last_request_at = self._clock()

            try:
                response = self.session.get(
                    endpoint,
                    params=params,
                    headers=self.headers,
                    timeout=self.timeout_seconds,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_retries:
                    backoff = self.backoff_base * (2**attempt)
                    logger.warning(
                        "Network error querying %s (%s). Retry %d/%d in %.1fs.",
                        endpoint,
                        exc,
                        attempt + 1,
                        self.max_retries,
                        backoff,
                    )
                    self._sleep(backoff)
                    continue
                raise RuntimeError(
                    f"Request to {endpoint} failed after {self.max_retries} retries: {exc}"
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES:
                last_error = requests.HTTPError(
                    f"HTTP {response.status_code} from {endpoint}",
                    response=response,
                )
                if attempt < self.max_retries:
                    retry_after = _parse_retry_after(
                        response.headers.get("Retry-After")
                    )
                    backoff = (
                        retry_after
                        if retry_after is not None
                        else self.backoff_base * (2**attempt)
                    )
                    logger.warning(
                        "Retryable HTTP %d from %s. Retry %d/%d in %.1fs.",
                        response.status_code,
                        endpoint,
                        attempt + 1,
                        self.max_retries,
                        backoff,
                    )
                    self._sleep(backoff)
                    continue
                response.raise_for_status()

            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list) or len(payload) < 4:
                raise ValueError(
                    f"Unexpected NLM response format from {endpoint}: "
                    f"expected list of length >= 4, got {type(payload).__name__}"
                )

            total_count = int(payload[0]) if payload[0] is not None else 0
            codes = payload[1] if isinstance(payload[1], list) else []
            extra_fields = payload[2] if isinstance(payload[2], dict) else None
            display_rows = payload[3] if isinstance(payload[3], list) else []
            return total_count, codes, extra_fields, display_rows

        raise RuntimeError(f"Request to {endpoint} failed: {last_error}")


class MedCodeHarvester:
    """Harvester coordinating ICD-10-CM, HCPCS, and Conditions collections."""

    def __init__(self, client: ClinicalTablesClient | None = None) -> None:
        self.client = client or ClinicalTablesClient()

    def harvest_icd10_query(
        self,
        term: str,
        max_list: int = DEFAULT_MAX_LIST,
    ) -> list[dict[str, str]]:
        """Harvest ICD-10-CM diagnosis codes for a search term."""
        params = {
            "sf": ICD10_SEARCH_FIELDS,
            "df": ICD10_DISPLAY_FIELDS,
            "terms": term,
            "maxList": max_list,
        }
        total, _codes, _extra, rows = self.client.search(ICD10_ENDPOINT, params)
        fetched_at = utc_now_iso()
        records: list[dict[str, str]] = []

        for row in rows:
            if not isinstance(row, list) or len(row) < 2:
                continue
            code = clean_cell(row[0])
            description = clean_cell(row[1])
            if not code or not description:
                continue
            records.append(
                {
                    "code": code,
                    "description": description,
                    "category_prefix": extract_category_prefix(code),
                    "fetched_at": fetched_at,
                }
            )

        logger.info(
            "ICD-10-CM query %r: matched %d total, parsed %d rows.",
            term,
            total,
            len(records),
        )
        return records

    def harvest_hcpcs_query(
        self,
        term: str,
        max_list: int = DEFAULT_MAX_LIST,
    ) -> list[dict[str, str]]:
        """Harvest HCPCS Level II billing codes for a search term."""
        params = {
            "sf": HCPCS_SEARCH_FIELDS,
            "df": HCPCS_DISPLAY_FIELDS,
            "terms": term,
            "maxList": max_list,
        }
        total, _codes, _extra, rows = self.client.search(HCPCS_ENDPOINT, params)
        fetched_at = utc_now_iso()
        records: list[dict[str, str]] = []

        for row in rows:
            if not isinstance(row, list) or len(row) < 2:
                continue
            code = clean_cell(row[0])
            description = clean_cell(row[1])
            if not code or not description:
                continue
            records.append(
                {
                    "code": code,
                    "description": description,
                    "fetched_at": fetched_at,
                }
            )

        logger.info(
            "HCPCS query %r: matched %d total, parsed %d rows.",
            term,
            total,
            len(records),
        )
        return records

    def harvest_terminology_query(
        self,
        term: str,
        max_list: int = DEFAULT_CONDITIONS_MAX_LIST,
    ) -> list[dict[str, str]]:
        """Harvest medical terminology and ICD-10-CM crosswalk rows."""
        params = {
            "terms": term,
            "df": CONDITIONS_DISPLAY_FIELDS,
            "ef": CONDITIONS_EXTRA_FIELDS,
            "maxList": max_list,
        }
        total, _codes, extra_fields, rows = self.client.search(
            CONDITIONS_ENDPOINT, params
        )
        records = _parse_terminology_rows(rows, extra_fields, utc_now_iso())

        logger.info(
            "Terminology query %r: matched %d total, parsed %d rows.",
            term,
            total,
            len(records),
        )
        return records

    def harvest_all_terminology(
        self,
        conn: sqlite3.Connection,
        page_size: int = NLM_PAGE_SIZE,
        max_offset: int = NLM_MAX_OFFSET,
    ) -> int:
        """Harvest 100% of NLM medical terminology using paginated count/offset calls.

        Probes `terms=""` first with `count` and `offset` (never mixing `maxList`),
        stops safely before `max_offset`, falls back to letter prefixes `a`-`z` if
        empty `terms` returns 0 rows, deduplicates by `primary_name`, strips trailing
        `?` from ICD-10 codes, and batch-upserts once per page.
        """
        seen_primary_names: set[str] = set()
        total_upserted = 0

        def _harvest_term_pages(term: str) -> tuple[int, int]:
            nonlocal total_upserted
            offset = 0
            first_total = 0
            term_upserted = 0

            while offset < max_offset:
                params = {
                    "terms": term,
                    "df": CONDITIONS_DISPLAY_FIELDS,
                    "ef": CONDITIONS_EXTRA_FIELDS,
                    "count": page_size,
                    "offset": offset,
                }
                total, _codes, extra_fields, rows = self.client.search(
                    CONDITIONS_ENDPOINT, params
                )
                if offset == 0:
                    first_total = total
                if not rows:
                    break

                parsed = _parse_terminology_rows(rows, extra_fields, utc_now_iso())
                page_records: list[dict[str, str]] = []
                for rec in parsed:
                    name = rec["primary_name"]
                    if name in seen_primary_names:
                        continue
                    seen_primary_names.add(name)
                    page_records.append(rec)

                if page_records:
                    upserted = upsert_terminology_records(conn, page_records)
                    total_upserted += upserted
                    term_upserted += upserted

                logger.info(
                    "Terminology bulk term=%r offset=%d: total=%d, page=%d, new_upserted=%d.",
                    term,
                    offset,
                    total,
                    len(rows),
                    len(page_records),
                )

                offset += page_size
                if len(rows) < page_size or (total > 0 and offset >= total):
                    break

            return first_total, term_upserted

        first_total, empty_upserted = _harvest_term_pages("")
        if first_total == 0 and empty_upserted == 0:
            logger.info(
                "Empty terms query returned 0 rows; falling back to letter prefixes a-z."
            )
            for letter in "abcdefghijklmnopqrstuvwxyz":
                _harvest_term_pages(letter)

        logger.info(
            "Full terminology harvest complete: upserted %d unique rows.",
            total_upserted,
        )
        return total_upserted

    def run(
        self,
        conn: sqlite3.Connection,
        icd_terms: Sequence[str],
        hcpcs_terms: Sequence[str],
        term_queries: Sequence[str],
        max_list: int | None = None,
    ) -> dict[str, int]:
        """Run all three harvesters, upsert into SQLite, and return table counts."""
        icd_limit = max_list if max_list is not None else DEFAULT_MAX_LIST
        hcpcs_limit = max_list if max_list is not None else DEFAULT_MAX_LIST
        term_limit = max_list if max_list is not None else DEFAULT_CONDITIONS_MAX_LIST

        logger.info("Starting ICD-10-CM harvest for %d seeds.", len(icd_terms))
        for term in icd_terms:
            records = self.harvest_icd10_query(term, max_list=icd_limit)
            upserted = upsert_icd10_records(conn, records)
            logger.info("ICD-10-CM %r: upserted %d rows.", term, upserted)

        logger.info("Starting HCPCS harvest for %d seeds.", len(hcpcs_terms))
        for term in hcpcs_terms:
            records = self.harvest_hcpcs_query(term, max_list=hcpcs_limit)
            upserted = upsert_hcpcs_records(conn, records)
            logger.info("HCPCS %r: upserted %d rows.", term, upserted)

        logger.info("Starting Terminology harvest for %d seeds.", len(term_queries))
        for term in term_queries:
            records = self.harvest_terminology_query(term, max_list=term_limit)
            upserted = upsert_terminology_records(conn, records)
            logger.info("Terminology %r: upserted %d rows.", term, upserted)

        return get_table_counts(conn)

    def backfill_missing_icd10_codes(self, conn: sqlite3.Connection) -> int:
        """Backfill ICD-10 codes referenced in terminology but missing from icd10_diagnosis."""
        missing = get_missing_terminology_icd10_codes(conn)
        if not missing:
            logger.info("Crosswalk backfill: no missing ICD-10-CM codes detected.")
            return 0

        logger.info(
            "Crosswalk backfill: found %d ICD-10-CM codes missing from icd10_diagnosis.",
            len(missing),
        )
        backfilled_total = backfill_icd10_from_fy2027(conn, missing)
        if backfilled_total:
            logger.info(
                "Crosswalk backfill: resolved %d codes from icd10_fy2027_rules.",
                backfilled_total,
            )

        still_missing = get_missing_terminology_icd10_codes(conn)
        api_backfilled = 0
        unresolved: list[str] = []

        for code in still_missing:
            records = self.harvest_icd10_query(code, max_list=10)
            exact = [r for r in records if r["code"].upper() == code.upper()]
            if exact:
                api_backfilled += upsert_icd10_records(conn, exact)
            elif records:
                api_backfilled += upsert_icd10_records(conn, records[:1])
                if all(r["code"].upper() != code.upper() for r in records[:1]):
                    unresolved.append(code)
            else:
                unresolved.append(code)

        if api_backfilled:
            logger.info(
                "Crosswalk backfill: resolved %d codes via NLM ICD-10-CM API.",
                api_backfilled,
            )
        if unresolved:
            logger.warning(
                "Crosswalk backfill: %d codes could not be resolved: %s",
                len(unresolved),
                ", ".join(unresolved),
            )

        return backfilled_total + api_backfilled
