"""Offline unit tests for scraper/hcpcs_bulk.py."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from scraper.db import get_connection, init_db
from scraper.hcpcs_bulk import (
    discover_cms_hcpcs_zip_url,
    download_cms_hcpcs_zip,
    harvest_hcpcs_from_nlm,
    parse_cms_hcpcs_zip,
    sync_hcpcs,
)

SAMPLE_CMS_HTML = """
<html><body>
  <a href="/files/zip/july-2025-alpha-numeric-hcpcs-file.zip">
    July 2025 Alpha-Numeric HCPCS File (ZIP)
  </a>
  <a href="/files/zip/october-2026-alpha-numeric-hcpcs-file.zip">
    October 2026 Alpha-Numeric HCPCS File (ZIP)
  </a>
  <a href="/files/zip/january-2026-alpha-numeric-hcpcs-file.zip">
    January 2026 Alpha-Numeric HCPCS File (ZIP)
  </a>
  <a href="/files/pdf/something-else.pdf">PDF doc</a>
</body></html>
"""


def _make_zip_file(dest: Path, members: dict[str, bytes]) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return dest


def test_discover_cms_hcpcs_zip_url_picks_newest() -> None:
    url = discover_cms_hcpcs_zip_url(
        SAMPLE_CMS_HTML,
        base_url="https://www.cms.gov/medicare/coding-billing/healthcare-common-procedure-system/quarterly-update",
    )
    assert url == "https://www.cms.gov/files/zip/october-2026-alpha-numeric-hcpcs-file.zip"
    assert discover_cms_hcpcs_zip_url("<html><body>No zips here</body></html>") is None


def test_download_cms_hcpcs_zip_caches_and_force_downloads(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("HCPC2026_OCT_ANWEB.csv", b"HCPC,LONG_DESCRIPTION\nA0021,Ambulance\n")
    zip_bytes = buf.getvalue()

    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.text = SAMPLE_CMS_HTML
    html_resp.raise_for_status.return_value = None

    zip_resp = MagicMock()
    zip_resp.status_code = 200
    zip_resp.raise_for_status.return_value = None
    zip_resp.iter_content.return_value = [zip_bytes]
    zip_resp.__enter__.return_value = zip_resp
    zip_resp.__exit__.return_value = False

    session = MagicMock()
    session.get.side_effect = [html_resp, zip_resp, html_resp, html_resp, zip_resp]

    first = download_cms_hcpcs_zip(cache_dir=tmp_path, force_download=False, session=session)
    assert first.name == "october-2026-alpha-numeric-hcpcs-file.zip"
    assert first.exists()
    # 1 HTML + 1 ZIP download
    assert session.get.call_count == 2

    # Second call reuses cache (only HTML discovery, no ZIP re-download).
    second = download_cms_hcpcs_zip(cache_dir=tmp_path, force_download=False, session=session)
    assert second == first
    assert session.get.call_count == 3

    # force_download=True re-downloads ZIP.
    download_cms_hcpcs_zip(cache_dir=tmp_path, force_download=True, session=session)
    assert session.get.call_count == 5


def test_parse_cms_hcpcs_zip_anweb_fixed_width_and_continuation(tmp_path: Path) -> None:
    line1 = (
        "A0021     3"
        + "Ambulance service, outside state per mile,".ljust(80)
        + "Outside state ambulance".ljust(28)
    )
    line2 = "A0021     4" + "transport (Medicaid or non-Medicaid)".ljust(80)
    line3 = "G0432     7" + "".ljust(80) + "Eia hiv-1/hiv-2 screen".ljust(28)
    anweb_txt = "\n".join([line1, line2, line3]).encode("utf-8")

    zip_path = _make_zip_file(tmp_path / "anweb.zip", {"HCPC2026_OCT_ANWEB.txt": anweb_txt})
    records = parse_cms_hcpcs_zip(zip_path, fetched_at="2026-12-24T00:00:00Z")
    assert len(records) == 2
    by_code = {r["code"]: r for r in records}
    assert by_code["A0021"]["description"] == (
        "Ambulance service, outside state per mile, transport (Medicaid or non-Medicaid)"
    )
    assert by_code["G0432"]["description"] == "Eia hiv-1/hiv-2 screen"


def test_parse_cms_hcpcs_zip_csv_and_unsupported_error(tmp_path: Path) -> None:
    csv_data = (
        b"HCPC,SHORT_DESCRIPTION,LONG_DESCRIPTION\n"
        b"J1815,Insulin injection,Injection, insulin, per 5 units\n"
        b"A0021,Outside state amb,\n"
        b"J1815,Duplicate,Duplicate desc\n"
    )
    csv_zip = _make_zip_file(tmp_path / "hcpcs.zip", {"hcpcs_codes.csv": csv_data})
    records = parse_cms_hcpcs_zip(csv_zip, fetched_at="2026-12-24T00:00:00Z")
    assert [r["code"] for r in records] == ["A0021", "J1815"]
    assert records[0]["description"] == "Outside state amb"

    pdf_zip = _make_zip_file(tmp_path / "pdf_only.zip", {"notes.pdf": b"%PDF-1.4"})
    with pytest.raises(ValueError, match="Unsupported CMS HCPCS archive format"):
        parse_cms_hcpcs_zip(pdf_zip)


def test_harvest_hcpcs_from_nlm_paginates_dedups_and_caps_offset() -> None:
    mock_client = MagicMock()

    def fake_search(_endpoint, params):
        term = params["terms"]
        offset = params["offset"]
        if term == "A" and offset == 0:
            return (3, ["A0021", "A0080"], None, [["A0021", "Amb 1"], ["A0080", "Escort"]])
        if term == "A" and offset == 2:
            return (3, ["A0080", "A0100"], None, [["A0080", "Escort dup"], ["A0100", "Taxi"]])
        if term == "B" and offset == 0:
            return (1, ["B4034"], None, [["B4034", "Enteral feed"]])
        return (0, [], None, [])

    mock_client.search.side_effect = fake_search
    records = harvest_hcpcs_from_nlm(
        client=mock_client,
        prefixes="AB",
        page_size=2,
        max_offset=4,
    )
    assert [r["code"] for r in records] == ["A0021", "A0080", "A0100", "B4034"]


def test_sync_hcpcs_falls_back_to_nlm_on_cms_403(tmp_path: Path) -> None:
    cms_resp = MagicMock()
    cms_resp.status_code = 403
    cms_resp.raise_for_status.side_effect = requests.HTTPError("403 Forbidden", response=cms_resp)
    session = MagicMock()
    session.get.return_value = cms_resp

    mock_client = MagicMock()
    mock_client.search.side_effect = [
        (1, ["A0021"], None, [["A0021", "Outside state ambulance serv"]]),
        (1, ["G0432"], None, [["G0432", "Eia hiv-1/hiv-2 screen"]]),
    ] + [(0, [], None, [])] * 20

    conn = get_connection(tmp_path / "hcpcs_sync.db")
    try:
        init_db(conn)
        result = sync_hcpcs(
            conn,
            cache_dir=tmp_path / "cache",
            session=session,
            client=mock_client,
        )
        assert result["source"] == "nlm_api_fallback"
        assert result["upserted"] == 2
        cnt = conn.execute("SELECT COUNT(*) FROM hcpcs_billing").fetchone()[0]
        assert cnt == 2
    finally:
        conn.close()
