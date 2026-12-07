"""Central configuration for the Census Comparison pipeline.
Dedicated unique module name to avoid any namespace collision with parent config packages or GPU server extractors.
"""
from pathlib import Path
import os
import re
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = BASE_DIR / "backend"
INPUT_DIR = BASE_DIR / "input"
OUTPUT_DIR = BASE_DIR / "output"
EXTRACTED_TEXT_DIR = BASE_DIR / "extracted_text"
EXTRACTED_TEXT_DIR.mkdir(parents=True, exist_ok=True)

# Load environment variables from .env immediately before any paths are discovered
try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass

def _discover(env_var: str, folder: Path, pattern: str) -> Path:
    """Env override first, else the first file in `folder` matching `pattern` (no hardcoded filenames)."""
    override = os.getenv(env_var)
    if override and Path(override).exists():
        return Path(override)
    found = sorted(p for p in folder.glob(pattern) if not p.name.startswith("~$"))
    return found[0] if found else folder / pattern


def _discover_all(env_var: str, folder: Path, pattern: str) -> list[Path]:
    """Env override first (comma/semicolon-separated paths or folder), else all files in `folder` matching `pattern`."""
    override = os.getenv(env_var)
    if override:
        paths = []
        for part in re.split(r"[,;]", override):
            part = part.strip()
            if not part:
                continue
            p = Path(part)
            if p.is_dir():
                paths.extend(sorted(f for f in p.glob(pattern) if not f.name.startswith("~$")))
            elif p.exists():
                paths.append(p)
        if paths:
            return paths
    found = sorted(p for p in folder.glob(pattern) if not p.name.startswith("~$"))
    # Order Master / Unified / Combined instruction first if present, then other instructions alphabetically
    return sorted(found, key=lambda p: (0 if any(k in p.name.lower() for k in ("master", "unified", "combined")) else 1, p.name.lower()))


# Carrier definitions
CARRIER_FLORIDA_BLUE = "Florida Blue"
CARRIER_CIGNA = "Cigna"

# Template Paths
RAPT_TEMPLATE_PATH = _discover("RAPT_TEMPLATE_PATH", BACKEND_DIR / "templates", "*RAPT*.xlsx")
MARSH_TEMPLATE_PATH = _discover("MARSH_TEMPLATE_PATH", BACKEND_DIR / "templates", "*Marsh*.xlsx")
SBU_TEMPLATE_PATH = _discover("SBU_TEMPLATE_PATH", BACKEND_DIR / "templates", "*SBU*.xlsx")

# Default template path for backwards compatibility
TEMPLATE_PATH = _discover("CENSUS_TEMPLATE_PATH", BACKEND_DIR / "templates", "*RAPT*.xlsx")

# Instructions Paths: dynamic discovery directly accessing backend/instructions/
INSTRUCTIONS_DIR = BACKEND_DIR / "instructions"

def get_instruction_paths() -> list[Path]:
    """Dynamically return all active instruction documents currently in backend/instructions/."""
    if not INSTRUCTIONS_DIR.exists():
        return []
    override = os.getenv("CENSUS_INSTRUCTIONS_PATHS") or os.getenv("CENSUS_INSTRUCTIONS_PATH")
    if override:
        paths = [Path(p.strip()) for p in re.split(r"[,;]", override) if Path(p.strip()).exists()]
        if paths:
            return paths
    ok = lambda p: (p.is_file() and p.suffix.lower() in (".txt", ".docx", ".md", ".pdf")
                    and not p.name.startswith("~$") and not p.name.startswith("."))
    files = [p for p in INSTRUCTIONS_DIR.iterdir() if ok(p)]
    if not files:
        # Section-wise layout: newest sub-folder with one file per section.
        dirs = [d for d in INSTRUCTIONS_DIR.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))
                and any(ok(p) for p in d.iterdir())]
        if dirs:
            newest = max(dirs, key=lambda d: d.stat().st_mtime)
            num = lambda p: int(m.group(1)) if (m := re.match(r"^\s*(\d{1,2})\s*[.)\-_]", p.name)) else 999
            return sorted((p for p in newest.iterdir() if ok(p)), key=lambda p: (num(p), p.name.lower()))
    files.sort(key=lambda p: (
        0 if any(k in p.name.lower() for k in ("dynamic", "master", "unified", "combined", "instruction")) else 1,
        p.name.lower()
    ))
    return files

def get_instruction_path() -> Path:
    """Return the primary active instruction document path dynamically."""
    paths = get_instruction_paths()
    return paths[0] if paths else (INSTRUCTIONS_DIR / "Dynamic_Unified_Medical_Submission_Agent_Instruction.txt")

def __getattr__(name: str) -> Any:
    if name == "INSTRUCTIONS_PATHS":
        return get_instruction_paths()
    if name == "INSTRUCTIONS_PATH":
        return get_instruction_path()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# ---- Template layout (RAPT Census Template) --------------------------------
RAPT_CENSUS_SHEET = "Census Sheet"
RAPT_SUMMARY_SHEET = "Summary Sheet"
RAPT_EXPECTED_SHEETS = (RAPT_CENSUS_SHEET, RAPT_SUMMARY_SHEET)

HEADER_ROW = 20
FIRST_DATA_ROW = 21
RAPT_INSTRUCTION_ROW = 93  # Template instruction row below Rows 21..92 (72 pre-built data rows)

# Columns A..Q (1..17) are the approved RAPT carrier census section.
TEMPLATE_COLS = {
    "data_row": 1, "first": 2, "last": 3, "gender": 4, "dob": 5, "zip": 6,
    "relationship": 7, "dep_of": 8, "coverage": 9, "cobra": 10,
    "plan": 11, "premium": 12, "email": 13,
    "smoker": 14, "height_ft": 15, "height_in": 16, "weight": 17,
}

# Prospect block: value goes in the top-left cell of the merged value range (resolved dynamically on write).
PROSPECT_CELLS = {
    "effective_date": "C2",
    "sic": "H2",
    "company": "C4",
    "address": "C6",
    "city_state_zip": "C8",
    "contact_name": "C10",
    "contact_title": "H10",
    "contact_phone": "C12",
    "contact_email": "G12",
    "referral": "C14",
    "sales_person": "H14",
    "cobra_eligible_yn": "F16",
    "cobra_eligible_count": "J16",
}

# Comparison section: pre-built in R20:Z20 (starts at Column R = 18).
COMPARISON_START_COL = 18
COMPARISON_HEADERS = [
    "Invoice Employee Name",   # R (18)
    "Match %",                 # S (19)
    "Invoice Tier",            # T (20)
    "Invoice Status",          # U (21)
    "Comparison Result",       # V (22)
    "Notes",                   # W (23)
    "Invoice Plan Name",       # X (24)
    "Invoice Premium",         # Y (25)
    "Renewal Premium",         # Z (26)
]
COMPARISON_WIDTHS = [24, 10, 14, 16, 24, 50, 30, 17, 17]

# ---- Marsh PEO Practice Layout ---------------------------------------------
MARSH_CENSUS_SHEET = "Group Info + Census"
MARSH_SUMMARY_SHEET = "Summary Sheet"
MARSH_EXPECTED_SHEETS = (MARSH_CENSUS_SHEET, MARSH_SUMMARY_SHEET)

MARSH_HEADER_ROW = 12
MARSH_HINT_ROW = 13
MARSH_FIRST_DATA_ROW = 14
MARSH_LAST_TEMPLATE_ROW = 491
MARSH_COMPARISON_START_COL = 11  # Col K
MARSH_COLS = {
    "row_no": 1, "first": 2, "last": 3, "gender": 4, "dob": 5, "zip": 6,
    "relationship": 7, "coverage": 8, "cobra": 9, "plan": 10,
}
MARSH_PROSPECT_CELLS = {
    "date_submitted": "B4",
    "effective_date": "E4",
    "sales_person": "H4",
    "company": "B5",
    "total_employees": "E5",
    "current_carrier": "H5",
    "address": "B6",
    "city_state_zip": "E6",
    "peo_name": "H6",
    "sic": "B7",
    "salesforce_id": "E7",
    "referral": "H7",
}
MARSH_COMPARISON_HEADERS = [
    "Invoice Employee Name",   # K (11)
    "Match %",                 # L (12)
    "Invoice Tier",            # M (13)
    "Invoice Status",          # N (14)
    "Comparison Result",       # O (15)
    "Notes",                   # P (16)
    "Invoice Plan Name",       # Q (17)
    "Invoice Premium",         # R (18)
    "Renewal Premium",         # S (19)
    "Census Monthly Premium",  # T (20)
    "Invoice Subscriber ID",   # U (21)
]
MARSH_COMPARISON_WIDTHS = [24, 12, 14, 18, 26, 50, 30, 17, 17, 24, 22]

# ---- SBU Census Template Layout --------------------------------------------
SBU_CENSUS_SHEET = "Census"
SBU_COMPANY_SHEET = "Company Info"
SBU_EXPECTED_SHEETS = (SBU_CENSUS_SHEET, SBU_COMPANY_SHEET)

SBU_HEADER_ROW = 3
SBU_HINT_ROW = 4
SBU_FIRST_DATA_ROW = 5
SBU_FREEZE_PANE = "A5"
SBU_COLS = {
    "first": 1, "last": 2, "type": 3, "dob": 4, "gender": 5, "zip": 6,
    "waived": 7, "tobacco": 8, "ssn": 9, "email": 10, "phone": 11,
    "hire_date": 12, "salary": 13,
}

# ---- Colours ---------------------------------------------------------------
GREEN_HEADER_FILL = "FF92D050"
RED = "FFFF0000"
ORANGE = "FFFF8C00"
GREEN = "FF00B050"
BLUE_HEADER = "FF537BB1"
SUMMARY_SECTION_FILL = "FF1F4E78"
SUMMARY_TABLE_TITLE_FILL = "FFD9E1F2"
SUMMARY_COL_HEADER_FILL = "FFF2F2F2"

# ---- Business rules --------------------------------------------------------
APPROVED_COVERAGE = ["EE", "ES", "EC", "FAM", "NE", "WP", "RC", "WO"]
ACTIVE_TIERS = ["EE", "ES", "EC", "FAM"]
MARSH_APPROVED_COVERAGE = ["EE", "ES", "EC", "EF", "WO", "WP", "RC", "NE"]
MARSH_ACTIVE_TIERS = ["EE", "ES", "EC", "EF"]
NON_ENROLLED = {"NE", "WO", "RC"}   # absent from invoice is expected, no notes
FUZZY_ACCEPT = 0.80                  # name similarity accepted as a match
FUZZY_WITH_DOB = 0.60                # lower bar when DOB also agrees


# ---- Dynamic Template Layout Introspection ---------------------------------
def _norm_hdr(text: Any) -> str:
    """Normalize a worksheet header cell's first line to lowercase alphanumeric tokens."""
    if text is None:
        return ""
    first_line = str(text).splitlines()[0].strip() if str(text).strip() else ""
    return re.sub(r"[^a-z0-9%]+", "", first_line.lower())


_COMP_HEADER_CANONICAL: dict[str, str] = {
    "invoiceemployeename": "inv_name",
    "match%": "match_pct",
    "match": "match_pct",
    "invoicetier": "inv_tier",
    "invoicestatus": "inv_status",
    "comparisonresult": "result",
    "notes": "notes",
    "invoiceplanname": "inv_plan",
    "invoiceplan": "inv_plan",
    "invoicepremium": "inv_premium",
    "renewalpremium": "renewal_premium",
    "censusmonthlypremium": "census_premium",
    "invoicesubscriberid": "sub_id",
}


def resolve_comparison_columns(
    ws: Any,
    header_row: int,
    expected_headers: list[str],
    default_start_col: int,
) -> dict[str, int]:
    """Dynamically map canonical comparison keys to live column indices from `ws` row `header_row`.

    Inspects the actual template header cells first so column placement is always driven by
    the live approved template rather than hardcoded offsets; falls back to `expected_headers`
    starting at `default_start_col` only for any header missing from a synthetic workbook.
    """
    col_map: dict[str, int] = {}
    max_scan = max(getattr(ws, "max_column", 0) or 0, default_start_col + len(expected_headers) + 2)
    for col in range(1, min(max_scan, 40) + 1):
        raw = ws.cell(header_row, col).value
        nk = _norm_hdr(raw)
        canon = _COMP_HEADER_CANONICAL.get(nk)
        if canon and canon not in col_map:
            col_map[canon] = col

    for idx, hdr_title in enumerate(expected_headers):
        canon = _COMP_HEADER_CANONICAL.get(_norm_hdr(hdr_title))
        if canon and canon not in col_map:
            col_map[canon] = default_start_col + idx
    return col_map


def detect_template_kind(wb: Any) -> str:
    """Dynamically identify template kind ('RAPT', 'MARSH', or 'SBU') from live workbook sheets."""
    names = list(getattr(wb, "sheetnames", []) or [])
    if MARSH_CENSUS_SHEET in names:
        return "MARSH"
    if SBU_CENSUS_SHEET in names and SBU_COMPANY_SHEET in names:
        return "SBU"
    if RAPT_CENSUS_SHEET in names:
        return "RAPT"
    # Fallback header scan on first sheet
    ws = wb[names[0]] if names else None
    if ws is not None:
        for r in range(1, min(ws.max_row + 1, 25)):
            joined = " ".join(str(ws.cell(r, c).value or "").lower() for c in range(1, min(ws.max_column + 1, 15)))
            if "biological sex" in joined and "waived" in joined:
                return "SBU"
            if "member type" in joined and "medical coverage" in joined:
                return "MARSH"
            if "dependent of employee row" in joined or "data row" in joined:
                return "RAPT"
    return "RAPT"


def resolve_template_layout(wb: Any, template_kind: str | None = None) -> dict[str, Any]:
    """Dynamically inspect a live openpyxl workbook and return its resolved sheet, row, and column schema."""
    kind = (template_kind or detect_template_kind(wb)).upper()
    names = list(wb.sheetnames)

    if kind == "MARSH":
        ws_name = MARSH_CENSUS_SHEET if MARSH_CENSUS_SHEET in names else names[0]
        ws = wb[ws_name]
        hdr_row = MARSH_HEADER_ROW
        for r in range(1, min(ws.max_row + 1, 25)):
            row_n = [_norm_hdr(ws.cell(r, c).value) for c in range(1, min(ws.max_column + 1, 15))]
            if "firstname" in row_n and "lastname" in row_n:
                hdr_row = r
                break
        hint_row = hdr_row + 1 if _norm_hdr(ws.cell(hdr_row + 1, 2).value) == "required" else None
        first_data_row = (hint_row + 1) if hint_row else (hdr_row + 1)
        census_cols = dict(MARSH_COLS)
        for c in range(1, min(ws.max_column + 1, 15)):
            hk = _norm_hdr(ws.cell(hdr_row, c).value)
            if hk in ("row#", "row", "rowno", "datarow"):
                census_cols["row_no"] = c
            elif "firstname" in hk:
                census_cols["first"] = c
            elif "lastname" in hk:
                census_cols["last"] = c
            elif "gender" in hk or "sex" in hk:
                census_cols["gender"] = c
            elif "birth" in hk or hk == "dob":
                census_cols["dob"] = c
            elif "zip" in hk:
                census_cols["zip"] = c
            elif "membertype" in hk or "relationship" in hk:
                census_cols["relationship"] = c
            elif "medicalcoverage" in hk or hk == "coverage":
                census_cols["coverage"] = c
            elif "cobra" in hk:
                census_cols["cobra"] = c
            elif "medicalplan" in hk or "planname" in hk:
                if "invoice" not in hk:
                    census_cols["plan"] = c
        comp_cols = resolve_comparison_columns(ws, hdr_row, MARSH_COMPARISON_HEADERS, MARSH_COMPARISON_START_COL)
        comp_start = min(comp_cols.values()) if comp_cols else MARSH_COMPARISON_START_COL
        last_col = max(max(census_cols.values()), max(comp_cols.values()) if comp_cols else comp_start)
        sum_sheet = MARSH_SUMMARY_SHEET if MARSH_SUMMARY_SHEET in names else ("Summary" if "Summary" in names else None)
        return {
            "template_kind": "MARSH",
            "census_sheet": ws_name,
            "summary_sheet": sum_sheet,
            "header_row": hdr_row,
            "hint_row": hint_row,
            "first_data_row": first_data_row,
            "census_cols": census_cols,
            "comp_start_col": comp_start,
            "comp_cols": comp_cols,
            "expected_comp_headers": list(MARSH_COMPARISON_HEADERS),
            "last_col": last_col,
        }

    if kind == "SBU":
        ws_name = SBU_CENSUS_SHEET if SBU_CENSUS_SHEET in names else names[0]
        ws = wb[ws_name]
        hdr_row = SBU_HEADER_ROW
        for r in range(1, min(ws.max_row + 1, 15)):
            row_n = [_norm_hdr(ws.cell(r, c).value) for c in range(1, min(ws.max_column + 1, 15))]
            if "firstname" in row_n and "lastname" in row_n:
                hdr_row = r
                break
        hint_row = hdr_row + 1 if _norm_hdr(ws.cell(hdr_row + 1, 1).value) == "required" else None
        first_data_row = (hint_row + 1) if hint_row else (hdr_row + 1)
        census_cols = dict(SBU_COLS)
        for c in range(1, min(ws.max_column + 1, 16)):
            hk = _norm_hdr(ws.cell(hdr_row, c).value)
            if "firstname" in hk:
                census_cols["first"] = c
            elif "lastname" in hk:
                census_cols["last"] = c
            elif hk == "type":
                census_cols["type"] = c
            elif "birth" in hk or hk == "dob":
                census_cols["dob"] = c
            elif "sex" in hk or "gender" in hk:
                census_cols["gender"] = c
            elif "zip" in hk:
                census_cols["zip"] = c
            elif "waiv" in hk:
                census_cols["waived"] = c
            elif "tobacco" in hk or "smoker" in hk:
                census_cols["tobacco"] = c
            elif hk == "ssn":
                census_cols["ssn"] = c
            elif "email" in hk:
                census_cols["email"] = c
            elif "phone" in hk:
                census_cols["phone"] = c
            elif "hire" in hk:
                census_cols["hire_date"] = c
            elif "salary" in hk:
                census_cols["salary"] = c
        comp_sheet = SBU_COMPANY_SHEET if SBU_COMPANY_SHEET in names else None
        return {
            "template_kind": "SBU",
            "census_sheet": ws_name,
            "company_sheet": comp_sheet,
            "summary_sheet": None,
            "header_row": hdr_row,
            "hint_row": hint_row,
            "first_data_row": first_data_row,
            "census_cols": census_cols,
            "comp_start_col": None,
            "comp_cols": {},
            "expected_comp_headers": [],
            "last_col": max(census_cols.values()),
        }

    # RAPT
    ws_name = RAPT_CENSUS_SHEET if RAPT_CENSUS_SHEET in names else names[0]
    ws = wb[ws_name]
    hdr_row = HEADER_ROW
    for r in range(1, min(ws.max_row + 1, 35)):
        row_n = [_norm_hdr(ws.cell(r, c).value) for c in range(1, min(ws.max_column + 1, 20))]
        if "firstname" in row_n and "lastname" in row_n:
            hdr_row = r
            break
    first_data_row = hdr_row + 1
    census_cols = dict(TEMPLATE_COLS)
    last_uw_col = 0
    for c in range(1, min(ws.max_column + 1, 22)):
        hk = _norm_hdr(ws.cell(hdr_row, c).value)
        if not hk:
            continue
        if hk in _COMP_HEADER_CANONICAL:
            break
        last_uw_col = c
        if "datarow" in hk or hk in ("row", "rowno"):
            census_cols["data_row"] = c
        elif "firstname" in hk:
            census_cols["first"] = c
        elif "lastname" in hk:
            census_cols["last"] = c
        elif "gender" in hk or "sex" in hk:
            census_cols["gender"] = c
        elif "birth" in hk or hk == "dob":
            census_cols["dob"] = c
        elif "zip" in hk:
            census_cols["zip"] = c
        elif "relationship" in hk or "membertype" in hk:
            census_cols["relationship"] = c
        elif "dependentof" in hk:
            census_cols["dep_of"] = c
        elif hk.startswith("coverage") or "medicalcoverage" in hk:
            census_cols["coverage"] = c
        elif "cobra" in hk:
            census_cols["cobra"] = c
        elif "currentplan" in hk or "planname" in hk or "medicalplan" in hk:
            census_cols["plan"] = c
        elif "premium" in hk:
            census_cols["premium"] = c
        elif "email" in hk:
            census_cols["email"] = c
        elif "smoker" in hk:
            census_cols["smoker"] = c
        elif "heightfeet" in hk or ("height" in hk and "feet" in hk):
            census_cols["height_ft"] = c
        elif "heightinches" in hk or ("height" in hk and "inch" in hk):
            census_cols["height_in"] = c
        elif "weight" in hk:
            census_cols["weight"] = c
    default_comp_start = (last_uw_col + 1) if last_uw_col >= 10 else COMPARISON_START_COL
    comp_cols = resolve_comparison_columns(ws, hdr_row, COMPARISON_HEADERS, default_comp_start)
    comp_start = min(comp_cols.values()) if comp_cols else default_comp_start
    last_col = max(last_uw_col or max(census_cols.values()), max(comp_cols.values()) if comp_cols else comp_start)
    sum_sheet = RAPT_SUMMARY_SHEET if RAPT_SUMMARY_SHEET in names else ("Summary" if "Summary" in names else None)
    return {
        "template_kind": "RAPT",
        "census_sheet": ws_name,
        "summary_sheet": sum_sheet,
        "header_row": hdr_row,
        "hint_row": None,
        "first_data_row": first_data_row,
        "census_cols": census_cols,
        "comp_start_col": comp_start,
        "comp_cols": comp_cols,
        "expected_comp_headers": list(COMPARISON_HEADERS),
        "last_col": last_col,
    }

# OCR / External binaries
POPPLER_PATH = os.getenv("POPPLER_PATH", "")
TESSERACT_PATH = os.getenv("TESSERACT_PATH", "")

# ---- LLM Configuration (Anthropic Claude) -----------------------------------
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
ANTHROPIC_EFFORT = os.getenv("ANTHROPIC_EFFORT", "high")
ANTHROPIC_MAX_TOKENS = int(os.getenv("ANTHROPIC_MAX_TOKENS", "16000"))
_temp_env = os.getenv("ANTHROPIC_TEMPERATURE", "").strip()
ANTHROPIC_TEMPERATURE = (
    float(_temp_env)
    if (_temp_env and not any(tag in ANTHROPIC_MODEL.lower() for tag in ("opus-5-5", "opus-5.5")))
    else None
)
ANTHROPIC_STRUCTURED_OUTPUTS = os.getenv("ANTHROPIC_STRUCTURED_OUTPUTS", "false").lower() in ("true", "1", "yes")
ANTHROPIC_WORKSPACE_ID = os.getenv("ANTHROPIC_WORKSPACE_ID", "")

USE_LLM_FALLBACK = bool(ANTHROPIC_API_KEY)
LLM_FIRST = os.getenv("LLM_FIRST", "true").lower() in ("true", "1", "yes")

