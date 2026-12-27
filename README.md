# medcode-pipeline

[![CI](https://github.com/hemanth-vegi/medcode-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/hemanth-vegi/medcode-pipeline/actions/workflows/ci.yml)

A production-ready Python data harvesting, payer-grade clinical rules scrubbing, hybrid clinical retrieval, and API/MCP serving pipeline that collects public medical coding (`ICD-10-CM`), medical billing (`HCPCS Level II`), and medical terminology/crosswalk data from the **NIH/NLM Clinical Tables v3 APIs** and official **CDC FY 2027 ICD-10-CM release archives**, indexes everything in SQLite (B-tree + FTS5), fuses **3-signal Hybrid Clinical Search (Reciprocal Rank Fusion)** with zero external ML dependencies, audits claims with **Clinical Rules Engine v2** (`Excludes1`, `Excludes2`, `Code First` sequencing, `Use Additional Code`, `Deleted FY 2027` replacement resolution, duplicates, and Denial Risk Scoring), and serves an interactive **Web UI + FastAPI + 8-tool MCP v2 Server** via **Docker**.

**Data Health Score: `100.00 / 100.00`** (`0` invalid ICD-10-CM codes across 98,403 FY 2027 rules, including modern CDC Chapter 17 `QA0`/`QA1` genetic disorder codes and `U07`/`U09` codes).

## Architecture

```text
NIH/NLM Clinical Tables v3 API ──┐
                                 ├─► scraper/ ──► data/medical_coding.db (B-tree + FTS5)
CDC FY 2027 Official Releases ───┘       │                     │
                                         │        ┌────────────┴────────────────────┐
                                         ▼        ▼                                 ▼
                                  Client CSVs   3-Signal Hybrid Search (RRF)    Clinical Rules Engine v2
                                  & eval/       (FTS5 + Terminology + Trigram)  (Replacements + Risk Score)
                                                  │                                 │
                                                  └────────────┬────────────────────┘
                                                               ▼
                                             FastAPI + Web UI + OTel/Prom + MCP v2 (:8000)
```

## Project Layout

```text
medcode-pipeline/
├── api/
│   ├── __init__.py
│   ├── app.py           # FastAPI validation, Hybrid RRF, Claim Scrubber v2, FTS5, /metrics & Web UI
│   ├── mcp_server.py    # Deterministic MCP v2 server (8 tools, 2 resources, read-only SQLite)
│   ├── observability.py # OpenTelemetry tracing, JSON logging & Prometheus metrics
│   └── static/
│       └── index.html   # Self-contained 3-tab dashboard (zero CDN / build step)
├── eval/
│   ├── __init__.py
│   ├── golden_queries.json # 30 clinical/lay/typo/FY27 queries + 10 clinical claim cases
│   └── benchmark.py     # Quantitative FTS5 vs. Hybrid RRF & Rules Engine v2 benchmark
├── observability/
│   ├── prometheus.yml   # Scrapes medcode-api:8000/metrics every 15s
│   └── grafana/         # Auto-provisioned Prometheus datasource + overview dashboard
├── scraper/
│   ├── __init__.py
│   ├── atomic_sync.py   # Staging DB build, quality gate, atomic swap & rollback
│   ├── config.py        # API URLs, CDC/CMS URLs, headers, rate limits, seeds
│   ├── db.py            # SQLite schema, indexes, FTS5, ICD-10/HCPCS lookups, exports
│   ├── harvester.py     # Rate-limited NLM HTTP client + full terminology harvester + backfill
│   ├── hcpcs_bulk.py    # Full HCPCS Level II bulk harvester (CMS ZIP + NLM A-V fallback)
│   ├── hybrid_search.py # Zero-bloat 3-signal Hybrid Clinical Search Engine (RRF)
│   ├── quality.py       # Automated Data Health & Quality Gate (health_report.json)
│   ├── replacements.py  # Deterministic FY 2027 deleted-code replacement resolver
│   ├── scrubber.py      # Clinical Rules Engine v2 & Claim Scrubber (denial risk scoring)
│   └── cdc_fy2027.py    # Official CDC FY 2027 downloader, order/XML/addenda parser
├── samples/             # Git-tracked demo artifacts (< 30 KB total)
│   ├── sample_fy2027_changes_top25.csv
│   ├── sample_claims_input.csv
│   └── sample_claims_scrubbed.csv
├── tests/
│   ├── test_api.py
│   ├── test_atomic_sync.py
│   ├── test_cdc_fy2027.py
│   ├── test_harvester.py
│   ├── test_hcpcs_bulk.py
│   ├── test_hybrid_search.py
│   ├── test_mcp_server.py
│   ├── test_observability.py
│   ├── test_quality.py
│   ├── test_replacements.py
│   └── test_scrubber.py
├── .github/
│   ├── dependabot.yml   # Weekly updates for pip, docker, and github-actions
│   └── workflows/
│       ├── ci.yml            # 3-stage DevSecOps CI/CD: lint/test, Trivy/Docker, GHCR/SBOM
│       └── scheduled-etl.yml # Weekly atomic ETL sync + audit artifact uploads
├── data/
│   ├── .gitkeep         # Generated medical_coding.db, CSV exports, health_report.json (gitignored)
│   └── raw/             # Cached CDC FY 2027 and CMS HCPCS ZIPs (gitignored)
├── Dockerfile           # Multi-stage python:3.11-slim non-root container with OCI labels
├── .dockerignore
├── docker-compose.yml   # Mounts ./data:/app/data:ro
├── main.py              # CLI entry point
├── mcp_config.example.json # Ready-to-copy stdio MCP host config (Claude, VS Code, Cursor)
├── pyproject.toml       # Ruff 0.9+ lint, format, and security rules
├── pytest.ini           # Enables bare `pytest -v` in PowerShell and CI
├── requirements.txt
├── requirements-dev.txt # Dev/CI dependencies (ruff, pyyaml)
├── .gitignore
└── README.md
```

## Setup (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## Pipeline CLI Usage

```powershell
# Phase 1: NLM API harvester + automatic crosswalk backfill
python main.py

# Phase 2A: Full sync including official CDC FY 2027 rules, changes & FTS5 index
python main.py --sync-fy2027

# Force re-download cached ZIPs and export focused specialty pitch CSV
python main.py --sync-fy2027 --force-download --specialty-prefix B20 Z20 M67

# Phase 2C: Rebuild SQLite B-tree + FTS5 indexes without network calls
python main.py --build-index

# Sprint 1: Full NLM Medical Terminology (~2,400+ conditions) + backfill
python main.py --sync-terminology

# Sprint 1: Full HCPCS Level II catalog (~8,700+ codes; CMS ZIP primary, NLM A-V fallback)
python main.py --sync-hcpcs

# Stage 3: Automated Data Health & Quality Gate (writes data/health_report.json — 100.00/100)
python main.py --health-check

# Stage 3/5: Batch-scrub a claims CSV (writes claim_status, error_count, issue_summary, conflicts, warning_count, denial_risk_score, denial_risk_level)
python main.py --scrub-csv samples/sample_claims_input.csv --scrub-out samples/sample_claims_scrubbed.csv

# Stage 5: Quantitative benchmark (Baseline FTS5 vs. 3-Signal Hybrid RRF + 10 clinical claim cases)
python main.py --eval

# Full end-to-end sync (FY 2027 + terminology + HCPCS + exports + health check)
python main.py --sync-all

# Run all unit & API tests
pytest -v
```

### CLI Flags

| Flag | Default | Description |
| --- | --- | --- |
| `--icd-terms` | `B20 Z20 Z21 E11 I10 J45` | ICD-10-CM search terms or code prefixes |
| `--hcpcs-terms` | `HIV insulin wheelchair oxygen injection` | HCPCS Level II search terms |
| `--term-queries` | `HIV AIDS diabetes hypertension asthma` | Medical terminology / condition queries |
| `--max-list` | `100` (ICD-10/HCPCS), `50` (Conditions) | Override `maxList` across all NLM endpoints |
| `--sync-fy2027` | `False` | Download/cache CDC FY 2027 ZIPs, parse rules & changes, rebuild FTS5, export CSVs |
| `--sync-terminology` | `False` | Harvest 100% of NLM Medical Terminology via pagination, backfill ICD-10 codes, export CSVs |
| `--sync-hcpcs` | `False` | Harvest full HCPCS Level II catalog (CMS ZIP primary, NLM A-V fallback), export `hcpcs_billing.csv` |
| `--health-check` | `False` | Run Data Health & Quality Gate, write `data/health_report.json`, print summary |
| `--scrub-csv` | `None` | Audit a batch claims CSV (`claim_id`, `icd10_codes`, optional `hcpcs_codes`) |
| `--scrub-out` | `<input>_scrubbed.csv` | Output path for the audited claims CSV produced by `--scrub-csv` |
| `--eval` | `False` | Run the Stage 5 quantitative benchmark (Baseline FTS5 vs. Hybrid RRF + 10 clinical claim rule cases) |
| `--eval-out` | `None` | Optional JSON output path for the `--eval` benchmark report |
| `--sync-all` | `False` | Run FY 2027 sync + full terminology + full HCPCS + CSV exports + Data Health Check |
| `--atomic-sync` | `False` | Build staging DB, enforce quality gate, atomically swap with `.bak` backup, export CSVs, and write `sync_metadata.json` |
| `--min-health-score` | `100.0` | Minimum health score (`0`–`100`) required for `--atomic-sync` to swap |
| `--max-row-drop-pct` | `5.0` | Maximum allowed percentage row drop vs. previous live DB before `--atomic-sync` aborts |
| `--rollback-db` | `False` | Atomically restore `<db_path>.bak` and refresh `health_report.json` & `sync_metadata.json` |
| `--force-download` | `False` | Re-download cached CDC FY 2027 and CMS HCPCS ZIP archives |
| `--build-index` | `False` | Rebuild SQLite B-tree and FTS5 indexes on the existing DB (offline) |
| `--specialty-prefix` | `None` | Optional ICD-10-CM prefixes to export `data/client_specialty_pitch.csv` |
| `--db-path` | `data/medical_coding.db` | Output SQLite database path |
| `--output-dir` | `data/` | Output directory for exported CSVs |

## 3-Signal Hybrid Clinical Search Engine (`scraper/hybrid_search.py`)

Implements sub-20 ms p95 hybrid retrieval across `98,403` FY 2027 ICD-10-CM codes using pure Python 3.11 stdlib + SQLite (zero new third-party dependencies, strictly read-only `mode=ro`):

1. **Signal 1 — Lexical FTS5 BM25 (`fts5_bm25`)**: Prefix-expanded SQLite FTS5 BM25 search plus B-tree indexed dotless code lookup (`M67A02`, `QA00101`).
2. **Signal 2 — Clinical Terminology & Lay-Symptom Bridge (`terminology_bridge`)**: Bridges patient/lay symptoms (`"high blood sugar"` → `"type 2 diabetes mellitus"`, `"heel pain"` → `"plantar fasciitis"`, `"heart attack"` → `"acute myocardial infarction"`, `"uti"` → `"urinary tract infection"`, etc.) and maps `medical_terminology` crosswalk hits directly to active `icd10_fy2027_rules` (expanding non-billable category codes like `E11` to top billable children when `billable_only=True`).
3. **Signal 3 — Character-Trigram Typo Recovery (`trigram_typo_recovery`)**: Lazy-cached (keyed by DB path + mtime, zero disk writes) inverted character-trigram index + bounded Damerau-Levenshtein edit distance recovering clinical typos (`"diabetis"`, `"fasciits"`, `"hipertension"`, `"pnumonia"`, `"astma"`).
4. **Reciprocal Rank Fusion (RRF)**: Fuses all 3 signals via `score = sum(weight_s / (60 + rank_s))` with a billable tie-breaker when `billable_only=False`.

### Quantitative Benchmark (`python main.py --eval` on Live 98,403-Code DB)

| Split | Engine | Queries | Recall@5 | MRR@10 | nDCG@10 | p50 (ms) | p95 (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `exact_clinical` | Baseline FTS5 | 7 | `1.0000` | `0.8929` | `0.8880` | `0.564` | `4.449` |
| `exact_clinical` | **Hybrid RRF** | 7 | **`1.0000`** | **`1.0000`** | **`0.9740`** | `2.009` | `7.356` |
| `lay_symptom` | Baseline FTS5 | 10 | `0.3000` | `0.3000` | `0.1860` | `0.245` | `9.013` |
| `lay_symptom` | **Hybrid RRF** | 10 | **`1.0000`** | **`1.0000`** | **`0.9791`** | `2.946` | `8.141` |
| `typo_recovery` | Baseline FTS5 | 7 | `0.0000` | `0.0000` | `0.0000` | `0.073` | `0.082` |
| `typo_recovery` | **Hybrid RRF** | 7 | **`1.0000`** | **`1.0000`** | **`0.9158`** | `3.111` | `3.919` |
| `fy2027_new` | Baseline FTS5 | 6 | `1.0000` | `1.0000` | `1.0000` | `0.302` | `0.550` |
| `fy2027_new` | **Hybrid RRF** | 6 | **`1.0000`** | **`1.0000`** | **`1.0000`** | `1.914` | `2.207` |
| **OVERALL** | Baseline FTS5 | 30 | `0.5333` | `0.5083` | `0.4692` | `0.248` | `5.743` |
| **OVERALL** | **Hybrid RRF** | 30 | **`1.0000` (`+0.4667`)** | **`1.0000` (`+0.4917`)** | **`0.9673` (`+0.4981`)** | **`2.651`** | **`7.582`** |

- **Clinical Rules Engine v2 Claim Suite**: **`10 / 10` (`100.0%` rule detection accuracy)** across `Excludes1`, `Excludes2`, `Code First` (violation + valid ordered pair), `Use Additional Code`, `Deleted FY 2027` (`M72.2` → `M67.A09`, `M67.A01`, `M67.A02`), `Non-Billable Header`, `Duplicate Code`, and clean `PASS` claims.

## Clinical Rules Engine v2 & Replacement Resolver (`scraper/scrubber.py` & `scraper/replacements.py`)

Audits single claims (`scrub_claim`) or batch CSVs (`scrub_csv_rows` / `--scrub-csv`) against `icd10_fy2027_rules`, `icd10_fy2027_changes`, and `hcpcs_billing`:

- Normalizes dotted and dotless ICD-10-CM codes (`Z206` → `Z20.6`) and uppercase HCPCS codes.
- Parses parenthesized clinical rule tokens (`parse_rule_code_patterns`) including single codes `(B20)`, wildcards `(E10.-)` / `(A04.7-)`, and alphanumeric ranges `(C00-C96)` / `(O00-O9A)` across `excludes1`, `excludes2`, `code_first`, and `use_additional_code` while ignoring plain-text abbreviations `(HIV)`, `(NOS)`, `(NEC)`.
- Evaluates payer-grade rule categories:
  - `UNKNOWN_CODE` (`ERROR`) — code missing from active FY 2027 rules or HCPCS billing.
  - `DELETED_FY2027` (`ERROR`) — code marked `DELETED` in `icd10_fy2027_changes` (e.g., `M72.2`), enriched with deterministic `suggested_replacements` (`M67.A09`, `M67.A01`, `M67.A02`) scored via clinical stem normalization, `ADDED` status, shared-chapter affinity, prefix proximity, and FTS5 retrieval.
  - `NON_BILLABLE_HEADER` (`ERROR`) — category/header with `is_billable=0` (e.g., `Z20`).
  - `EXCLUDES1_CONFLICT` (`ERROR`) — mutually exclusive ICD-10-CM code pairs on the same claim (`["B20", "Z21"]`).
  - `CODE_FIRST_VIOLATION` (`ERROR`) — manifestation/secondary diagnosis placed at primary index `0` or missing a required underlying etiology code sequenced earlier on the claim (emits `CODE_FIRST_NOTE` `INFO` for prose-only `code_first` notes without false-positive errors).
  - `USE_ADDITIONAL_CODE_MISSING` (`WARNING`) — active code recommends an additional code (e.g., CKD stage `N18.1-N18.6` for `E11.22`) absent from the claim.
  - `EXCLUDES2_NOTE` (`INFO`) — distinct conditions (`["J02.0", "J31.2"]`) billable together only when both are documented.
  - `DUPLICATE_CODE` (`WARNING`) — duplicate normalized ICD-10-CM or HCPCS code on the same claim.
- **Deterministic Denial Risk Scoring**: Returns `warning_count`, `info_count`, `denial_risk_score` (`0`–`100`), and `denial_risk_level` (`LOW`: 0–19, `MEDIUM`: 20–49, `HIGH`: 50–79, `CRITICAL`: 80–100).

## Sample Datasets (`samples/`)

Small, Git-tracked CSV artifacts ready for GitHub reviewers and quick demos:

- [`samples/sample_fy2027_changes_top25.csv`](samples/sample_fy2027_changes_top25.csv) — First 25 rows of FY 2027 ICD-10-CM changes.
- [`samples/sample_claims_input.csv`](samples/sample_claims_input.csv) — 5 demo claims covering `B20`+`Z21` `Excludes1` conflict, `Z20` non-billable header, `M72.2` deleted FY 2027 code, valid `M67.A02`+`K0001`, and modern CDC `QA0.0101`+`U07.1`+`G0432`.
- [`samples/sample_claims_scrubbed.csv`](samples/sample_claims_scrubbed.csv) — Audited output generated by `--scrub-csv`.

## Interactive Web UI & FastAPI Service

Start locally (uses `MEDCODE_DB_PATH`, defaulting to `data/medical_coding.db`):

```powershell
uvicorn api.app:app --reload --port 8000
```

- **Interactive Web Dashboard**: `http://127.0.0.1:8000/` (self-contained HTML/CSS/JS, zero external CDN or build step) with 3 tabs:
  1. **Code Search** — live FTS5 search across 98k+ ICD-10-CM codes (with billable filter, `Excludes1`/`Excludes2` badges, and inspect dialog) plus HCPCS Level II catalog search.
  2. **Claim Scrubber** — paste ICD-10 + HCPCS codes, click **Scrub Claim** (or 1-click **Load Demo Claim (B20, Z21, Z20, M72.2, M67.A02)**), view PASS/FAIL banner, `Excludes1` conflict alerts, and per-code flags.
  3. **CSV Upload & Data Health** — upload a claims CSV to download the audited CSV (with inline preview), plus live health score & row counts.
- **OpenAPI Docs**: `http://127.0.0.1:8000/docs`

### Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Self-contained 3-tab Web UI dashboard |
| `GET` | `/health` | Service status, DB existence, and row counts per table |
| `GET` | `/metrics` | Prometheus scrape endpoint (request, scrubber, FTS5, row count & health gauges) |
| `GET` | `/v1/health/quality` | Live automated Data Health & Quality Gate JSON report (`100.00/100`) |
| `GET` | `/v1/icd10/{code}` | Single-code validation (dotted or dotless, e.g. `Z20.6` or `Z206`), FY 2027 rules, and change status (`404` if unknown) |
| `POST` | `/v1/icd10/validate-batch` | Validate up to 500 ICD-10-CM codes in one query with non-billable header warnings |
| `GET` | `/v1/icd10/search?q=...&billable_only=false&limit=20` | Exact FTS5 full-text search across 98,403 FY 2027 records (includes `excludes1`/`excludes2`) |
| `GET` | `/v1/icd10/hybrid-search?q=...&billable_only=false&limit=10` | 3-Signal Hybrid Clinical Search (RRF) with lay-symptom expansion, trigram typo recovery & `match_reasons` |
| `GET` | `/v1/hcpcs/search?q=...&limit=20` | Search all 8,769 HCPCS Level II billing codes by code or keyword |
| `GET` | `/v1/hcpcs/{code}` | Single HCPCS Level II code lookup (`404` if unknown) |
| `POST` | `/v1/claims/scrub` | Audit a single claim (`{"icd10_codes": [...], "hcpcs_codes": [...]}`) with pairwise `Excludes1` conflict detection |
| `POST` | `/v1/claims/scrub-csv` | Upload a claims CSV (`file`) and download the audited CSV attachment |
| `GET` | `/v1/fy2027/changes?change_type=ADDED&prefix=M67` | Filter official FY 2027 `ADDED` / `DELETED` / `REVISED` codes |
| `GET` | `/v1/terminology/search?q=HIV` | Search `medical_terminology` with mapped ICD-10 codes & billable flags |

### Quick Examples (PowerShell)

```powershell
# Single dotless code lookup
Invoke-RestMethod http://127.0.0.1:8000/v1/icd10/Z206

# HCPCS catalog search
Invoke-RestMethod "http://127.0.0.1:8000/v1/hcpcs/search?q=wheelchair"

# Claim scrubber (catches B20+Z21 Excludes1 conflict, Z20 header, M72.2 deleted FY2027)
$claim = @{ icd10_codes = @("B20", "Z21", "Z20", "M72.2", "M67.A02"); hcpcs_codes = @("G0432") } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/claims/scrub -ContentType "application/json" -Body $claim

# FTS5 billable search
Invoke-RestMethod "http://127.0.0.1:8000/v1/icd10/search?q=plantar+fasciitis&billable_only=true"
```

## MCP Server (AI Agent Guardrails)

`api/mcp_server.py` exposes `medcode-pipeline` as a deterministic **Model Context Protocol (MCP)** server built on the official MCP Python SDK v2 (`mcp.server.MCPServer`). It gives LLMs and agent workflows grounded, zero-hallucination clinical code lookups, FY 2027 change tracking, pairwise `Excludes1` conflict detection, and dataset health checks—all backed by strictly read-only SQLite access (`mode=ro`) with zero writes to `stdout` under `stdio` transport.

### Exposed Tools (8)

| Tool | Description |
| --- | --- |
| `lookup_icd10(code)` | Normalizes dotted/dotless codes (e.g., `Z206` → `Z20.6`) and returns full FY 2027 rules (`billable`, `short_desc`, `long_desc`, `excludes1`, `excludes2`, `includes`, `code_first`, `use_additional_code`) |
| `search_icd10(query, billable_only=False, limit=10)` | Fast SQLite FTS5 BM25 search across 98k+ FY 2027 ICD-10-CM rules (`limit` clamped to `1..50`) |
| `hybrid_search_icd10(query, billable_only=False, limit=10)` | 3-Signal Hybrid Clinical Search (FTS5 BM25 + Terminology Bridge + Trigram Typo RRF; `limit` clamped to `1..50`) |
| `scrub_claim(icd10_codes, hcpcs_codes=None)` | Runs Clinical Rules Engine v2 returning `claim_status`, `denial_risk_score`, `denial_risk_level`, `suggested_replacements`, `CODE_FIRST_VIOLATION`, `EXCLUDES2_NOTE`, `conflicts`, and per-code results |
| `lookup_hcpcs(code)` | Exact lookup against all 8,769 HCPCS Level II billing codes |
| `search_hcpcs(query, limit=10)` | Keyword/code-prefix search across HCPCS Level II billing codes (`limit` clamped to `1..50`) |
| `search_fy2027_changes(change_type=None, query=None, limit=20)` | Filters the 293 official CDC FY 2027 `ADDED`/`DELETED`/`REVISED` code changes |
| `get_dataset_health()` | Returns live table counts, `health_report.json` score/status, and `sync_metadata.json` freshness/status (missing-file safe) |

### Exposed Resources (2)

| URI | MIME Type | Description |
| --- | --- | --- |
| `medcode://health` | `application/json` | JSON summary of dataset row counts, health score, and latest sync status |
| `medcode://icd10/{code}` | `application/json` | JSON representation of the FY 2027 ICD-10-CM rule for `{code}` |

### Running the MCP Server

```powershell
# Default stdio transport (for local MCP hosts — Claude Desktop, VS Code, Cursor, Vega-IDE)
python -m api.mcp_server

# Streamable HTTP transport (for remote or shared agent hosts)
python -m api.mcp_server --transport streamable-http --host 127.0.0.1 --port 8001

# Optional SQLite database path override
python -m api.mcp_server --db-path C:\path\to\medical_coding.db
```

Copy [`mcp_config.example.json`](mcp_config.example.json) into your MCP client configuration (compatible with Claude Desktop, VS Code, Cursor, and Vega-IDE) to register `medcode-pipeline` over `stdio` with `MEDCODE_DB_PATH` configured.

## Docker

Run the containerized API mounting your locally synced `./data` directory read-only (keeps the 100+ MB SQLite DB out of the image):

```powershell
docker compose up --build
```

Or directly with Docker:

```powershell
docker build -t medcode-pipeline-api .
docker run -p 8000:8000 -v "${PWD}\data:/app/data:ro" medcode-pipeline-api
```

## Observability & SLOs

`api/observability.py` instruments the API with OpenTelemetry tracing, structured single-line JSON logs with `trace_id`/`span_id` correlation, and a Prometheus `/metrics` endpoint backed by a dedicated `CollectorRegistry`:

- **Prometheus metrics (`GET /metrics`)**:
  - `medcode_http_requests_total` (`method`, `route`, `status_code` — normalized route templates such as `/v1/icd10/{code}`)
  - `medcode_http_request_duration_seconds` (histogram from 1 ms to 2 s)
  - `medcode_claims_scrubbed_total` (`claim_status="PASS"|"FAIL"`)
  - `medcode_excludes1_conflicts_total` (total pairwise `Excludes1` conflicts caught)
  - `medcode_code_first_violations_total` (total `Code First` sequencing violations caught)
  - `medcode_fts_search_duration_seconds` (SQLite FTS5 search latency histogram)
  - `medcode_hybrid_search_duration_seconds` (3-signal Hybrid RRF search latency histogram)
  - `medcode_dataset_rows` (`table`), `medcode_data_health_score`, `medcode_dataset_freshness_timestamp_seconds` (refreshed read-only on scrape)
  - `medcode_etl_last_sync_timestamp_seconds`, `medcode_etl_last_sync_duration_seconds`, `medcode_etl_last_sync_success`, `medcode_etl_last_sync_row_delta` (`table`) (read-only from `sync_metadata.json`, safe when absent)
- **OpenTelemetry tracing**:
  - Returns an `X-Trace-Id` response header on every API request and creates custom spans `sqlite.fts5_search`, `search.hybrid_rrf`, and `scrubber.scrub_claim`.
  - Safe offline/CI defaults (no external OTLP collector required); set `OTEL_CONSOLE_EXPORT=true` to print spans to stdout.
- **Structured JSON log example**:

```json
{"timestamp": "2026-12-26T19:00:00.123456Z", "level": "INFO", "logger": "medcode.api", "message": "http_request", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736", "span_id": "00f067aa0ba902b7", "method": "POST", "route": "/v1/claims/scrub", "status_code": 200, "duration_ms": 2.418}
```

### Bundled Prometheus & Grafana Stack

Launch the API alone with `docker compose up`, or launch the full observability stack with the `observability` profile:

```powershell
docker compose --profile observability up --build
```

- **FastAPI + Web UI**: `http://localhost:8000`
- **Prometheus**: `http://localhost:9090` (scrapes `medcode-api:8000/metrics` every `15s`)
- **Grafana**: `http://localhost:3000` (auto-provisioned `medcode-prometheus` datasource and `medcode-pipeline Overview` dashboard with anonymous Viewer access)

## Safe Scheduled ETL & Atomic DB Swap

`scraper/atomic_sync.py` protects the serving SQLite database (`data/medical_coding.db`) from partial writes, upstream API outages, or low-quality releases using a **build → validate → swap → rollback** workflow:

```powershell
# Safe atomic ETL sync with quality gate (100.0 score, max 5% row drop)
python main.py --atomic-sync

# Custom thresholds or forced archive re-download
python main.py --atomic-sync --min-health-score 99.0 --max-row-drop-pct 5.0 --force-download

# Instant atomic rollback to previous <db_path>.bak snapshot
python main.py --rollback-db
```

### Quality Gate & Atomicity Guarantees
- **Same-filesystem staging**: builds `<db_path>.staging` and `health_report.json.staging` alongside the live database so `os.replace()` is atomic.
- **WAL-safe finalization**: checkpoints WAL (`PRAGMA wal_checkpoint(TRUNCATE)` if active), switches back to `DELETE` journal mode, and closes the connection before swapping so zero `-wal`/`-shm` sidecars linger.
- **Automated Quality Gate**: aborts cleanly (exit code `1`) if `health_score < --min-health-score` or if any non-empty baseline table drops by more than `--max-row-drop-pct` percent. On abort, staging artifacts are deleted, the live DB and `health_report.json` stay untouched, and `data/sync_metadata.json` records `status: "aborted"` with the failure reason.
- **Atomic backup & swap**: on pass, copies the previous live DB atomically to `<db_path>.bak`, swaps staging DB and health report into place, re-exports client CSVs from the new live DB, and writes `data/sync_metadata.json` (`status: "success"`, `duration_seconds`, `row_deltas`, `backup_path`, `rollback_available: true`).
- **Safe rollback**: `--rollback-db` verifies `<db_path>.bak` via `PRAGMA quick_check`, atomically copies it back into place (preserving `.bak`), refreshes `health_report.json`, and updates `sync_metadata.json` with `status: "rolled_back"` and `rolled_back: true`.

### Scheduled GitHub Actions Workflow
[`.github/workflows/scheduled-etl.yml`](.github/workflows/scheduled-etl.yml) runs separately from `ci.yml` PR checks:
- **Triggers**: weekly schedule (`cron: '0 6 * * 1'`, Mondays 06:00 UTC) and manual `workflow_dispatch` (with optional `force_download` boolean input).
- **Least-privilege permissions**: `contents: read`.
- **Audit artifacts**: runs `python main.py --atomic-sync --db-path /tmp/scheduled_medcode/medical_coding.db --output-dir /tmp/scheduled_medcode` and uploads `health_report.json` and `sync_metadata.json` (`if: always()`).

## DevSecOps CI/CD & GHCR Publishing

GitHub Actions workflow [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs a 3-stage DevSecOps pipeline on pushes to `main` / `v*` tags and pull requests to `main` with least-privilege permissions (`contents: read` at the workflow level):
1. **`lint-and-test`** — sets up Python 3.11, installs `requirements-dev.txt`, and runs `ruff check .`, `ruff format --check .`, and `pytest -v`.
2. **`security-and-docker`** — runs Trivy filesystem scanning (`HIGH,CRITICAL`, `ignore-unfixed: true`), builds the hardened multi-stage image with GHA caching, runs Trivy container image scanning, and executes a read-only smoke test (`--read-only --tmpfs /tmp` with `/app/data:ro`) verifying `GET /health`, `GET /`, and `EXCLUDES1_CONFLICT` detection on `POST /v1/claims/scrub`.
3. **`publish-ghcr`** — on pushes to `main` or `v*` tags, logs in to `ghcr.io`, publishes the image with OCI labels, provenance (`mode=max`), and build-time SBOM, then generates and uploads `medcode-pipeline-sbom.spdx.json` via `anchore/sbom-action`.

Weekly dependency updates for `pip`, `docker`, and `github-actions` are configured in [`.github/dependabot.yml`](.github/dependabot.yml).

To pull the prebuilt production container image:

```powershell
docker pull ghcr.io/hemanth-vegi/medcode-pipeline:latest
```

## Data Sources & Key Quirks

- **CDC Modern Alphanumeric Categories (`QA0`/`QA1`)**: Official CDC FY 2026/2027 Chapter 17 genetic neurodevelopmental and hereditary cancer disorder codes use `QA0`/`QA1` (2nd character `A`), alongside `U07`/`U09`. `scraper/quality.py` validates against `^(?:[A-Z][0-9][0-9A-Z]|QA[0-9])(?:\.[0-9A-Z]{1,4})?$`, scoring **100.00/100** with `0` invalid codes.
- **NIH/NLM HCPCS (`/hcpcs/v3/search`)**: Seed queries use `sf=code,short_desc,long_desc` with `df=code,display` (because `sf=code,display` returns `0` rows on the live endpoint). Bulk fallback (`scraper/hcpcs_bulk.py`) partitions `sf=code` across prefixes `A`–`V` using `count=500` and `offset` to stay below NLM's HTTP 400 cap at `offset >= 7500`.
- **CMS HCPCS Quarterly Update**: Primary discovery fetches HTML from `https://www.cms.gov/medicare/coding-billing/healthcare-common-procedure-system/quarterly-update` using `Accept: text/html,*/*` and parses the newest `Alpha-Numeric HCPCS` `.zip` link with BeautifulSoup; when CMS blocks automated requests (e.g., HTTP `403`), the harvester automatically falls back to NLM pagination.
- **NIH/NLM Conditions (`/conditions/v3/search`)**: Uses `ef=icd10cm_codes,synonyms` alongside `df=primary_name,consumer_name,icd10cm_codes,synonyms` for reliable list parsing. Full harvest paginates `terms=""` with `count=500` and `offset` (falling back to `a`–`z` if empty terms returns 0 rows), strips trailing `?` characters from ICD-10 codes, deduplicates by `primary_name`, and batch-upserts once per page.
- **CDC FY 2027 Archives (`https://ftp.cdc.gov/pub/health_statistics/nchs/publications/ICD10CM/2027/`)**:
  - `icd10cm-code-descriptions-2027.zip`: parsed via `*order*2027*.txt` and `*order*addenda*2027*.txt`.
  - `icd10cm-table-and-index-2027.zip`: parsed via `*tabular*2027*.xml` (`icd10cm-tabular_-2027.xml`).
  - `icd10cm-addenda-2027.zip`: cached and inspected (PDF addenda only; plain-text changes come from `*order*addenda*2027*.txt`).
  - Binary downloads use `Accept: */*` (CDC FTP returns HTTP `406` for `Accept: application/json`).
