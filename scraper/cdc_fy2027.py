"""Official CDC FY 2027 ICD-10-CM archive downloader and parser."""

from __future__ import annotations

import fnmatch
import logging
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Callable, Mapping, Sequence
from urllib.parse import urljoin

import requests

from .config import (
    BACKOFF_BASE_SECONDS,
    CDC_DOWNLOAD_TIMEOUT_SECONDS,
    CDC_FY2027_ARCHIVES,
    CDC_FY2027_BASE_URL,
    DEFAULT_HEADERS,
    MAX_RETRIES,
    RAW_FY2027_DIR,
    RETRYABLE_STATUS_CODES,
)
from .db import (
    rebuild_fy2027_fts_index,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
)

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_ADDENDA_LINE_RE = re.compile(
    r"^(Add:|Delete:|Revise from:|Revise to:)\s+(?:([01])\s+)?([A-Za-z0-9.]+)\s+(.+)$"
)
_SUMMARY_STOP_TOKENS = frozenset({"Headers", "Codes"})
_RULE_TAGS = (
    ("includes", "includes"),
    ("excludes1", "excludes1"),
    ("excludes2", "excludes2"),
    ("codeFirst", "code_first"),
    ("useAdditionalCode", "use_additional_code"),
)


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _collapse_ws(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def _merge_unique(groups: Sequence[Sequence[str]]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for item in group:
            norm = _collapse_ws(item)
            if not norm:
                continue
            key = norm.lower()
            if key not in seen:
                seen.add(key)
                merged.append(norm)
    return merged


def format_icd10_code(code_nodot: str) -> str:
    """Format an unpunctuated CDC ICD-10-CM code with a dot after character 3."""
    cleaned = code_nodot.strip().replace(".", "").upper()
    if len(cleaned) > 3:
        return f"{cleaned[:3]}.{cleaned[3:]}"
    return cleaned


def find_zip_member(
    zf: zipfile.ZipFile,
    pattern: str,
    exclude_substring: str | None = None,
) -> str | None:
    """Find the first non-directory archive member matching a glob pattern."""
    pattern_lower = pattern.lower()
    exclude_lower = exclude_substring.lower() if exclude_substring else None
    for name in zf.namelist():
        if name.endswith("/"):
            continue
        base_lower = Path(name).name.lower()
        if exclude_lower and exclude_lower in base_lower:
            continue
        if fnmatch.fnmatch(base_lower, pattern_lower) or fnmatch.fnmatch(
            name.lower(), pattern_lower
        ):
            return name
    return None


def _lookup_ancestor_entry(
    code: str,
    tabular_map: Mapping[str, dict[str, str]],
) -> tuple[dict[str, str] | None, bool]:
    """Return `(entry, is_exact_match)` using nearest prefix fallback."""
    key = code.strip().upper()
    if key in tabular_map:
        return tabular_map[key], True

    nodot = key.replace(".", "")
    for length in range(len(nodot) - 1, 2, -1):
        prefix = format_icd10_code(nodot[:length])
        if prefix in tabular_map:
            return tabular_map[prefix], False
    return None, False


def _download_file(
    session: requests.Session,
    url: str,
    dest_path: Path,
    headers: Mapping[str, str],
    timeout_seconds: int = CDC_DOWNLOAD_TIMEOUT_SECONDS,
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

                if response.status_code >= 400:
                    response.raise_for_status()
                with tmp_path.open("wb") as fh:
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)

            tmp_path.replace(dest_path)
            return dest_path
        except requests.HTTPError as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            status = exc.response.status_code if exc.response is not None else None
            if status not in RETRYABLE_STATUS_CODES:
                raise
            last_error = exc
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


def download_cdc_fy2027_archives(
    cache_dir: Path | str = RAW_FY2027_DIR,
    force_download: bool = False,
    base_url: str = CDC_FY2027_BASE_URL,
    archives: Mapping[str, str] = CDC_FY2027_ARCHIVES,
    session: requests.Session | None = None,
    headers: Mapping[str, str] | None = None,
    timeout_seconds: int = CDC_DOWNLOAD_TIMEOUT_SECONDS,
    max_retries: int = MAX_RETRIES,
    backoff_base: float = BACKOFF_BASE_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Path]:
    """Download and cache the official CDC FY 2027 ICD-10-CM ZIP archives."""
    target_dir = Path(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    own_session = session is None
    active_session = session or requests.Session()
    req_headers = dict(headers or DEFAULT_HEADERS)
    # CDC FTP rejects binary ZIP downloads with HTTP 406 if Accept is JSON-only.
    if headers is None:
        req_headers["Accept"] = "*/*"
    cached_paths: dict[str, Path] = {}

    try:
        for key, filename in archives.items():
            dest = target_dir / filename
            if dest.exists() and dest.stat().st_size > 0 and not force_download:
                logger.info(
                    "Using cached CDC FY 2027 archive %s (%d bytes).",
                    dest,
                    dest.stat().st_size,
                )
            else:
                url = urljoin(base_url, filename)
                logger.info("Downloading CDC FY 2027 archive %s -> %s", url, dest)
                _download_file(
                    active_session,
                    url,
                    dest,
                    headers=req_headers,
                    timeout_seconds=timeout_seconds,
                    max_retries=max_retries,
                    backoff_base=backoff_base,
                    sleep_fn=sleep_fn,
                )
                logger.info(
                    "Downloaded %s (%d bytes).",
                    dest.name,
                    dest.stat().st_size,
                )

            with zipfile.ZipFile(dest, "r") as zf:
                members = [n for n in zf.namelist() if not n.endswith("/")]
                logger.info(
                    "Archive %s contains %d files: %s",
                    dest.name,
                    len(members),
                    ", ".join(members),
                )
            cached_paths[key] = dest
    finally:
        if own_session:
            active_session.close()

    return cached_paths


def parse_order_file(text: str) -> list[dict[str, Any]]:
    """Parse CDC fixed-width ICD-10-CM order file lines."""
    records: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        if len(raw_line) < 16:
            continue
        code_nodot = raw_line[6:13].strip().upper()
        flag_char = raw_line[14:15].strip()
        if not code_nodot or flag_char not in ("0", "1"):
            continue
        short_desc = _collapse_ws(raw_line[16:76])
        long_desc = _collapse_ws(raw_line[77:]) if len(raw_line) > 77 else ""
        if not long_desc:
            long_desc = short_desc
        if not short_desc:
            short_desc = long_desc
        records.append(
            {
                "code": format_icd10_code(code_nodot),
                "code_nodot": code_nodot,
                "is_billable": int(flag_char),
                "short_description": short_desc,
                "long_description": long_desc,
            }
        )
    return records


def _extract_notes(elem: ET.Element, tag_name: str) -> list[str]:
    notes: list[str] = []
    for container in elem.findall(tag_name):
        note_elems = container.findall("note")
        if note_elems:
            for note_el in note_elems:
                txt = _collapse_ws("".join(note_el.itertext()))
                if txt:
                    notes.append(txt)
        else:
            txt = _collapse_ws("".join(container.itertext()))
            if txt:
                notes.append(txt)
    return notes


def _combine_rules(
    elem: ET.Element,
    inherited: Mapping[str, list[str]],
) -> dict[str, list[str]]:
    """Prepend element's own clinical rule notes ahead of inherited ancestor notes."""
    combined: dict[str, list[str]] = {}
    for xml_tag, field_name in _RULE_TAGS:
        own = _extract_notes(elem, xml_tag)
        parent_notes = inherited.get(field_name, [])
        combined[field_name] = _merge_unique([own, parent_notes])
    return combined


def parse_tabular_xml(
    xml_source: bytes | str | IO[bytes],
) -> dict[str, dict[str, str]]:
    """Parse CDC ICD-10-CM Tabular XML with inherited section/category rules."""
    if isinstance(xml_source, (bytes, str)):
        root = ET.fromstring(xml_source)
    else:
        root = ET.parse(xml_source).getroot()

    empty_rules: dict[str, list[str]] = {field: [] for _, field in _RULE_TAGS}
    tabular_map: dict[str, dict[str, str]] = {}

    def walk_diag(
        diag_el: ET.Element,
        chapter_name: str,
        chapter_desc: str,
        section_desc: str,
        inherited_rules: Mapping[str, list[str]],
    ) -> None:
        code_raw = (diag_el.findtext("name") or "").strip().upper()
        rules = _combine_rules(diag_el, inherited_rules)
        inclusion_terms = _merge_unique([_extract_notes(diag_el, "inclusionTerm")])

        if code_raw:
            code = format_icd10_code(code_raw)
            tabular_map[code] = {
                "chapter_name": chapter_name,
                "chapter_desc": chapter_desc,
                "section_desc": section_desc,
                "includes": " | ".join(rules["includes"]),
                "inclusion_terms": " | ".join(inclusion_terms),
                "excludes1": " | ".join(rules["excludes1"]),
                "excludes2": " | ".join(rules["excludes2"]),
                "code_first": " | ".join(rules["code_first"]),
                "use_additional_code": " | ".join(rules["use_additional_code"]),
            }

        for child in diag_el.findall("diag"):
            walk_diag(child, chapter_name, chapter_desc, section_desc, rules)

    for chapter in root.findall("chapter"):
        chapter_name = _collapse_ws(chapter.findtext("name") or "")
        chapter_desc = _collapse_ws(chapter.findtext("desc") or "")
        chap_rules = _combine_rules(chapter, empty_rules)

        for section in chapter.findall("section"):
            section_desc = _collapse_ws(section.findtext("desc") or "")
            sec_rules = _combine_rules(section, chap_rules)
            for diag in section.findall("diag"):
                walk_diag(diag, chapter_name, chapter_desc, section_desc, sec_rules)

    return tabular_map


def merge_fy2027_rules(
    order_records: Sequence[Mapping[str, Any]],
    tabular_map: Mapping[str, dict[str, str]],
    fetched_at: str | None = None,
) -> list[dict[str, Any]]:
    """Merge order-file rows with Tabular XML rules (prefix fallback for 7th-char codes)."""
    ts = fetched_at or _utc_now_iso()
    merged: list[dict[str, Any]] = []

    for rec in order_records:
        code = str(rec["code"])
        entry, is_exact = _lookup_ancestor_entry(code, tabular_map)
        merged.append(
            {
                "code": code,
                "code_nodot": str(rec["code_nodot"]),
                "is_billable": int(rec["is_billable"]),
                "short_description": str(rec["short_description"]),
                "long_description": str(rec["long_description"]),
                "chapter_desc": entry.get("chapter_desc", "") if entry else "",
                "includes": entry.get("includes", "") if entry else "",
                "inclusion_terms": (
                    entry.get("inclusion_terms", "") if (entry and is_exact) else ""
                ),
                "excludes1": entry.get("excludes1", "") if entry else "",
                "excludes2": entry.get("excludes2", "") if entry else "",
                "code_first": entry.get("code_first", "") if entry else "",
                "use_additional_code": (
                    entry.get("use_additional_code", "") if entry else ""
                ),
                "fetched_at": ts,
            }
        )

    return merged


def _build_section_context(
    code: str,
    billable_flag: str | None,
    tabular_map: Mapping[str, dict[str, str]] | None,
) -> str:
    parts: list[str] = []
    if billable_flag == "0":
        parts.append("[Header]")
    elif billable_flag == "1":
        parts.append("[Billable]")

    if tabular_map:
        entry, _ = _lookup_ancestor_entry(code, tabular_map)
        if entry:
            ch_name = entry.get("chapter_name", "").strip()
            sec_desc = entry.get("section_desc", "").strip()
            ch_desc = entry.get("chapter_desc", "").strip()
            if ch_name and sec_desc:
                parts.append(f"Ch {ch_name}: {sec_desc}")
            elif sec_desc:
                parts.append(sec_desc)
            elif ch_desc:
                parts.append(ch_desc)

    return " ".join(parts)


def _extract_addenda_desc(raw_line: str, fallback_tail: str) -> str:
    # CDC order-addenda fixed-width layout: action[0:13], flag[13:14],
    # code[15:23], short_desc[23:83], long_desc[84:]
    if len(raw_line) >= 85 and raw_line[13:14] in ("0", "1"):
        long_desc = _collapse_ws(raw_line[84:])
        if long_desc:
            return long_desc
        short_desc = _collapse_ws(raw_line[23:83])
        if short_desc:
            return short_desc
    return _collapse_ws(fallback_tail)


def parse_addenda_text(
    text: str,
    tabular_map: Mapping[str, dict[str, str]] | None = None,
    fetched_at: str | None = None,
) -> list[dict[str, str]]:
    """Parse CDC FY 2027 order/codes addenda text into ADDED/DELETED/REVISED rows."""
    ts = fetched_at or _utc_now_iso()
    records: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    revise_from: dict[str, tuple[str, str | None]] = {}

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped in _SUMMARY_STOP_TOKENS:
            break

        match = _ADDENDA_LINE_RE.match(raw_line)
        if not match:
            continue

        action, flag, raw_code, tail = match.groups()
        code = format_icd10_code(raw_code)
        desc = _extract_addenda_desc(raw_line, tail)

        if action == "Add:":
            change_type = "ADDED"
            key = (code, change_type)
            if key not in seen_keys:
                seen_keys.add(key)
                records.append(
                    {
                        "code": code,
                        "change_type": change_type,
                        "description": desc,
                        "section_context": _build_section_context(
                            code, flag, tabular_map
                        ),
                        "fetched_at": ts,
                    }
                )
        elif action == "Delete:":
            change_type = "DELETED"
            key = (code, change_type)
            if key not in seen_keys:
                seen_keys.add(key)
                records.append(
                    {
                        "code": code,
                        "change_type": change_type,
                        "description": desc,
                        "section_context": _build_section_context(
                            code, flag, tabular_map
                        ),
                        "fetched_at": ts,
                    }
                )
        elif action == "Revise from:":
            revise_from[code] = (desc, flag)
        elif action == "Revise to:":
            old_info = revise_from.pop(code, None)
            if old_info and old_info[0] and old_info[0] != desc:
                combined_desc = f"{desc} (was: {old_info[0]})"
            else:
                combined_desc = desc
            key = (code, "REVISED")
            if key not in seen_keys:
                seen_keys.add(key)
                records.append(
                    {
                        "code": code,
                        "change_type": "REVISED",
                        "description": combined_desc,
                        "section_context": _build_section_context(
                            code, flag or (old_info[1] if old_info else None), tabular_map
                        ),
                        "fetched_at": ts,
                    }
                )

    return records


def sync_fy2027(
    conn: sqlite3.Connection,
    cache_dir: Path | str = RAW_FY2027_DIR,
    force_download: bool = False,
    session: requests.Session | None = None,
) -> dict[str, int]:
    """Download/cache CDC FY 2027 archives, parse all files, and upsert to SQLite."""
    archives = download_cdc_fy2027_archives(
        cache_dir=cache_dir,
        force_download=force_download,
        session=session,
    )
    fetched_at = _utc_now_iso()

    # 1. Parse official order file (*order*2027*.txt, excluding addenda).
    with zipfile.ZipFile(archives["descriptions"], "r") as zf_desc:
        order_member = find_zip_member(
            zf_desc, "*order*2027*.txt", exclude_substring="addenda"
        )
        if not order_member:
            raise FileNotFoundError(
                f"Could not locate *order*2027*.txt inside {archives['descriptions']}"
            )
        logger.info("Parsing order file member: %s", order_member)
        order_text = zf_desc.read(order_member).decode("utf-8", errors="replace")
        order_records = parse_order_file(order_text)
        billable_count = sum(1 for r in order_records if r["is_billable"] == 1)
        header_count = len(order_records) - billable_count
        logger.info(
            "Parsed %d FY 2027 order records (%d billable, %d headers).",
            len(order_records),
            billable_count,
            header_count,
        )

        # Save text-based addenda fallback from descriptions ZIP while open.
        order_addenda_member = find_zip_member(zf_desc, "*order*addenda*2027*.txt")
        codes_addenda_member = find_zip_member(zf_desc, "*codes*addenda*2027*.txt")
        fallback_addenda_member = order_addenda_member or codes_addenda_member
        fallback_addenda_text = (
            zf_desc.read(fallback_addenda_member).decode("utf-8", errors="replace")
            if fallback_addenda_member
            else ""
        )

    # 2. Parse official Tabular XML (*tabular*2027*.xml).
    with zipfile.ZipFile(archives["tabular"], "r") as zf_tab:
        tabular_member = find_zip_member(zf_tab, "*tabular*2027*.xml")
        if not tabular_member:
            raise FileNotFoundError(
                f"Could not locate *tabular*2027*.xml inside {archives['tabular']}"
            )
        logger.info("Parsing Tabular XML member: %s", tabular_member)
        with zf_tab.open(tabular_member, "r") as xml_fh:
            tabular_map = parse_tabular_xml(xml_fh)
        logger.info("Parsed %d Tabular XML diagnosis nodes.", len(tabular_map))

    # 3. Merge and upsert FY 2027 rules.
    rule_records = merge_fy2027_rules(order_records, tabular_map, fetched_at=fetched_at)
    rules_upserted = upsert_fy2027_rules(conn, rule_records)
    logger.info("Upserted %d rows into icd10_fy2027_rules.", rules_upserted)

    # 4. Inspect addenda ZIP; use structured text addendum if available, else fall back
    # to the official plain-text *order*addenda*2027*.txt inside descriptions ZIP.
    addenda_text = ""
    addenda_source = ""
    with zipfile.ZipFile(archives["addenda"], "r") as zf_add:
        txt_member = find_zip_member(zf_add, "*tabular*addenda*2027*.txt")
        if txt_member:
            addenda_text = zf_add.read(txt_member).decode("utf-8", errors="replace")
            addenda_source = f"{archives['addenda'].name}:{txt_member}"
        else:
            logger.info(
                "Archive %s contains PDF addenda only; using official plain-text "
                "addendum %s from %s.",
                archives["addenda"].name,
                fallback_addenda_member,
                archives["descriptions"].name,
            )

    if not addenda_text and fallback_addenda_text:
        addenda_text = fallback_addenda_text
        addenda_source = f"{archives['descriptions'].name}:{fallback_addenda_member}"

    change_records = (
        parse_addenda_text(addenda_text, tabular_map=tabular_map, fetched_at=fetched_at)
        if addenda_text
        else []
    )
    changes_upserted = upsert_fy2027_changes(conn, change_records)
    breakdown = dict(Counter(r["change_type"] for r in change_records))
    logger.info(
        "Parsed %d FY 2027 changes from %s (%s); upserted %d rows.",
        len(change_records),
        addenda_source or "none",
        breakdown,
        changes_upserted,
    )

    fts_count = rebuild_fy2027_fts_index(conn)
    logger.info("Rebuilt icd10_fy2027_fts index (%d rows).", fts_count)

    return {
        "rules_total": rules_upserted,
        "rules_billable": billable_count,
        "rules_headers": header_count,
        "changes_total": changes_upserted,
        "fts_indexed": fts_count,
    }
