"""Unit tests for medcode-pipeline harvesters, retries, SQLite, and CSV exports."""

from __future__ import annotations

import csv
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from scraper.config import HCPCS_DISPLAY_FIELDS, HCPCS_SEARCH_FIELDS
from scraper.db import (
    export_all_csvs,
    get_connection,
    get_table_counts,
    init_db,
    upsert_hcpcs_records,
    upsert_icd10_records,
    upsert_terminology_records,
)
from scraper.harvester import (
    ClinicalTablesClient,
    MedCodeHarvester,
    clean_cell,
    extract_category_prefix,
    normalize_code_list,
)


def _mock_response(status_code: int, json_data=None, headers=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_data
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(
            f"HTTP {status_code}", response=resp
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


def test_clean_cell_and_normalize_code_list() -> None:
    assert clean_cell(None) == ""
    assert clean_cell("  HIV   disease \n ") == "HIV disease"
    assert clean_cell(["HIV+", "  HTLV3-pos ", "", None]) == "HIV+; HTLV3-pos"
    assert normalize_code_list("B20, P35.8; b20 , ") == "B20; P35.8"
    assert normalize_code_list("E11.9?, B20??, Z21 ?") == "E11.9; B20; Z21"
    assert extract_category_prefix("Z20.6") == "Z20"
    assert extract_category_prefix("B20") == "B20"


def test_harvest_icd10_parses_rows_and_category_prefix() -> None:
    session = MagicMock()
    session.get.return_value = _mock_response(
        200,
        [
            2,
            ["B20", "Z20.6"],
            None,
            [
                ["B20", "Human immunodeficiency virus [HIV] disease"],
                [
                    "Z20.6",
                    "Contact with and (suspected) exposure to human immunodeficiency virus [HIV]",
                ],
            ],
        ],
    )
    client = ClinicalTablesClient(session=session, delay_seconds=0)
    harvester = MedCodeHarvester(client=client)

    records = harvester.harvest_icd10_query("B20", max_list=10)
    assert len(records) == 2
    assert records[0]["code"] == "B20"
    assert records[0]["category_prefix"] == "B20"
    assert records[1]["code"] == "Z20.6"
    assert records[1]["category_prefix"] == "Z20"
    assert records[0]["fetched_at"].endswith("Z")


def test_harvest_hcpcs_uses_valid_search_and_display_fields() -> None:
    session = MagicMock()
    session.get.return_value = _mock_response(
        200,
        [
            2,
            ["G0432", "J1815"],
            None,
            [
                ["G0432", "Eia hiv-1/hiv-2 screen"],
                ["J1815", "Insulin injection"],
            ],
        ],
    )
    client = ClinicalTablesClient(session=session, delay_seconds=0)
    harvester = MedCodeHarvester(client=client)

    records = harvester.harvest_hcpcs_query("HIV", max_list=25)
    assert len(records) == 2
    assert records[0]["code"] == "G0432"
    assert records[0]["description"] == "Eia hiv-1/hiv-2 screen"

    called_params = session.get.call_args.kwargs["params"]
    assert called_params["sf"] == HCPCS_SEARCH_FIELDS
    assert called_params["df"] == HCPCS_DISPLAY_FIELDS
    assert called_params["maxList"] == 25


def test_harvest_terminology_handles_list_cells_and_extra_fields() -> None:
    session = MagicMock()
    session.get.return_value = _mock_response(
        200,
        [
            2,
            ["c1", "c2"],
            {
                "icd10cm_codes": ["Z21", "B20, P35.8"],
                "synonyms": [["HIV+", "HTLV3-pos"], []],
            },
            [
                ["HIV positive", "HIV positive", "Z21", "HIV+,HTLV3-pos"],
                ["HIV - Congenital", "HIV - Congenital", ["B20", "P35.8"], ["congenital HIV"]],
            ],
        ],
    )
    client = ClinicalTablesClient(session=session, delay_seconds=0)
    harvester = MedCodeHarvester(client=client)

    records = harvester.harvest_terminology_query("HIV", max_list=50)
    assert len(records) == 2
    assert records[0]["primary_name"] == "HIV positive"
    assert records[0]["icd10_codes"] == "Z21"
    assert records[0]["synonyms"] == "HIV+; HTLV3-pos"
    assert records[1]["primary_name"] == "HIV - Congenital"
    assert records[1]["icd10_codes"] == "B20; P35.8"
    assert records[1]["synonyms"] == "congenital HIV"


def test_client_retries_on_429_and_5xx_with_backoff() -> None:
    session = MagicMock()
    session.get.side_effect = [
        _mock_response(429),
        _mock_response(503),
        _mock_response(200, [1, ["B20"], None, [["B20", "HIV disease"]]]),
    ]
    sleeps: list[float] = []
    client = ClinicalTablesClient(
        session=session,
        delay_seconds=0,
        max_retries=3,
        backoff_base=1.0,
        sleep_fn=sleeps.append,
    )

    total, codes, _extra, rows = client.search("https://example.test/api", {"terms": "B20"})
    assert total == 1
    assert codes == ["B20"]
    assert rows == [["B20", "HIV disease"]]
    assert sleeps == [1.0, 2.0]
    assert session.get.call_count == 3


def test_client_raises_after_exhausting_network_retries() -> None:
    session = MagicMock()
    session.get.side_effect = requests.ConnectionError("connection reset")
    sleeps: list[float] = []
    client = ClinicalTablesClient(
        session=session,
        delay_seconds=0,
        max_retries=2,
        backoff_base=0.5,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(RuntimeError, match="failed after 2 retries"):
        client.search("https://example.test/api", {"terms": "B20"})

    assert session.get.call_count == 3
    assert sleeps == [0.5, 1.0]


def test_client_enforces_rate_limit_delay() -> None:
    session = MagicMock()
    session.get.return_value = _mock_response(200, [0, [], None, []])
    now = {"t": 10.0}
    sleeps: list[float] = []

    def clock() -> float:
        return now["t"]

    def fake_sleep(duration: float) -> None:
        sleeps.append(round(duration, 3))
        now["t"] += duration

    client = ClinicalTablesClient(
        session=session,
        delay_seconds=0.3,
        sleep_fn=fake_sleep,
        clock_fn=clock,
    )
    client.search("https://example.test/api", {"terms": "one"})
    now["t"] += 0.1
    client.search("https://example.test/api", {"terms": "two"})

    assert sleeps == [0.2]


def test_sqlite_idempotent_upserts_and_csv_exports(tmp_path: Path) -> None:
    db_path = tmp_path / "test_med.db"
    out_dir = tmp_path / "exports"
    conn = get_connection(db_path)
    try:
        init_db(conn)

        upsert_icd10_records(
            conn,
            [
                {
                    "code": "B20",
                    "description": "Old HIV desc",
                    "category_prefix": "B20",
                    "fetched_at": "2026-01-01T00:00:00Z",
                },
                {
                    "code": "Z20.6",
                    "description": "Contact with and (suspected) exposure to HIV",
                    "category_prefix": "Z20",
                    "fetched_at": "2026-01-01T00:00:00Z",
                },
            ],
        )
        # Re-upsert B20 with updated description to verify idempotency.
        upsert_icd10_records(
            conn,
            [
                {
                    "code": "B20",
                    "description": "Human immunodeficiency virus [HIV] disease",
                    "category_prefix": "B20",
                    "fetched_at": "2026-01-02T00:00:00Z",
                }
            ],
        )
        upsert_hcpcs_records(
            conn,
            [
                {
                    "code": "G0432",
                    "description": "Eia hiv-1/hiv-2 screen",
                    "fetched_at": "2026-01-02T00:00:00Z",
                }
            ],
        )
        upsert_terminology_records(
            conn,
            [
                {
                    "primary_name": "HIV - Congenital",
                    "consumer_name": "HIV - Congenital",
                    "icd10_codes": "B20; P35.8; Z20.6",
                    "synonyms": "congenital HIV",
                    "fetched_at": "2026-01-02T00:00:00Z",
                }
            ],
        )

        counts = get_table_counts(conn)
        assert counts == {
            "icd10_diagnosis": 2,
            "hcpcs_billing": 1,
            "medical_terminology": 1,
            "icd10_fy2027_rules": 0,
            "icd10_fy2027_changes": 0,
        }

        exports = export_all_csvs(conn, output_dir=out_dir)
        assert set(exports.keys()) == {
            "icd10_diagnosis",
            "hcpcs_billing",
            "medical_terminology",
            "client_sample_crosswalk",
        }

        with (out_dir / "client_sample_crosswalk.csv").open(
            encoding="utf-8", newline=""
        ) as fh:
            reader = list(csv.DictReader(fh))

        assert list(reader[0].keys()) == [
            "primary_name",
            "consumer_name",
            "icd10_code",
            "official_icd10_description",
            "synonyms",
            "is_billable",
            "excludes1",
            "excludes2",
            "use_additional_code",
        ]
        # P35.8 is not in icd10_diagnosis so only B20 and Z20.6 match.
        assert [r["icd10_code"] for r in reader] == ["B20", "Z20.6"]
        assert reader[0]["official_icd10_description"] == (
            "Human immunodeficiency virus [HIV] disease"
        )
    finally:
        conn.close()


def test_harvest_all_terminology_paginates_strips_qmarks_and_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scraper.harvester as harvester_mod

    upsert_calls: list[int] = []
    real_upsert = harvester_mod.upsert_terminology_records

    def spy_upsert(conn, records):
        records_list = list(records)
        upsert_calls.append(len(records_list))
        return real_upsert(conn, records_list)

    monkeypatch.setattr(harvester_mod, "upsert_terminology_records", spy_upsert)

    mock_client = MagicMock()
    mock_client.search.side_effect = [
        (
            3,
            ["c1", "c2"],
            {
                "icd10cm_codes": ["E11.9?", "I10"],
                "synonyms": [["adult onset diabetes", "T2DM"], ["high blood pressure"]],
            },
            [
                ["Type 2 diabetes", "Diabetes", "E11.9?", ""],
                ["Hypertension", "High BP", "", ""],
            ],
        ),
        (
            3,
            ["c2", "c3"],
            {
                "icd10cm_codes": ["I10", "J45.909??"],
                "synonyms": [["dup"], ["reactive airway"]],
            },
            [
                ["Hypertension", "High BP", "I10", "dup"],
                ["Asthma", "Asthma", "J45.909??", ""],
            ],
        ),
    ]

    conn = get_connection(tmp_path / "term_bulk.db")
    try:
        init_db(conn)
        harvester = MedCodeHarvester(client=mock_client)
        total = harvester.harvest_all_terminology(conn, page_size=2, max_offset=10)
        assert total == 3
        # Called once per page rather than row-by-row.
        assert upsert_calls == [2, 1]

        # Ensure maxList is never mixed with count/offset.
        for call in mock_client.search.call_args_list:
            params = call.args[1]
            assert "maxList" not in params
            assert params["count"] == 2

        rows = {
            r["primary_name"]: dict(r)
            for r in conn.execute("SELECT * FROM medical_terminology").fetchall()
        }
        assert set(rows.keys()) == {"Type 2 diabetes", "Hypertension", "Asthma"}
        assert rows["Type 2 diabetes"]["icd10_codes"] == "E11.9"
        assert rows["Type 2 diabetes"]["synonyms"] == "adult onset diabetes; T2DM"
        assert rows["Hypertension"]["icd10_codes"] == "I10"
        assert rows["Hypertension"]["synonyms"] == "high blood pressure"
        assert rows["Asthma"]["icd10_codes"] == "J45.909"
        assert rows["Asthma"]["synonyms"] == "reactive airway"
    finally:
        conn.close()


def test_harvest_all_terminology_falls_back_to_letters_and_respects_max_offset(
    tmp_path: Path,
) -> None:
    def fake_search(_endpoint, params):
        term = params["terms"]
        offset = params["offset"]
        if term == "":
            return (0, [], None, [])
        if term == "a" and offset == 0:
            return (
                1,
                ["c1"],
                {"icd10cm_codes": ["J45.909?"], "synonyms": [["wheezing"]]},
                [["Asthma", "Asthma", "J45.909?", ""]],
            )
        return (0, [], None, [])

    mock_client = MagicMock()
    mock_client.search.side_effect = fake_search

    conn = get_connection(tmp_path / "term_fallback.db")
    try:
        init_db(conn)
        harvester = MedCodeHarvester(client=mock_client)
        total = harvester.harvest_all_terminology(conn, page_size=500, max_offset=1000)
        assert total == 1
        terms_called = [call.args[1]["terms"] for call in mock_client.search.call_args_list]
        assert terms_called[0] == ""
        assert "a" in terms_called and "z" in terms_called
        row = conn.execute("SELECT icd10_codes FROM medical_terminology").fetchone()
        assert row["icd10_codes"] == "J45.909"
    finally:
        conn.close()

    # Safety stop at offset >= max_offset.
    loop_client = MagicMock()
    loop_client.search.side_effect = lambda _ep, params: (
        5000,
        ["c"],
        {"icd10cm_codes": ["B20"], "synonyms": [[]]},
        [[f"Cond {params['offset']}-{i}", "C", "B20", ""] for i in range(2)],
    )
    conn2 = get_connection(tmp_path / "term_cap.db")
    try:
        init_db(conn2)
        harvester2 = MedCodeHarvester(client=loop_client)
        upserted = harvester2.harvest_all_terminology(conn2, page_size=2, max_offset=4)
        assert upserted == 4
        offsets = [call.args[1]["offset"] for call in loop_client.search.call_args_list]
        assert offsets == [0, 2]
    finally:
        conn2.close()


class _FakeTerminologyClient:
    """Serves `direct` rows for an empty search and `letter` rows for the letter "a"."""

    def __init__(self, direct: int, letter: int) -> None:
        self.totals = {"": direct, "a": letter}

    def search(self, endpoint, params):
        total = self.totals.get(params["terms"], 0)
        offset = int(params.get("offset", 0))
        n = max(0, min(int(params["count"]), total - offset))
        rows = [
            [f"{params['terms']}n{offset + i}", "consumer", "E11.9?; I10?", ""]
            for i in range(n)
        ]
        extra_fields = {"synonyms": [["x", "y"]] * n, "icd10cm_codes": ["E11.9?"] * n}
        return total, [], extra_fields, rows


def _harvest_all(monkeypatch, direct: int, letter: int):
    from scraper.harvester import MedCodeHarvester

    batches = []

    def fake_upsert(conn, records):
        batches.append(list(records))
        return len(records)

    monkeypatch.setattr("scraper.harvester.upsert_terminology_records", fake_upsert)
    harvester = MedCodeHarvester(client=_FakeTerminologyClient(direct, letter))
    return harvester.harvest_all_terminology(None), batches


def test_harvest_all_terminology_letter_fallback_reads_every_page(monkeypatch) -> None:
    total, batches = _harvest_all(monkeypatch, direct=0, letter=700)
    assert total == 700
    assert [len(batch) for batch in batches] == [500, 200]
