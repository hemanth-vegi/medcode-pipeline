"""Configuration constants for the NIH/NLM Clinical Tables harvester."""

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
RAW_FY2027_DIR = DATA_DIR / "raw" / "fy2027"
RAW_HCPCS_DIR = DATA_DIR / "raw" / "hcpcs"
DEFAULT_DB_PATH = DATA_DIR / "medical_coding.db"
HEALTH_REPORT_PATH = DATA_DIR / "health_report.json"
SYNC_METADATA_PATH = DATA_DIR / "sync_metadata.json"

CDC_FY2027_BASE_URL = "https://ftp.cdc.gov/pub/health_statistics/nchs/publications/ICD10CM/2027/"
CDC_FY2027_ARCHIVES = {
    "descriptions": "icd10cm-code-descriptions-2027.zip",
    "tabular": "icd10cm-table-and-index-2027.zip",
    "addenda": "icd10cm-addenda-2027.zip",
}
CDC_DOWNLOAD_TIMEOUT_SECONDS = 120

CMS_HCPCS_QUARTERLY_URL = (
    "https://www.cms.gov/medicare/coding-billing/"
    "healthcare-common-procedure-system/quarterly-update"
)
CMS_DOWNLOAD_TIMEOUT_SECONDS = 120

NLM_API_BASE = "https://clinicaltables.nlm.nih.gov/api"
ICD10_ENDPOINT = f"{NLM_API_BASE}/icd10cm/v3/search"
HCPCS_ENDPOINT = f"{NLM_API_BASE}/hcpcs/v3/search"
CONDITIONS_ENDPOINT = f"{NLM_API_BASE}/conditions/v3/search"

# ICD-10-CM search and display field configuration.
ICD10_SEARCH_FIELDS = "code,name"
ICD10_DISPLAY_FIELDS = "code,name"

# HCPCS Level II quirk: the live NLM /hcpcs/v3/search endpoint returns 0 rows
# when sf=code,display is passed because `display` is a display-only alias.
# Search across code,short_desc,long_desc and display code,display instead.
HCPCS_SEARCH_FIELDS = "code,short_desc,long_desc"
HCPCS_BULK_SEARCH_FIELDS = "code"
HCPCS_DISPLAY_FIELDS = "code,display"
HCPCS_LETTER_PREFIXES = "ABCDEFGHIJKLMNOPQRSTUV"

# NLM Clinical Tables pagination limits (count/offset capped below 7500).
NLM_PAGE_SIZE = 500
NLM_MAX_OFFSET = 7500

# Conditions API returns structured synonym lists in `ef=synonyms` while keeping
# display rows aligned in `data[3]`.
CONDITIONS_DISPLAY_FIELDS = "primary_name,consumer_name,icd10cm_codes,synonyms"
CONDITIONS_EXTRA_FIELDS = "icd10cm_codes,synonyms"

# Polite scraping and retry defaults.
DEFAULT_HEADERS = {
    "User-Agent": (
        "medcode-pipeline/1.0 (+https://clinicaltables.nlm.nih.gov; polite-research-harvester)"
    ),
    "Accept": "application/json",
}
REQUEST_DELAY_SECONDS = 0.3
REQUEST_TIMEOUT_SECONDS = 15
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 1.0
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# Default API result limits.
DEFAULT_MAX_LIST = 100
DEFAULT_CONDITIONS_MAX_LIST = 50

# Starter seed lists covering high-volume specialties.
DEFAULT_ICD10_SEEDS = ["B20", "Z20", "Z21", "E11", "I10", "J45"]
DEFAULT_HCPCS_SEEDS = ["HIV", "insulin", "wheelchair", "oxygen", "injection"]
DEFAULT_TERMINOLOGY_SEEDS = ["HIV", "AIDS", "diabetes", "hypertension", "asthma"]

# Export filenames.
ICD10_CSV_NAME = "icd10_diagnosis.csv"
HCPCS_CSV_NAME = "hcpcs_billing.csv"
TERMINOLOGY_CSV_NAME = "medical_terminology.csv"
CROSSWALK_CSV_NAME = "client_sample_crosswalk.csv"
FY2027_RULES_CSV_NAME = "fy2027_icd10_full_rules.csv"
FY2027_CHANGES_CSV_NAME = "fy2027_changes_summary.csv"
SPECIALTY_PITCH_CSV_NAME = "client_specialty_pitch.csv"
