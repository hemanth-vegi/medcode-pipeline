"""Full HCPCS Level II bulk harvester (CMS ZIP discovery + NLM API fallback)."""

from __future__ import annotations

import csv
import io
import logging
import re
import sqlite3
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .config import (
    BACKOFF_BASE_SECONDS,
    CMS_DOWNLOAD_TIMEOUT_SECONDS,
    CMS_HCPCS_QUARTERLY_URL,
    DEFAULT_HEADERS,
    HCPCS_BULK_SEARCH_FIELDS,
    HCPCS_DISPLAY_FIELDS,
    HCPCS_ENDPOINT,
    HCPCS_LETTER_PREFIXES,
    MAX_RETRIES,
    NLM_MAX_OFFSET,
    NLM_PAGE_SIZE,
    RAW_HCPCS_DIR,
    RETRYABLE_STATUS_CODES,
)
from .db import upsert_hcpcs_records
from .harvester import ClinicalTablesClient, clean_cell

logger = logging.getLogger(__name__)

_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_MONTH_ORDER = {
    "jan": 1,
    "january": 1,
    "q1": 1,
    "apr": 2,
    "april": 2,
    "q2": 2,
    "jul": 3,
    "july": 3,
    "q3": 3,
    "oct": 4,
    "october": 4,
    "q4": 4,
}
_ANWEB_MONTH_RE = re.compile(r"(jan|apr|jul|oct)(\d{2})", re.IGNORECASE)
_CODE_COL_CANDIDATES = ("hcpc", "hcpcs", "hcpcs_code", "code")
_LONG_DESC_CANDIDATES = ("long_description", "long_desc", "long description", "description")
_SHORT_DESC_CANDIDATES = ("short_description", "short_desc", "short description")
_VALID_ANWEB_REC_IDS = frozenset({"3", "4", "7", "8"})


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _extract_release_rank(text: str, href: str, page_index: int) -> tuple[int, int, int, int]:
    """Rank CMS Alpha-Numeric HCPCS ZIP links so the newest release sorts highest."""
    combined = f"{text} {href}".lower()
    is_alpha_numeric = int(
        "alpha-numeric" in combined or "alphanumeric" in combined or "anweb" in combined
    )

    year = 0
    quarter = 0
    year_match = _YEAR_RE.search(combined)
    if year_match:
        year = int(year_match.group(1))

    for token, q_val in _MONTH_ORDER.items():
        if re.search(rf"\b{token}\b", combined):
            quarter = max(quarter, q_val)

    anweb_match = _ANWEB_MONTH_RE.search(combined)
    if anweb_match:
        month_tok, yy = anweb_match.groups()
        year = max(year, 2000 + int(yy))
        quarter = max(quarter, _MONTH_ORDER[month_tok.lower()])

    # Earlier page order breaks ties (CMS lists newest updates near the top).
    return (is_alpha_numeric, year, quarter, -page_index)


def discover_cms_hcpcs_zip_url(
    html: str,
    base_url: str = CMS_HCPCS_QUARTERLY_URL,
) -> str | None:
    """Parse CMS HCPCS Quarterly Update HTML and return the newest Alpha-Numeric ZIP URL."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[tuple[tuple[int, int, int, int], str]] = []

    for idx, anchor in enumerate(soup.find_all("a", href=True)):
        href = str(anchor["href"]).strip()
        if not href:
            continue
        full_url = urljoin(base_url, href)
        parsed_path = urlparse(full_url).path.lower()
        if not parsed_path.endswith(".zip"):
            continue

        link_text = clean_cell(anchor.get_text(" ", strip=True))
        combined = f"{link_text} {parsed_path}".lower()
        if not any(
            kw in combined
            for kw in ("alpha-numeric", "alphanumeric", "anweb", "hcpcs", "hcpc")
        ):
            continue

        rank = _extract_release_rank(link_text, parsed_path, idx)
        candidates.append((rank, full_url))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _download_binary_file(
    session: requests.Session,
    url: str,
    dest_path: Path,
    headers: Mapping[str, str],
    timeout_seconds: int = CMS_DOWNLOAD_TIMEOUT_SECONDS,
    max_retries: int = MAX_RETRIES,
    backoff_base: float = BACKOFF_BASE_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    last_error: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            with session.get(
                url,
                headers=headers,
                timeout=timeout_seconds,
                stream=True,
            ) as response:
                if response.status_code in RETRYABLE_STATUS_CODES:
                    last_error = requests.HTTPError(
                        f"HTTP {response.status_code} from {url}",
                        response=response,
                    )
                    if attempt < max_retries:
                        backoff = backoff_base * (2**attempt)
                        logger.warning(
                            "Retryable HTTP %d downloading %s. Retry %d/%d in %.1fs.",
                            response.status_code,
                            url,
                            attempt + 1,
                            max_retries,
                            backoff,
                        )
                        sleep_fn(backoff)
                        continue
                    response.raise_for_status()

                response.raise_for_status()
                with tmp_path.open("wb") as fh:
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)

            tmp_path.replace(dest_path)
            return dest_path
        except requests.HTTPError:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        except requests.RequestException as exc:
            last_error = exc
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            if attempt < max_retries:
                backoff = backoff_base * (2**attempt)
                logger.warning(
                    "Network error downloading %s (%s). Retry %d/%d in %.1fs.",
                    url,
                    exc,
                    attempt + 1,
                    max_retries,
                    backoff,
                )
                sleep_fn(backoff)
                continue
            raise RuntimeError(
                f"Failed to download {url} after {max_retries} retries: {exc}"
            ) from exc

    raise RuntimeError(f"Failed to download {url}: {last_error}")


def download_cms_hcpcs_zip(
    cache_dir: Path | str = RAW_HCPCS_DIR,
    force_download: bool = False,
    quarterly_url: str = CMS_HCPCS_QUARTERLY_URL,
    session: requests.Session | None = None,
    headers: Mapping[str, str] | None = None,
    timeout_seconds: int = CMS_DOWNLOAD_TIMEOUT_SECONDS,
) -> Path:
    """Discover and cache the newest CMS Alpha-Numeric HCPCS ZIP archive."""
    target_dir = Path(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    own_session = session is None
    active_session = session or requests.Session()
    html_headers = dict(headers or DEFAULT_HEADERS)
    html_headers["Accept"] = "text/html,*/*"
    zip_headers = dict(headers or DEFAULT_HEADERS)
    zip_headers["Accept"] = "*/*"

    try:
        logger.info("Discovering latest CMS Alpha-Numeric HCPCS ZIP at %s", quarterly_url)
        page_resp = active_session.get(
            quarterly_url,
            headers=html_headers,
            timeout=timeout_seconds,
        )
        page_resp.raise_for_status()

        zip_url = discover_cms_hcpcs_zip_url(page_resp.text, base_url=quarterly_url)
        if not zip_url:
            raise FileNotFoundError(
                f"No Alpha-Numeric HCPCS .zip link found on {quarterly_url}"
            )

        zip_filename = Path(urlparse(zip_url).path).name or "hcpcs_alpha_numeric.zip"
        dest_path = target_dir / zip_filename

        if dest_path.exists() and dest_path.stat().st_size > 0 and not force_download:
            logger.info(
                "Using cached CMS HCPCS archive %s (%d bytes).",
                dest_path,
                dest_path.stat().st_size,
            )
        else:
            logger.info("Downloading CMS HCPCS archive %s -> %s", zip_url, dest_path)
            _download_binary_file(
                active_session,
                zip_url,
                dest_path,
                headers=zip_headers,
                timeout_seconds=timeout_seconds,
            )
            logger.info(
                "Downloaded CMS HCPCS archive %s (%d bytes).",
                dest_path.name,
                dest_path.stat().st_size,
            )

        # Validate ZIP integrity before returning.
        with zipfile.ZipFile(dest_path, "r") as zf:
            members = [n for n in zf.namelist() if not n.endswith("/")]
            logger.info(
                "Archive %s contains %d files: %s",
                dest_path.name,
                len(members),
                ", ".join(members[:10]),
            )

        return dest_path
    finally:
        if own_session:
            active_session.close()


def _parse_anweb_fixed_width(text: str, fetched_at: str) -> list[dict[str, str]]:
    """Parse CMS ANWEB fixed-width text format (record IDs 3/4/7/8)."""
    long_parts: dict[str, list[str]] = {}
    short_desc: dict[str, str] = {}

    for raw_line in text.splitlines():
        if len(raw_line) < 20:
            continue
        code = raw_line[0:5].strip().upper()
        if not re.fullmatch(r"[A-V][0-9]{4}", code):
            continue
        rec_id = raw_line[10:11].strip()
        if rec_id not in _VALID_ANWEB_REC_IDS:
            continue

        # Record IDs 3/7 carry primary descriptions (long [11:91], short [91:119]);
        # 4/8 carry long-description continuation lines.
        l_frag = clean_cell(raw_line[11:91])
        s_frag = clean_cell(raw_line[91:119]) if len(raw_line) > 91 else ""

        if rec_id in ("3", "7"):
            if l_frag:
                long_parts.setdefault(code, []).append(l_frag)
            if s_frag and code not in short_desc:
                short_desc[code] = s_frag
        elif l_frag:
            long_parts.setdefault(code, []).append(l_frag)

    records: list[dict[str, str]] = []
    for code in sorted(set(long_parts.keys()) | set(short_desc.keys())):
        desc = clean_cell(" ".join(long_parts.get(code, []))) or short_desc.get(code, "")
        if not desc:
            continue
        records.append({"code": code, "description": desc, "fetched_at": fetched_at})
    return records


def _parse_delimited_hcpcs(text: str, fetched_at: str) -> list[dict[str, str]]:
    """Parse delimited CSV/TSV HCPCS files with code and description headers."""
    sample = text[:4096]
    delimiter = "\t" if sample.count("\t") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        return []

    norm_fields = {clean_cell(f).lower(): f for f in reader.fieldnames if f}
    code_col = next((norm_fields[c] for c in _CODE_COL_CANDIDATES if c in norm_fields), None)
    long_col = next((norm_fields[c] for c in _LONG_DESC_CANDIDATES if c in norm_fields), None)
    short_col = next((norm_fields[c] for c in _SHORT_DESC_CANDIDATES if c in norm_fields), None)
    if not code_col or not (long_col or short_col):
        return []

    seen: set[str] = set()
    records: list[dict[str, str]] = []
    for row in reader:
        code = clean_cell(row.get(code_col, "")).upper()
        if not code or code in seen:
            continue
        desc = clean_cell(row.get(long_col, "")) if long_col else ""
        if not desc and short_col:
            desc = clean_cell(row.get(short_col, ""))
        if not desc:
            continue
        seen.add(code)
        records.append({"code": code, "description": desc, "fetched_at": fetched_at})
    return records


def parse_cms_hcpcs_zip(
    zip_path: Path | str,
    fetched_at: str | None = None,
) -> list[dict[str, str]]:
    """Dynamically inspect a CMS HCPCS ZIP and parse code/description records."""
    ts = fetched_at or _utc_now_iso()
    deduped: dict[str, dict[str, str]] = {}

    with zipfile.ZipFile(zip_path, "r") as zf:
        members = [
            name
            for name in zf.namelist()
            if not name.endswith("/") and "__MACOSX" not in name
        ]

        # Prioritize CSV and TXT members (skip PDF/XLSX/DOCX documentation).
        data_members = [
            m for m in members if Path(m).suffix.lower() in (".csv", ".txt")
        ]
        # Prefer files containing anweb/hcpc in name.
        data_members.sort(
            key=lambda m: (
                0 if any(k in Path(m).name.lower() for k in ("anweb", "hcpc")) else 1,
                Path(m).name.lower(),
            )
        )

        for member in data_members:
            raw_bytes = zf.read(member)
            text = raw_bytes.decode("utf-8", errors="replace")
            suffix = Path(member).suffix.lower()

            parsed: list[dict[str, str]] = []
            if suffix == ".csv":
                parsed = _parse_delimited_hcpcs(text, ts)
            elif suffix == ".txt":
                parsed = _parse_anweb_fixed_width(text, ts)
                if not parsed:
                    parsed = _parse_delimited_hcpcs(text, ts)

            if parsed:
                logger.info(
                    "Parsed %d HCPCS records from %s:%s.",
                    len(parsed),
                    Path(zip_path).name,
                    member,
                )
                for rec in parsed:
                    deduped.setdefault(rec["code"].upper(), rec)

    if not deduped:
        raise ValueError(
            f"Unsupported CMS HCPCS archive format in {zip_path}: "
            "no parseable .txt or .csv HCPCS code records found."
        )

    return [deduped[k] for k in sorted(deduped.keys())]


def harvest_hcpcs_from_nlm(
    client: ClinicalTablesClient | None = None,
    prefixes: str = HCPCS_LETTER_PREFIXES,
    page_size: int = NLM_PAGE_SIZE,
    max_offset: int = NLM_MAX_OFFSET,
    search_fields: str = HCPCS_BULK_SEARCH_FIELDS,
) -> list[dict[str, str]]:
    """Harvest the full HCPCS Level II catalog from NLM across letter prefixes A-V."""
    active_client = client or ClinicalTablesClient()
    fetched_at = _utc_now_iso()
    by_code: dict[str, dict[str, str]] = {}

    for prefix in prefixes:
        offset = 0
        prefix_count = 0
        while offset < max_offset:
            params = {
                "terms": prefix,
                "sf": search_fields,
                "df": HCPCS_DISPLAY_FIELDS,
                "count": page_size,
                "offset": offset,
            }
            total, _codes, _extra, rows = active_client.search(HCPCS_ENDPOINT, params)
            if not rows:
                break

            for row in rows:
                if not isinstance(row, list) or len(row) < 2:
                    continue
                code = clean_cell(row[0]).upper()
                description = clean_cell(row[1])
                if not code or not description:
                    continue
                if code not in by_code:
                    by_code[code] = {
                        "code": code,
                        "description": description,
                        "fetched_at": fetched_at,
                    }
                    prefix_count += 1

            offset += len(rows)
            if len(rows) < page_size or (total > 0 and offset >= total):
                break

        logger.info(
            "NLM HCPCS prefix %s: added %d unique codes (total unique so far: %d).",
            prefix,
            prefix_count,
            len(by_code),
        )

    return [by_code[k] for k in sorted(by_code.keys())]


def sync_hcpcs(
    conn: sqlite3.Connection,
    cache_dir: Path | str = RAW_HCPCS_DIR,
    force_download: bool = False,
    session: requests.Session | None = None,
    client: ClinicalTablesClient | None = None,
) -> dict[str, Any]:
    """Sync the full HCPCS Level II catalog (CMS ZIP primary, NLM API fallback)."""
    source = "cms_zip"
    detail = ""
    records: list[dict[str, str]] = []

    try:
        zip_path = download_cms_hcpcs_zip(
            cache_dir=cache_dir,
            force_download=force_download,
            session=session,
        )
        records = parse_cms_hcpcs_zip(zip_path)
        detail = f"Parsed from {zip_path.name}"
    except (
        requests.RequestException,
        ValueError,
        FileNotFoundError,
        zipfile.BadZipFile,
        RuntimeError,
    ) as exc:
        logger.warning(
            "CMS HCPCS bulk ZIP unavailable (%s); falling back to NLM /hcpcs/v3/search pagination.",
            exc,
        )
        source = "nlm_api_fallback"
        detail = f"CMS unavailable ({exc}); harvested via NLM API A-V pagination"
        records = harvest_hcpcs_from_nlm(client=client)

    upserted = upsert_hcpcs_records(conn, records)
    logger.info(
        "HCPCS bulk sync complete via %s: parsed %d, upserted %d rows.",
        source,
        len(records),
        upserted,
    )
    return {
        "source": source,
        "records_parsed": len(records),
        "upserted": upserted,
        "detail": detail,
    }
