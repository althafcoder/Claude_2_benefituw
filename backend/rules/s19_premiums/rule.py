"""Deterministic rule engine for Section 19 (Current & Renewal Premiums) & Section 13 (Renewal).

Governing instructions (single source of truth):
- `19. CURRENT AND RENEWAL PREMIUM POPULATION.md`
- `13. RENEWAL APPLICABILITY AND HANDLING.md`
- `14. RATE SHEET REQUIREMENT.md`

Responsibilities:
1. Salary-vs-Premium guard: never map salary/compensation columns (`Monthly Rate` beside
   `Hourly Rate` / `Annual Rate`, or salary-scale values > $5,000/mo) as medical premiums.
2. Employer Contribution + Employee Deduction monthly converter: on PEO/TriNet-style BERs
   without a single monthly premium column, sum medical ER contributions + EE deductions and
   convert pay frequency (`Biweekly * 26/12`, `Semi-Monthly * 2`, `Weekly * 52/12`, `Monthly * 1`).
3. Side-by-side CURRENT vs RENEWAL spreadsheet parser: deterministically extracts exact
   future-period `(plan, tier) -> monthly_renewal_rate` tables from both:
   - Horizontal Cost Analysis sheets (`2026 CURRENT` | `2027 RENEWAL` with `Renewal Monthly Premium`)
   - Multi-plan alternating sheets (`CURRENT PLAN` | `RENEWAL PLAN` columns over `RATES` tier rows)
   while ignoring legacy/historical rate tabs (e.g. `Medical Rates (2020)`).
4. Section 13 future-renewal 90-day guard: never discard a valid future renewal document
   (`effective > invoice_ref`) by misinterpreting its next-year `termination` date as the
   current plan year.
"""
from __future__ import annotations

import datetime as dt
import re
import statistics
from typing import Any

from utils import clean, norm_key, parse_date, std_coverage, to_money

_TIERS = frozenset({"EE", "ES", "EC", "FAM"})

_SALARY_SIBLING_KEYS = frozenset({
    "hourlyrate", "annualrate", "basesalary", "annualsalary", "flsastatus",
    "annualcomp", "annualcompensation", "compensation", "grosswages",
})
_SALARY_RATE_COL_KEYS = frozenset({"monthlyrate", "rate", "payrate"})

_ER_CONTRIB_RE = re.compile(
    r"(?:cmpy|company|employer|er)\s*(?:paid\s*)?(?:contrib(?:ution)?|cost)",
    re.I,
)
_EE_DEDUCT_RE = re.compile(
    r"(?:employee|ee)\s*(?:pre[\s\-]?tax|post[\s\-]?tax)?\s*(?:deduct(?:ion)?|contrib(?:ution)?|cost)",
    re.I,
)
_NON_DOLLAR_COL_RE = re.compile(
    r"(?:%|pct|percent|volume|coverage\s*amount|benefit\s*amount|limit|"
    r"suppl|dental|vision|vsp|life|ad&?d|\bstd\b|\bltd\b|disability|accident|critical|hospital|401k)",
    re.I,
)

_SKIP_RENEWAL_SHEET_RE = re.compile(
    r"(?:201\d|2020|2021|2022|2023|archive|csdata|csexport|csadmin|planorder|region|"
    r"dental|vision|accident|critical|hosp|life|std|ltd|er\s*contrib|benefit\s*changes)",
    re.I,
)
_NON_MEDICAL_PLAN_RE = re.compile(
    r"\b(dental|vision|vsp|life|ad&?d|std|ltd|disability|accident|critical|hospital|voluntary|"
    r"monthly\s*total|annual\s*total|total\s*enrollment|subtotal|difference|grand\s*total)\b",
    re.I,
)
_DATE_RANGE_RE = re.compile(
    r"(\d{1,2}/\d{1,2}/\d{2,4})\s*(?:to|through|thru|-|–)\s*(\d{1,2}/\d{1,2}/\d{2,4})",
    re.I,
)


def is_salary_rate_column(
    col_idx: int,
    headers: list[str],
    sample_values: list[Any] | None = None,
) -> bool:
    """Return True when a column (especially `Monthly Rate`) represents employee salary
    rather than an insurance premium.
    """
    if col_idx < 0 or col_idx >= len(headers):
        return False
    nk = norm_key(headers[col_idx])
    if nk not in _SALARY_RATE_COL_KEYS:
        return False

    # Check sibling headers for salary triplet markers (Hourly Rate / Monthly Rate / Annual Rate)
    sibling_keys = {norm_key(h) for i, h in enumerate(headers) if i != col_idx and h}
    if sibling_keys & _SALARY_SIBLING_KEYS:
        return True

    # Sanity bound: employee monthly medical premiums are virtually never > $5,000 median
    if sample_values:
        nums = [m for v in sample_values if (m := to_money(v)) is not None and m > 0]
        if len(nums) >= 3 and statistics.median(nums) > 5000.0:
            return True
    return False


def detect_pay_frequency_multiplier(
    docs: list[Any] | None = None,
    row_freq: Any = "",
) -> float:
    """Determine the pay-period -> monthly conversion multiplier.

    - Biweekly (26/yr) -> 26 / 12
    - Weekly (52/yr)   -> 52 / 12
    - Semi-Monthly (24/yr) -> 2.0
    - Monthly (12/yr)  -> 1.0
    - Annual (1/yr)    -> 1 / 12
    """
    def _from_str(s: str) -> float | None:
        low = s.lower()
        if re.search(r"\bbi[\s\-]?weekly\b", low):
            return 26.0 / 12.0
        if re.search(r"\bsemi[\s\-]?monthly\b", low):
            return 2.0
        if re.search(r"\bweekly\b", low):
            return 52.0 / 12.0
        if re.search(r"\bquarterly\b", low):
            return 1.0 / 3.0
        if re.search(r"\bannual(?:ly)?\b", low):
            return 1.0 / 12.0
        if re.search(r"\bmonthly\b", low):
            return 1.0
        return None

    rf = clean(row_freq)
    if rf:
        m = _from_str(rf)
        if m is not None:
            return m

    # Inspect sibling payroll/invoice/election tables for Pay Frequency / Pay Group Description
    counts: dict[float, int] = {}
    for doc in (docs or []):
        for tbl in (getattr(doc, "tables", None) or []):
            df = getattr(tbl, "df", None)
            if df is None or len(df) < 2:
                continue
            for r_idx in range(min(12, len(df))):
                hdrs = [clean(v) for v in df.iloc[r_idx].tolist()]
                freq_cols = [
                    i for i, h in enumerate(hdrs)
                    if h and re.search(r"pay\s*(?:freq|group\s*desc|cycle|period)", h, re.I)
                ]
                if not freq_cols:
                    continue
                for fc in freq_cols:
                    for v in df.iloc[r_idx + 1 : r_idx + 40, fc].tolist():
                        m = _from_str(clean(v))
                        if m is not None:
                            counts[m] = counts.get(m, 0) + 1
                break
    if counts:
        return max(counts.items(), key=lambda kv: kv[1])[0]
    return 1.0


def find_contribution_deduction_columns(headers: list[str]) -> list[int]:
    """Return column indices for medical Employer Contribution + Employee Deduction dollar columns.

    Requires AT LEAST ONE Employer Contribution column (`_ER_CONTRIB_RE`): an Employee-Deduction-only
    column (e.g. payroll `Employee Contribution` with no ER contribution column) is only the employee's
    payroll slice (often $0 when ER pays 100%) and must NEVER be treated as total medical premium.
    """
    er_cols: list[int] = []
    ee_cols: list[int] = []
    for idx, hdr in enumerate(headers):
        h = clean(hdr)
        if not h or _NON_DOLLAR_COL_RE.search(h):
            continue
        if _ER_CONTRIB_RE.search(h):
            er_cols.append(idx)
        elif _EE_DEDUCT_RE.search(h):
            ee_cols.append(idx)
    if not er_cols:
        return []
    return sorted(er_cols + ee_cols)


def extract_contribution_deduction_premium(
    row_values: list[Any],
    headers: list[str],
    freq_mult: float = 1.0,
) -> float | None:
    """Sum positive Employer Contribution + Employee Deduction amounts and convert to monthly."""
    cols = find_contribution_deduction_columns(headers)
    if not cols:
        return None
    total = 0.0
    found_any = False
    for idx in cols:
        if idx >= len(row_values):
            continue
        amt = to_money(row_values[idx])
        if amt is not None:
            found_any = True
            if amt > 0:
                total += amt
    if not found_any or total <= 0:
        return None
    return round(total * freq_mult, 2)


def _norm_tier_label(val: Any) -> str:
    s = clean(val)
    if not s:
        return ""
    low = re.sub(r"\s+", " ", s.lower()).strip()
    if any(k in low for k in ("deductible", "out-of-pocket", "oop", "maximum", "coinsurance", "copay", "individual/family", "indiv/fam")):
        return ""
    if low in ("employee", "employee only", "ee", "ee only", "single", "eo"):
        return "EE"
    if low in (
        "employee + spouse", "employee & spouse", "ee + spouse", "ee & spouse", "es",
        "emp + spouse", "emp & spouse", "emp. + spouse", "emp. & spouse",
    ):
        return "ES"
    if low in (
        "employee + child(ren)", "employee & child(ren)", "ee + child(ren)", "ee & child(ren)",
        "employee + child", "employee & child", "employee + children", "employee & children",
        "ee + child", "ee + children", "ec",
        "emp + child", "emp. + child", "emp + children", "emp. + children",
        "emp + child(ren)", "emp. + child(ren)",
    ):
        return "EC"
    if low in (
        "family", "employee + family", "employee & family", "ee + family", "ee & family",
        "fam", "ef", "emp + family", "emp. + family", "emp & family", "emp. & family",
    ):
        return "FAM"
    t = std_coverage(s)
    return t if t in _TIERS else ""


def _register_plan_aliases(target: dict[tuple[str, str], float], plan: str, tier: str, amt: float) -> None:
    """Register canonical plan name plus clean base/spacing variants for exact matching."""
    p = re.sub(r"\s+", " ", clean(plan)).strip()
    if not p or tier not in _TIERS or amt <= 0:
        return
    target[(p, tier)] = round(amt, 2)
    # Strip trailing carrier code in parentheses: "AETNA EPO 2000-80 NE (ENYC20...)" -> "AETNA EPO 2000-80 NE"
    base = re.sub(r"\s*\([^)]*\)\s*$", "", p).strip()
    if base and base != p:
        target.setdefault((base, tier), round(amt, 2))
    # Normalize "45/65" <-> "45-65" and "BlueCare"/"BlueOptions" <-> "Blue Care"/"Blue Options"
    slash_dash = re.sub(r"(\d)/(\d)", r"\1-\2", base or p)
    if slash_dash != (base or p):
        target.setdefault((slash_dash, tier), round(amt, 2))
    spaced = re.sub(r"\bBlue([A-Z][a-z]+)\b", r"Blue \1", base or p)
    if spaced != (base or p):
        target.setdefault((spaced, tier), round(amt, 2))


def _extract_workbook_plan_dates(doc: Any) -> tuple[dt.date | None, dt.date | None]:
    """Scan workbook summary/worksheet tabs for explicit `Plan Date Range: MM/DD/YYYY to MM/DD/YYYY`."""
    eff = term = None
    for tbl in (getattr(doc, "tables", None) or []):
        df = getattr(tbl, "df", None)
        if df is None:
            continue
        for r_idx in range(min(25, len(df))):
            row_txt = " ".join(clean(v) for v in df.iloc[r_idx].tolist() if clean(v))
            m = _DATE_RANGE_RE.search(row_txt)
            if m:
                d1, d2 = parse_date(m.group(1)), parse_date(m.group(2))
                if d1 and d2 and d2 > d1:
                    return d1, d2
    return eff, term


def _parse_horizontal_cost_analysis_sheet(df: Any) -> tuple[dict, dict, dt.date | None]:
    """Layout A: Left block = CURRENT, Right block = RENEWAL (e.g. Strategy Cost Analysis)."""
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    ren_eff: dt.date | None = None
    nrows, ncols = df.shape

    # Locate the RENEWAL column block header & Renewal Monthly Premium column in top 15 rows
    ren_block_col = None
    ren_prem_col = None
    cur_prem_col = None
    ren_year = None

    for r in range(min(15, nrows)):
        vals = [clean(v) for v in df.iloc[r].tolist()]
        for c, v in enumerate(vals):
            if not v:
                continue
            vu = v.upper()
            if vu == "RENEWAL" or re.search(r"\bRENEWAL\s+MONTHLY\s+PREMIUM\b", vu):
                if ren_block_col is None or c >= ren_block_col:
                    ren_block_col = c
                if "MONTHLY" in vu and "PREMIUM" in vu:
                    ren_prem_col = c
            elif re.search(r"\bCURRENT\s+MONTHLY\s+PREMIUM\b", vu):
                cur_prem_col = c
            # Check year immediately left of RENEWAL marker (e.g. col 11='2027', col 15='RENEWAL')
            if re.fullmatch(r"20[2-3]\d", vu) and ren_block_col is not None and c < ren_block_col:
                ren_year = int(vu)
            elif re.fullmatch(r"20[2-3]\d", vu) and any("RENEWAL" in x.upper() for x in vals[c + 1 : c + 6]):
                ren_year = int(vu)

    if ren_prem_col is None and ren_block_col is not None:
        # Look 1-3 rows below for "Renewal Monthly Premium" or "Monthly Premium" at/near ren_block_col
        for r in range(min(15, nrows)):
            vals = [clean(v) for v in df.iloc[r].tolist()]
            for c in range(max(0, ren_block_col - 2), min(ncols, ren_block_col + 4)):
                vu = vals[c].upper()
                if "MONTHLY" in vu and ("PREMIUM" in vu or "RATE" in vu):
                    ren_prem_col = c
                    break
            if ren_prem_col is not None:
                break

    if ren_prem_col is None:
        return ren_rates, cur_rates, None

    if ren_year and ren_year >= 2026:
        ren_eff = dt.date(ren_year, 1, 1)

    # Scan vertically for plan headers and tier rows
    current_plan = ""
    # Determine renewal block left boundary (usually 3-5 cols left of ren_prem_col)
    ren_left = max(0, ren_prem_col - 5)

    for r in range(nrows):
        vals = [clean(v) for v in df.iloc[r].tolist()]
        if not any(vals):
            continue

        # Check if this row is a tier row (look in renewal block first, then left block)
        tier = ""
        for c in list(range(ren_left, ren_prem_col)) + list(range(0, min(5, ren_left))):
            t = _norm_tier_label(vals[c])
            if t:
                tier = t
                break

        if tier and current_plan:
            ren_amt = to_money(df.iloc[r, ren_prem_col])
            if ren_amt is not None and ren_amt >= 50.0:
                _register_plan_aliases(ren_rates, current_plan, tier, ren_amt)
            if cur_prem_col is not None and cur_prem_col < ncols:
                cur_amt = to_money(df.iloc[r, cur_prem_col])
                if cur_amt is not None and cur_amt >= 50.0:
                    _register_plan_aliases(cur_rates, current_plan, tier, cur_amt)
            continue

        # Otherwise check if this row introduces a new medical plan block
        # (Plan header typically appears in ren_left..ren_prem_col-1 alongside '# of Active Employees' or 'Monthly')
        plan_cand = ""
        for c in range(ren_left, ren_prem_col):
            v = vals[c]
            if len(v) >= 6 and not re.search(r"^(?:#|monthly|annual|current|renewal|proposed|employee|employer|strategy|cost\s*analysis)", v, re.I):
                if not _NON_MEDICAL_PLAN_RE.search(v) and to_money(v) is None:
                    plan_cand = v
                    break
        if not plan_cand:
            # Fallback to left-side plan title when right block omits repeated title
            for c in range(0, min(4, ren_left)):
                v = vals[c]
                if len(v) >= 6 and re.search(r"\b(ppo|hmo|epo|pos|hdhp|hsa|aetna|blue|cigna|uhc|anthem|mcpos)\b", v, re.I):
                    if not _NON_MEDICAL_PLAN_RE.search(v):
                        plan_cand = v
                        break
        if plan_cand:
            current_plan = plan_cand
        elif any(_NON_MEDICAL_PLAN_RE.search(v) for v in vals[: ren_prem_col + 1] if v):
            # Stop collecting if we entered a Dental/Vision/Total section
            if any(re.search(r"\b(dental|vision|life|std|ltd)\b", v, re.I) for v in vals[:4] if v):
                current_plan = ""

    return ren_rates, cur_rates, ren_eff


def _parse_alternating_multiplan_sheet(df: Any) -> tuple[dict, dict]:
    """Layout B: Alternating `CURRENT PLAN` | `RENEWAL PLAN` columns above a `RATES` row."""
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    nrows, ncols = df.shape

    for r in range(nrows - 2):
        vals = [clean(v) for v in df.iloc[r].tolist()]
        ren_cols = [c for c, v in enumerate(vals) if re.fullmatch(r"renewal(?:\s+plan)?", v, re.I)]
        cur_cols = [c for c, v in enumerate(vals) if re.fullmatch(r"current(?:\s+plan)?", v, re.I)]
        if not ren_cols:
            continue

        # Verify next row has "RATES" or plan names and subsequent rows have tier labels
        plan_row = r + 1
        plan_vals = [clean(v) for v in df.iloc[plan_row].tolist()]
        tier_rows: list[tuple[int, str]] = []
        for tr in range(plan_row + 1, min(nrows, plan_row + 10)):
            t = _norm_tier_label(df.iloc[tr, 0])
            if t:
                tier_rows.append((tr, t))
            elif tier_rows and re.search(r"total|monthly|annual", clean(df.iloc[tr, 0]), re.I):
                break
        if len(tier_rows) < 2:
            continue

        def _read_block(cols: list[int], out: dict) -> None:
            for idx_c, col in enumerate(cols):
                plan_name = plan_vals[col] if col < len(plan_vals) else ""
                if not plan_name or _NON_MEDICAL_PLAN_RE.search(plan_name):
                    continue
                # Look at `col` and `col + 1` (many sheets put enrollment count in `col` and dollar rate in `col + 1`)
                next_boundary = ncols
                for other in sorted(ren_cols + cur_cols):
                    if other > col:
                        next_boundary = other
                        break
                span = list(range(col, min(next_boundary, col + 3)))
                for tr, tier in tier_rows:
                    # Pick the medical-scale dollar value ($50..$10,000) in the span (skips integer headcounts 0, 1, 2, 3 and non-rate strings like "$1,500 / $4,500")
                    chosen_amt = None
                    for sc in span:
                        raw_cell = df.iloc[tr, sc]
                        if isinstance(raw_cell, str) and ("/" in raw_cell or "%" in raw_cell):
                            continue
                        amt = to_money(raw_cell)
                        if amt is not None and 50.0 <= amt <= 10000.0:
                            chosen_amt = amt
                            break
                    if chosen_amt is not None:
                        _register_plan_aliases(out, plan_name, tier, chosen_amt)

        _read_block(ren_cols, ren_rates)
        _read_block(cur_cols, cur_rates)

    return ren_rates, cur_rates


def _parse_mar_allocation_sheet(df: Any) -> tuple[dict, dict]:
    """Layout C: Insperity Medical Allocation Report (MAR) with `Current Monthly Alloc.`
    and `New Monthly Alloc.` columns and stacked plan headers (e.g. `500 Deductible`).
    """
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    nrows, ncols = df.shape
    cur_col = None
    ren_col = None
    hdr_row = None

    for r in range(min(20, nrows)):
        vals = [re.sub(r"\s+", " ", clean(v)).lower() for v in df.iloc[r].tolist()]
        c_idx = next((i for i, v in enumerate(vals) if "current" in v and "monthly" in v and "alloc" in v), None)
        n_idx = next((i for i, v in enumerate(vals) if ("new" in v or "renewal" in v) and "monthly" in v and "alloc" in v), None)
        if c_idx is not None and n_idx is not None:
            cur_col, ren_col, hdr_row = c_idx, n_idx, r
            break

    if cur_col is None or ren_col is None or hdr_row is None:
        return ren_rates, cur_rates

    cur_plan = ""
    for r in range(hdr_row + 1, nrows):
        c0 = re.sub(r"\s+", " ", clean(df.iloc[r, 0])).strip() if ncols > 0 else ""
        if not c0:
            continue
        tier = _norm_tier_label(c0)
        if tier:
            if not cur_plan:
                continue
            c_amt = to_money(df.iloc[r, cur_col]) if cur_col < ncols else None
            r_amt = to_money(df.iloc[r, ren_col]) if ren_col < ncols else None
            if c_amt is not None and 50.0 <= c_amt <= 10000.0:
                _register_plan_aliases(cur_rates, cur_plan, tier, c_amt)
            if r_amt is not None and 50.0 <= r_amt <= 10000.0:
                _register_plan_aliases(ren_rates, cur_plan, tier, r_amt)
        else:
            # Check if this non-tier label is a plan section header (e.g. "500 Deductible", "1700 Deductible - HDHP")
            low = c0.lower()
            if any(k in low for k in ("total", "page", "grand", "subtotal", "note:", "summary")):
                cur_plan = ""
                continue
            if len(c0) >= 4 and not re.fullmatch(r"[\d.,$%+\-\s]+", c0):
                cur_plan = c0

    return ren_rates, cur_rates


def parse_side_by_side_renewal_workbook(doc: Any) -> dict[str, Any]:
    """Deterministically extract renewal rates, current rates, and effective/termination dates
    from multi-sheet carrier renewal workbooks (Layout A, Layout B, and Layout C MAR).
    """
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    eff, term = _extract_workbook_plan_dates(doc)

    for tbl in (getattr(doc, "tables", None) or []):
        tname = clean(getattr(tbl, "name", ""))
        if _SKIP_RENEWAL_SHEET_RE.search(tname):
            continue
        df = getattr(tbl, "df", None)
        if df is None or df.shape[0] < 4 or df.shape[1] < 3:
            continue

        # Try Layout C (Insperity MAR Current Monthly Alloc. | New Monthly Alloc.)
        c_ren, c_cur = _parse_mar_allocation_sheet(df)
        if c_ren or c_cur:
            ren_rates.update(c_ren)
            cur_rates.update(c_cur)
            continue

        # Try Layout B (alternating CURRENT PLAN | RENEWAL PLAN columns) first
        b_ren, b_cur = _parse_alternating_multiplan_sheet(df)
        if b_ren:
            ren_rates.update(b_ren)
            cur_rates.update(b_cur)
            continue

        # Try Layout A (horizontal CURRENT left | RENEWAL right Cost Analysis)
        a_ren, a_cur, a_eff = _parse_horizontal_cost_analysis_sheet(df)
        if a_ren:
            ren_rates.update(a_ren)
            cur_rates.update(a_cur)
            if not eff and a_eff:
                eff = a_eff

    return {
        "renewal_rates": ren_rates,
        "current_rates": cur_rates,
        "effective": eff,
        "termination": term,
    }


def is_current_year_renewal_over_90_days(
    effective: dt.date | None,
    termination: dt.date | None,
    ref: dt.date | None,
) -> bool:
    """Section 13 90-day guard.

    Returns True ONLY when the document covers the CURRENT plan year (`effective <= ref`)
    and its renewal date (`termination + 1 day`) is more than 90 days after `ref`.

    A document whose `effective > ref` IS ALREADY the future renewal period and must NEVER
    be discarded based on its next-year `termination` date.
    """
    if not termination or not ref:
        return False
    if effective is not None and effective > ref:
        return False
    renewal_date = termination + dt.timedelta(days=1)
    return (renewal_date - ref).days > 90
