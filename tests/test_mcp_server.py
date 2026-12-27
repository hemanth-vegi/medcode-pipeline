"""Offline in-memory tests for the deterministic MCP server (`api/mcp_server.py`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from api.mcp_server import mcp
from scraper.db import (
    get_connection,
    init_db,
    rebuild_fy2027_fts_index,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
    upsert_hcpcs_records,
)

EXPECTED_TOOLS = frozenset(
    {
        "lookup_icd10",
        "search_icd10",
        "hybrid_search_icd10",
        "scrub_claim",
        "lookup_hcpcs",
        "search_hcpcs",
        "search_fy2027_changes",
        "get_dataset_health",
    }
)


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _parse_tool_json(result: Any) -> dict[str, Any]:
    assert not result.is_error, f"Tool returned error: {result}"
    if isinstance(result.structured_content, dict):
        return result.structured_content
    assert result.content, "Expected non-empty tool content"
    return json.loads(result.content[0].text)


def _parse_resource_json(result: Any) -> dict[str, Any]:
    assert result.contents, "Expected non-empty resource contents"
    return json.loads(result.contents[0].text)


@pytest.fixture()
def seeded_mcp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    db_path = tmp_path / "test_mcp.db"
    ts = "2026-12-26T00:00:00Z"

    conn = get_connection(db_path)
    try:
        init_db(conn)
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "B20",
                    "code_nodot": "B20",
                    "is_billable": 1,
                    "short_description": "HIV disease",
                    "long_description": "Human immunodeficiency virus [HIV] disease",
                    "chapter_desc": "Certain infectious and parasitic diseases (A00-B99)",
                    "includes": "acquired immune deficiency syndrome [AIDS]",
                    "inclusion_terms": "",
                    "excludes1": "asymptomatic HIV infection status (Z21)",
                    "excludes2": "carrier of infectious disease (Z22.-)",
                    "code_first": "O98.7-",
                    "use_additional_code": "code(s) to identify all manifestations",
                    "fetched_at": ts,
                },
                {
                    "code": "Z21",
                    "code_nodot": "Z21",
                    "is_billable": 1,
                    "short_description": "Asymptomatic HIV infection status",
                    "long_description": (
                        "Asymptomatic human immunodeficiency virus [HIV] infection status"
                    ),
                    "chapter_desc": "Factors influencing health status (Z00-Z99)",
                    "includes": "",
                    "inclusion_terms": "HIV positive NOS",
                    "excludes1": "HIV disease (B20)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": ts,
                },
                {
                    "code": "Z20",
                    "code_nodot": "Z20",
                    "is_billable": 0,
                    "short_description": "Contact w and exposure to comm dis",
                    "long_description": (
                        "Contact with and (suspected) exposure to communicable diseases"
                    ),
                    "chapter_desc": "Factors influencing health status (Z00-Z99)",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "carrier of infectious disease (Z22.-)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": ts,
                },
                {
                    "code": "Z20.6",
                    "code_nodot": "Z206",
                    "is_billable": 1,
                    "short_description": "Contact w and exposure to HIV",
                    "long_description": (
                        "Contact with and (suspected) exposure to human "
                        "immunodeficiency virus [HIV]"
                    ),
                    "chapter_desc": "Factors influencing health status (Z00-Z99)",
                    "includes": "",
                    "inclusion_terms": "HIV exposure NOS",
                    "excludes1": "HIV infection status (Z21)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A",
                    "code_nodot": "M67A",
                    "is_billable": 0,
                    "short_description": "Plantar fasciitis",
                    "long_description": "Plantar fasciitis",
                    "chapter_desc": "Diseases of the musculoskeletal system (M00-M99)",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "Dupuytren (M72.0)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A02",
                    "code_nodot": "M67A02",
                    "is_billable": 1,
                    "short_description": "Plantar fasciitis, left foot",
                    "long_description": "Plantar fasciitis, left foot",
                    "chapter_desc": "Diseases of the musculoskeletal system (M00-M99)",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "Dupuytren (M72.0)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": ts,
                },
            ],
        )
        upsert_fy2027_changes(
            conn,
            [
                {
                    "code": "M72.2",
                    "change_type": "DELETED",
                    "description": "Plantar fascial fibromatosis",
                    "section_context": "M72",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A02",
                    "change_type": "ADDED",
                    "description": "Plantar fasciitis, left foot",
                    "section_context": "M67",
                    "fetched_at": ts,
                },
                {
                    "code": "Z20.6",
                    "change_type": "REVISED",
                    "description": "Updated exposure wording for HIV",
                    "section_context": "Z20",
                    "fetched_at": ts,
                },
            ],
        )
        upsert_hcpcs_records(
            conn,
            [
                {
                    "code": "K0001",
                    "description": "Standard wheelchair",
                    "fetched_at": ts,
                },
                {
                    "code": "G0432",
                    "description": "Infectious agent antigen detection HIV-1/HIV-2",
                    "fetched_at": ts,
                },
                {
                    "code": "E0100",
                    "description": "Cane, includes canes of all materials",
                    "fetched_at": ts,
                },
            ],
        )
        rebuild_fy2027_fts_index(conn)
    finally:
        conn.close()

    health_report_path = tmp_path / "health_report.json"
    health_report_path.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-26T19:21:28Z",
                "status": "healthy",
                "health_score": 100.0,
            }
        ),
        encoding="utf-8",
    )
    sync_metadata_path = tmp_path / "sync_metadata.json"
    sync_metadata_path.write_text(
        json.dumps(
            {
                "status": "success",
                "started_at": "2026-12-26T19:20:14Z",
                "finished_at": "2026-12-26T19:21:39Z",
                "duration_seconds": 85.068,
                "health_score": 100.0,
                "row_deltas": {"icd10_fy2027_rules": 0, "hcpcs_billing": 0},
                "rollback_available": True,
                "rolled_back": False,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("MEDCODE_DB_PATH", str(db_path))
    return {
        "db_path": db_path,
        "health_report_path": health_report_path,
        "sync_metadata_path": sync_metadata_path,
    }


@pytest.mark.anyio
async def test_list_tools_and_schemas(seeded_mcp_env: dict[str, Path]) -> None:
    async with Client(mcp, raise_exceptions=True) as client:
        listed = await client.list_tools()

    names = {tool.name for tool in listed.tools}
    assert names == EXPECTED_TOOLS
    for tool in listed.tools:
        assert isinstance(tool.input_schema, dict)
        assert tool.input_schema.get("type") == "object"


@pytest.mark.anyio
async def test_list_and_read_resources(seeded_mcp_env: dict[str, Path]) -> None:
    async with Client(mcp, raise_exceptions=True) as client:
        resources_result = await client.list_resources()
        templates_result = await client.list_resource_templates()

        resource_uris = {str(res.uri) for res in resources_result.resources}
        template_uris = {tmpl.uri_template for tmpl in templates_result.resource_templates}
        assert "medcode://health" in resource_uris
        assert "medcode://icd10/{code}" in template_uris

        health_payload = _parse_resource_json(await client.read_resource("medcode://health"))
        assert health_payload["status"] == "ok"
        assert health_payload["table_counts"]["icd10_fy2027_rules"] == 6
        assert health_payload["health_report"]["health_score"] == 100.0
        assert health_payload["sync_metadata"]["status"] == "success"

        icd_payload = _parse_resource_json(await client.read_resource("medcode://icd10/Z206"))
        assert icd_payload["found"] is True
        assert icd_payload["code"] == "Z20.6"
        assert icd_payload["billable"] is True


@pytest.mark.anyio
async def test_lookup_icd10_dotted_dotless_and_unknown(
    seeded_mcp_env: dict[str, Path],
) -> None:
    async with Client(mcp, raise_exceptions=True) as client:
        dotted = _parse_tool_json(await client.call_tool("lookup_icd10", {"code": "Z20.6"}))
        dotless = _parse_tool_json(await client.call_tool("lookup_icd10", {"code": "z206"}))
        missing = _parse_tool_json(await client.call_tool("lookup_icd10", {"code": "ZZZ999"}))

    assert dotted["found"] is True
    assert dotted["code"] == "Z20.6"
    assert dotted["billable"] is True
    assert dotted["short_desc"] == "Contact w and exposure to HIV"
    assert dotted["excludes1"] == "HIV infection status (Z21)"

    assert dotless["found"] is True
    assert dotless["code"] == "Z20.6"

    assert missing["found"] is False
    assert missing["code"] == "ZZZ.999"
    assert "not found" in missing["error"].lower()


@pytest.mark.anyio
async def test_search_icd10_billable_and_limit_clamping(
    seeded_mcp_env: dict[str, Path],
) -> None:
    async with Client(mcp, raise_exceptions=True) as client:
        all_matches = _parse_tool_json(
            await client.call_tool(
                "search_icd10",
                {"query": "plantar fasciitis", "billable_only": False, "limit": 10},
            )
        )
        billable_only = _parse_tool_json(
            await client.call_tool(
                "search_icd10",
                {"query": "plantar fasciitis", "billable_only": True, "limit": 10},
            )
        )
        clamped = _parse_tool_json(
            await client.call_tool(
                "search_icd10",
                {"query": "HIV", "billable_only": False, "limit": 999},
            )
        )

    all_codes = {item["code"] for item in all_matches["results"]}
    billable_codes = {item["code"] for item in billable_only["results"]}
    assert "M67.A" in all_codes
    assert "M67.A02" in all_codes
    assert "M67.A" not in billable_codes
    assert "M67.A02" in billable_codes
    assert clamped["limit"] == 50


@pytest.mark.anyio
async def test_scrub_claim_detects_excludes1_header_and_deleted(
    seeded_mcp_env: dict[str, Path],
) -> None:
    async with Client(mcp, raise_exceptions=True) as client:
        result = _parse_tool_json(
            await client.call_tool(
                "scrub_claim",
                {
                    "icd10_codes": ["B20", "Z21", "Z20", "M72.2", "M67.A02"],
                    "hcpcs_codes": ["K0001"],
                },
            )
        )

    assert result["claim_status"] == "FAIL"
    assert result["error_count"] >= 3
    assert result["denial_risk_score"] >= 80
    assert result["denial_risk_level"] == "CRITICAL"
    issue_rules = {(issue["rule"], issue["code"]) for issue in result["issues"]}
    assert ("EXCLUDES1_CONFLICT", "B20 / Z21") in issue_rules
    assert ("NON_BILLABLE_HEADER", "Z20") in issue_rules
    assert ("DELETED_FY2027", "M72.2") in issue_rules
    m72_entry = next(r for r in result["icd10_results"] if r["normalized_code"] == "M72.2")
    assert m72_entry["suggested_replacements"][0]["code"] == "M67.A02"
    assert any(c["code_a"] == "B20" and c["code_b"] == "Z21" for c in result["conflicts"])
    assert result["hcpcs_results"][0]["valid"] is True


@pytest.mark.anyio
async def test_hybrid_search_icd10_tool_in_memory(
    seeded_mcp_env: dict[str, Path],
) -> None:
    async with Client(mcp, raise_exceptions=True) as client:
        lay = _parse_tool_json(
            await client.call_tool(
                "hybrid_search_icd10",
                {"query": "heel pain", "billable_only": True, "limit": 10},
            )
        )
        typo = _parse_tool_json(
            await client.call_tool(
                "hybrid_search_icd10",
                {"query": "fasciits", "billable_only": False, "limit": 999},
            )
        )

    assert "plantar fasciitis" in lay["expanded_terms"]
    assert lay["items"][0]["code"] == "M67.A02"
    assert lay["items"][0]["billable"] is True

    assert typo["limit"] == 50
    assert "fasciitis" in typo["corrected_terms"]
    assert any(item["code"] == "M67.A02" for item in typo["items"])


@pytest.mark.anyio
async def test_hcpcs_fy2027_changes_and_dataset_health(
    seeded_mcp_env: dict[str, Path],
) -> None:
    async with Client(mcp, raise_exceptions=True) as client:
        hcpcs_ok = _parse_tool_json(await client.call_tool("lookup_hcpcs", {"code": "k0001"}))
        hcpcs_miss = _parse_tool_json(await client.call_tool("lookup_hcpcs", {"code": "X9999"}))
        hcpcs_search = _parse_tool_json(
            await client.call_tool("search_hcpcs", {"query": "wheelchair", "limit": 100})
        )

        deleted = _parse_tool_json(
            await client.call_tool(
                "search_fy2027_changes",
                {"change_type": "deleted", "query": "M722", "limit": 10},
            )
        )
        kw_match = _parse_tool_json(
            await client.call_tool(
                "search_fy2027_changes",
                {"query": "fasciitis", "limit": 10},
            )
        )
        invalid_type = _parse_tool_json(
            await client.call_tool(
                "search_fy2027_changes",
                {"change_type": "BOGUS"},
            )
        )

        health_full = _parse_tool_json(await client.call_tool("get_dataset_health", {}))

        # Remove metadata files to verify graceful missing-file handling.
        seeded_mcp_env["health_report_path"].unlink()
        seeded_mcp_env["sync_metadata_path"].unlink()
        health_no_meta = _parse_tool_json(await client.call_tool("get_dataset_health", {}))

    assert hcpcs_ok["found"] is True
    assert hcpcs_ok["code"] == "K0001"
    assert hcpcs_miss["found"] is False

    assert hcpcs_search["limit"] == 50
    assert hcpcs_search["total"] == 1
    assert hcpcs_search["results"][0]["code"] == "K0001"

    assert deleted["total"] == 1
    assert deleted["results"][0]["code"] == "M72.2"
    assert deleted["results"][0]["change_type"] == "DELETED"

    assert kw_match["total"] == 1
    assert kw_match["results"][0]["code"] == "M67.A02"

    assert "error" in invalid_type
    assert invalid_type["total"] == 0

    assert health_full["status"] == "ok"
    assert health_full["table_counts"]["hcpcs_billing"] == 3
    assert health_full["table_counts"]["icd10_fy2027_changes"] == 3
    assert health_full["health_report"]["available"] is True
    assert health_full["health_report"]["health_score"] == 100.0
    assert health_full["sync_metadata"]["available"] is True
    assert health_full["sync_metadata"]["status"] == "success"

    assert health_no_meta["status"] == "ok"
    assert health_no_meta["health_report"]["available"] is False
    assert health_no_meta["sync_metadata"]["available"] is False
