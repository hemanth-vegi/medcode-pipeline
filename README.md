# medcode-pipeline

A production-ready Python data harvesting and API serving pipeline that collects public medical coding (`ICD-10-CM`), medical billing (`HCPCS Level II`), and medical terminology/crosswalk data from the **NIH/NLM Clinical Tables v3 APIs** and official **CDC FY 2027 ICD-10-CM release archives**, indexes everything in SQLite (including FTS5 full-text search), exports client-ready UTF-8 CSVs, and serves low-latency validation endpoints via **FastAPI** and **Docker**.

## Architecture

```text
NIH/NLM Clinical Tables v3 API ──┐
                                 ├─► scraper/ ──► data/medical_coding.db (B-tree + FTS5)
CDC FY 2027 Official Releases ───┘       │                     │
                                         ▼                     ▼
                                  Client CSV Exports    FastAPI Service (api/app.py)
                                   (data/*.csv)          (Docker / Uvicorn :8000)
```

## Project Layout

```text
medcode-pipeline/
├── api/
│   ├── __init__.py
│   └── app.py           # FastAPI validation, FTS5 search, FY 2027 & terminology API
├── scraper/
│   ├── __init__.py
│   ├── config.py        # API URLs, CDC/CMS URLs, headers, rate limits, seeds
│   ├── db.py            # SQLite schema, indexes, FTS5, upserts, backfill, exports
│   ├── harvester.py     # Rate-limited NLM HTTP client + full terminology harvester + backfill
│   ├── hcpcs_bulk.py    # Full HCPCS Level II bulk harvester (CMS ZIP + NLM A-V fallback)
│   ├── quality.py       # Automated Data Health & Quality Gate (health_report.json)
│   └── cdc_fy2027.py    # Official CDC FY 2027 downloader, order/XML/addenda parser
├── tests/
│   ├── test_harvester.py
│   ├── test_hcpcs_bulk.py
│   ├── test_quality.py
│   ├── test_cdc_fy2027.py
│   └── test_api.py
├── .github/workflows/
│   └── ci.yml           # GitHub Actions CI running pytest -v
├── data/
│   ├── .gitkeep         # Generated medical_coding.db, CSV exports, and health_report.json (gitignored)
│   └── raw/             # Cached CDC FY 2027 and CMS HCPCS ZIPs (gitignored)
├── Dockerfile           # Multi-stage python:3.11-slim non-root container
├── .dockerignore
├── docker-compose.yml   # Mounts ./data:/app/data:ro
├── main.py              # CLI entry point
├── pytest.ini           # Enables bare `pytest -v` in PowerShell and CI
├── requirements.txt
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

# Force re-download of cached ZIPs and export focused specialty pitch CSV
python main.py --sync-fy2027 --force-download --specialty-prefix B20 Z20 M67

# Phase 2C: Rebuild SQLite B-tree + FTS5 indexes without network calls
python main.py --build-index

# Sprint 1: Full NLM Medical Terminology (~2,400+ conditions) + backfill
python main.py --sync-terminology

# Sprint 1: Full HCPCS Level II catalog (~8,700+ codes; CMS ZIP primary, NLM A-V fallback)
python main.py --sync-hcpcs

# Sprint 1: Automated Data Health & Quality Gate (writes data/health_report.json)
python main.py --health-check

# Full end-to-end Sprint 1 sync (FY 2027 + terminology + HCPCS + exports + health check)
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
| `--sync-all` | `False` | Run FY 2027 sync + full terminology + full HCPCS + CSV exports + Data Health Check |
| `--force-download` | `False` | Re-download cached CDC FY 2027 and CMS HCPCS ZIP archives |
| `--build-index` | `False` | Rebuild SQLite B-tree and FTS5 indexes on the existing DB (offline) |
| `--specialty-prefix` | `None` | Optional ICD-10-CM prefixes to export `data/client_specialty_pitch.csv` |
| `--db-path` | `data/medical_coding.db` | Output SQLite database path |
| `--output-dir` | `data/` | Output directory for exported CSVs |

## FastAPI Service

Start locally (uses `MEDCODE_DB_PATH`, defaulting to `data/medical_coding.db`):

```powershell
uvicorn api.app:app --reload --port 8000
```

Interactive OpenAPI docs: `http://127.0.0.1:8000/docs`

### Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Service status, DB existence, and row counts per table |
| `GET` | `/v1/health/quality` | Live automated Data Health & Quality Gate JSON report (read-only) |
| `GET` | `/v1/icd10/{code}` | Single-code validation (dotted or dotless, e.g. `Z20.6` or `Z206`), FY 2027 rules, and change status (`404` if unknown) |
| `POST` | `/v1/icd10/validate-batch` | Validate up to 500 codes in one query with non-billable header warnings |
| `GET` | `/v1/icd10/search?q=...&billable_only=false&limit=20` | FTS5 full-text search across 98,403 FY 2027 records |
| `GET` | `/v1/fy2027/changes?change_type=ADDED&prefix=M67` | Filter official FY 2027 `ADDED` / `DELETED` / `REVISED` codes |
| `GET` | `/v1/terminology/search?q=HIV` | Search `medical_terminology` with mapped ICD-10 codes & billable flags |

### Quick Examples (PowerShell)

```powershell
# Single dotless code lookup
Invoke-RestMethod http://127.0.0.1:8000/v1/icd10/Z206

# Batch validation
$body = @{ codes = @("B20", "Z20", "Z20.6", "M67.A02", "INVALID") } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/icd10/validate-batch -ContentType "application/json" -Body $body

# FTS5 billable search
Invoke-RestMethod "http://127.0.0.1:8000/v1/icd10/search?q=plantar+fasciitis&billable_only=true"
```

## Docker

Run the containerized API mounting your locally synced `./data` directory read-only (keeps the 100 MB SQLite DB out of the image):

```powershell
docker compose up --build
```

Or directly with Docker:

```powershell
docker build -t medcode-pipeline-api .
docker run -p 8000:8000 -v "${PWD}\data:/app/data:ro" medcode-pipeline-api
```

## CI

GitHub Actions workflow [`.github/workflows/ci.yml`](.github/workflows/ci.yml) installs `requirements.txt` and runs `pytest -v` on Python 3.11 for every push and pull request.

## Data Sources & Key Quirks

- **NIH/NLM HCPCS (`/hcpcs/v3/search`)**: Seed queries use `sf=code,short_desc,long_desc` with `df=code,display` (because `sf=code,display` returns `0` rows on the live endpoint). Bulk fallback (`scraper/hcpcs_bulk.py`) partitions `sf=code` across prefixes `A`–`V` using `count=500` and `offset` to stay below NLM's HTTP 400 cap at `offset >= 7500`.
- **CMS HCPCS Quarterly Update**: Primary discovery fetches HTML from `https://www.cms.gov/medicare/coding-billing/healthcare-common-procedure-system/quarterly-update` using `Accept: text/html,*/*` and parses the newest `Alpha-Numeric HCPCS` `.zip` link with BeautifulSoup; when CMS blocks automated requests (e.g., HTTP `403`), the harvester automatically falls back to NLM pagination.
- **NIH/NLM Conditions (`/conditions/v3/search`)**: Uses `ef=icd10cm_codes,synonyms` alongside `df=primary_name,consumer_name,icd10cm_codes,synonyms` for reliable list parsing. Full harvest paginates `terms=""` with `count=500` and `offset` (falling back to `a`–`z` if empty terms returns 0 rows), strips trailing `?` characters from ICD-10 codes, deduplicates by `primary_name`, and batch-upserts once per page.
- **CDC FY 2027 Archives (`https://ftp.cdc.gov/pub/health_statistics/nchs/publications/ICD10CM/2027/`)**:
  - `icd10cm-code-descriptions-2027.zip`: parsed via `*order*2027*.txt` and `*order*addenda*2027*.txt`.
  - `icd10cm-table-and-index-2027.zip`: parsed via `*tabular*2027*.xml` (`icd10cm-tabular_-2027.xml`).
  - `icd10cm-addenda-2027.zip`: cached and inspected (PDF addenda only; plain-text changes come from `*order*addenda*2027*.txt`).
  - Binary downloads use `Accept: */*` (CDC FTP returns HTTP `406` for `Accept: application/json`).
