"""Parse renewal rate documents and pick the applicable FUTURE-period renewal."""
from __future__ import annotations

import logging
import re
from datetime import date
from typing import Optional

from classifier import FIELD_ALIASES, body, detect_header
from models import InvoiceDoc, InvoiceRecord, RenewalDoc
from readers import RawDoc
from utils import clean, is_blank, norm_key, parse_date, split_full_name, std_coverage, to_money

log = logging.getLogger("census.renewal")

_TIERS = ["EE", "ES", "EC", "FAM"]
_DATE = r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\.? \d{1,2},? \d{4})"
_RENEW_PREM = ["renewalpremium", "renewalrate", "newrate", "newpremium", "proposedrate", "proposedpremium",
               "renewal", "premium", "rate", "monthlyrate", "monthlypremium", "totalpremium"]


def _dates(doc: RawDoc) -> tuple[Optional[date], Optional[date]]:
    text = doc.text or ""
    eff = term = None
    # Check Plan Year: MM/DD/YYYY - MM/DD/YYYY e.g. "Plan Year: 06/01/2026 - 05/31/2027"
    m_py = re.search(rf"(?:renewal|coverage|plan)\s*(?:period|year)\s*[:\-]?\s*{_DATE}\s*(?:to|through|thru|-|–)\s*{_DATE}", text, re.I)
    if m_py:
        eff = parse_date(m_py.group(1))
        term = parse_date(m_py.group(2))
    m = re.search(rf"rates?\s+(?:as\s+of|effective)\s*[:\-]?\s*{_DATE}", text, re.I)
    explicit = bool(m and parse_date(m.group(1)))
    if explicit:
        eff = parse_date(m.group(1))
    if not eff:
        m = re.search(rf"(?:renewal\s*date|(?:renewal\s*)?effective\s*(?:date)?)\s*[:\-]?\s*{_DATE}", text, re.I)
        if m:
            eff = parse_date(m.group(1))
    if not term:
        m = re.search(rf"(?:termination|term(?:ination)?\s*date|expir\w*)\s*[:\-]?\s*{_DATE}", text, re.I)
        if m:
            term = parse_date(m.group(1))
    # Plan-level effective dates printed on rate rows are more authoritative than a report/header date.
    row_dates = []
    for line in text.splitlines():
        if len(re.findall(r"\$\s*[0-9,]+\.[0-9]{2}", line)) >= 2:
            for ds in re.findall(r"\b\d{1,2}/\d{1,2}/\d{4}\b", line):
                d = parse_date(ds)
                if d:
                    row_dates.append(d)
    if row_dates and not explicit:
        eff = max(row_dates)
    return eff, term


def _version_rank(doc: RawDoc) -> int:
    low = (doc.path.stem + " " + (doc.text or "")[:1200]).lower()
    rank = 0
    if re.search(r"\bfinal\b", low):
        rank += 2
    if re.search(r"\b(revised|rev\b|updated|amended)", low):
        rank += 1
    if re.search(r"\bdraft\b|preliminary|illustrative", low):
        rank -= 2
    return rank


def _tier_columns(labels: list[str]) -> dict[str, int]:
    out = {}
    for i, lab in enumerate(labels):
        t = std_coverage(lab)
        if t in _TIERS and t not in out:
            out[t] = i
    return out


def _records_from_renewal_text(text: str) -> dict:
    tier_map = {
        'employee': 'EE',
        'employee+child(ren)': 'EC',
        'employee+child': 'EC',
        'employee+children': 'EC',
        'ee+spouse/domestic partner': 'ES',
        'ee+spouse': 'ES',
        'employee+spouse': 'ES',
        'family': 'FAM'
    }
    rates = {}
    amt_re = re.compile(r'\$\s*([0-9,]+\.[0-9]{2})')

    for page in text.split('--- [Page'):
        current_plan = ''
        for line in page.splitlines():
            l_strip = line.strip()
            m_p = re.search(r'(?:^\d{5,}\s+)?([A-Z]{2,}\s+(?:PPO|HMO|HDHP|EPO|POS|INDEMNITY)\s+[A-Za-z0-9\- ]+)', l_strip)
            if m_p:
                plan_cand = re.sub(r'^\d+\s+', '', m_p.group(1)).strip()
                parts = re.split(r'\s{4,}', plan_cand)
                cand = parts[0].strip()
                if not any(w in cand.upper() for w in ['DENTAL', 'VISION', 'LIFE', 'DEN ']):
                    current_plan = cand

            m_tier = re.search(r'^\s*(Employee(?:\+Child(?:ren)?)?|EE\+Spouse(?:/Domestic Partner)?|Family)\b', line, re.I)
            if m_tier and current_plan:
                t_str = m_tier.group(1).lower().replace(' ', '')
                t = None
                for k, v in tier_map.items():
                    if k.replace(' ', '') == t_str:
                        t = v
                        break
                if t:
                    amts = amt_re.findall(line)
                    if len(amts) >= 2:
                        rates[(current_plan, t)] = to_money(amts[1])
                    elif len(amts) == 1:
                        rates[(current_plan, t)] = to_money(amts[0])
    return rates


_MEMBER_RENEWAL_LINE_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z'\-\. ]{3,45}?)\s+(\d{2})\s+([MF])\s+([ECFS]|EE|ES|EC|FAM)\s+([AC])\s+"
    r"(?:\d{1,2}\s+)?(?:\d{1,2}\s+)?([A-Za-z0-9\-/]{3,25})\s+\$\s*([0-9,]+\.[0-9]{2})\s+"
    r"([A-Za-z0-9\-/]{3,25})\s+\$\s*([0-9,]+\.[0-9]{2})\b",
    re.M,
)


def _parse_member_level_renewal(text: str) -> tuple[dict, dict[str, str], dict]:
    """Dynamically extract member-level renewal schedules (e.g. Appendix A 'Employee enrollment detail and rates')
    returning (employee_rates, plan_mapping, modal_tier_rates)."""
    from collections import Counter, defaultdict
    emp_rates: dict = {}
    plan_map: dict[str, str] = {}
    bucket: dict[tuple[str, str], list[float]] = defaultdict(list)

    for m in _MEMBER_RENEWAL_LINE_RE.finditer(text or ""):
        raw_name = clean(m.group(1))
        if raw_name.lower().replace(" ", "") in ("coveredemployee", "totalpremium", "employeename"):
            continue
        cov_raw = clean(m.group(4))
        tier = std_coverage(cov_raw) or "EE"
        curr_plan = clean(m.group(6))
        curr_prem = to_money(m.group(7))
        ren_plan = clean(m.group(8))
        ren_prem = to_money(m.group(9))
        if not curr_plan or not ren_plan or ren_prem is None:
            continue
        norm_name = re.sub(r"[^a-z]", "", raw_name.lower())
        if not norm_name:
            continue
        emp_rates[norm_name] = {
            "raw_name": raw_name,
            "tier": tier,
            "current_plan": curr_plan,
            "current_premium": curr_prem,
            "renewal_plan": ren_plan,
            "renewal_premium": ren_prem,
        }
        plan_map[curr_plan] = ren_plan
        bucket[(curr_plan, tier)].append(round(ren_prem, 2))
        bucket[(ren_plan, tier)].append(round(ren_prem, 2))

    modal_rates: dict[tuple[str, str], float] = {}
    for k, vals in bucket.items():
        if vals:
            modal_rates[k] = Counter(vals).most_common(1)[0][0]
    return emp_rates, plan_map, modal_rates


_PLAN_ID_LINE_RE = re.compile(
    r"^\s*Plan\s+ID\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-]{3,19})(?:\s+([A-Z0-9][A-Z0-9\-]{3,19}))?\s*$",
    re.I,
)
_COMP_TIER_PAIR_RE = re.compile(
    r"\b(EO|EE|ES|EC|EF|FAM|Employee\s+Only|Employee\s*\+\s*Spouse|Employee\s*\+\s*Child(?:\(ren\)|ren)?|Family)\s*:\s*\$\s*([0-9,]+\.[0-9]{2})",
    re.I,
)
_PLAN_DIR_LINE_RE = re.compile(
    r"^\s*([A-Z][A-Z0-9]{4,14})\s+([A-Za-z][A-Za-z0-9\s\-/&\.]{5,60}?)\s+\d+\s+\$[0-9,]+\.[0-9]{2}\s*$"
)
_COMP_TIER_NORM = {
    "eo": "EE", "ee": "EE", "employeeonly": "EE",
    "es": "ES", "employee+spouse": "ES",
    "ec": "EC", "employee+child": "EC", "employee+children": "EC", "employee+child(ren)": "EC",
    "ef": "FAM", "fam": "FAM", "family": "FAM",
}


def _parse_composite_renewal_blocks(text: str) -> tuple[dict, dict, dict[str, str], dict[str, str]]:
    """Deterministically extract Current & Renewal composite rate blocks and Plan ID -> Name directory.

    Handles carrier 'Renewal at a Glance' blocks where a ``Plan ID <curr> [<ren>]`` line is followed
    by tier lines such as ``EO: $809.86   EO: $1,173.52`` (current rate then renewal rate, or a
    single renewal rate). Returns ``(renewal_rates, current_rates, plan_mapping, plan_names)``.
    """
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    plan_map: dict[str, str] = {}
    plan_names: dict[str, str] = {}

    curr_plan = ""
    ren_plan = ""
    lines_since_plan = 0

    for line in (text or "").splitlines():
        if re.match(r"^\s*(?:---+\s*\[EXTRACTED\s+TABLES|===\s*Table)", line, re.I):
            curr_plan = ren_plan = ""
            continue
        m_dir = _PLAN_DIR_LINE_RE.match(line)
        if m_dir:
            pid, pname = m_dir.group(1).strip(), clean(m_dir.group(2))
            if pid and pname and not any(w in pname.upper() for w in ("DENTAL", "VISION", "LIFE")):
                plan_names.setdefault(pid, pname)

        m_pid = _PLAN_ID_LINE_RE.match(line)
        if m_pid:
            curr_plan = m_pid.group(1).strip()
            ren_plan = (m_pid.group(2) or m_pid.group(1)).strip()
            lines_since_plan = 0
            if curr_plan and ren_plan:
                plan_map.setdefault(curr_plan, ren_plan)
            continue
        if re.match(r"^\s*Plan\s+ID\b", line, re.I):
            # Any other Plan ID header (e.g. a table row with NaN) ends the previous plan block
            curr_plan = ren_plan = ""
            continue

        if ren_plan:
            lines_since_plan += 1
            if lines_since_plan > 25 or re.search(r"Total\s+Monthly\s+Medical\s+Premium", line, re.I):
                curr_plan = ren_plan = ""
                continue
            pairs = _COMP_TIER_PAIR_RE.findall(line)
            if not pairs:
                continue
            # Group amounts by canonical tier on this line (typical layout: Current col then Renewal col)
            by_tier: dict[str, list[float]] = {}
            for raw_t, raw_amt in pairs:
                tk = _COMP_TIER_NORM.get(re.sub(r"\s+", "", raw_t).lower())
                amt = to_money(raw_amt)
                if tk and amt is not None and amt > 0:
                    by_tier.setdefault(tk, []).append(amt)
            for tk, amts in by_tier.items():
                if len(amts) >= 2:
                    cur_rates.setdefault((curr_plan, tk), amts[0])
                    ren_rates.setdefault((ren_plan, tk), amts[1])
                elif len(amts) == 1:
                    ren_rates.setdefault((ren_plan, tk), amts[0])

    return ren_rates, cur_rates, plan_map, plan_names


_TIER_CUR_REN_HDR_RE = re.compile(
    r"\btier\b.*\bcurrent\b.*\b(?:renewal|proposed|new)\b|\btier\b.*\b(?:renewal|proposed|new)\b.*\bcurrent\b",
    re.I,
)
_TIER_CUR_REN_ROW_RE = re.compile(
    r"^\s*(Employee\s+Only|Employee\s*\+\s*Spouse|Emp\s*\+\s*Spouse|EE\s*\+\s*Spouse|"
    r"Employee\s*\+\s*Child(?:\(ren\)|ren)?|Emp\s*\+\s*Child(?:\(ren\)|ren)?|EE\s*\+\s*Child(?:\(ren\)|ren)?|"
    r"Employee\s*\+\s*Family|Emp\s*\+\s*Family|EE\s*\+\s*Family|Family|Employee|EE|ES|EC|EF|FAM)\b",
    re.I,
)
_TIER_CUR_REN_NOISE_RE = re.compile(
    r"^(?:funding\s+details|costs?\s+are\s+displayed|individual\s+stop\s+loss|aggregate\s+stop\s+loss|"
    r"monthly\s+cost|annual\s+cost|total\b|pepm\b|table\s+\d+|page\s+\d+|additional\s+details|"
    r"admin\s+broker|fixed\s+claims|tier\b|---)",
    re.I,
)
_TIER_CUR_REN_NON_MED_RE = re.compile(r"\b(dental|vision|life|ad&?d|std|ltd|disability|accident|critical)\b", re.I)


def _parse_tier_current_renewal_tables(text: str) -> tuple[dict, dict]:
    """Deterministically extract tabular 'Tier [Subs] Current Renewal' medical rate summary blocks
    from carrier proposals and renewals (e.g. 'HSA 6000 / Tier Subs Current Renewal / Employee 50 $300.00 $330.00').

    Returns ``(renewal_rates, current_rates)`` keyed by ``(plan_name, canonical_tier)``.
    """
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    amt_re = re.compile(r"\$\s*([0-9,]+\.[0-9]{2})")
    lines = (text or "").splitlines()

    i = 0
    while i < len(lines):
        ln = clean(lines[i])
        if not ln or not _TIER_CUR_REN_HDR_RE.search(ln):
            i += 1
            continue
        low_hdr = ln.lower()
        cur_pos = low_hdr.find("current")
        ren_m = re.search(r"\b(?:renewal|proposed|new)\b", low_hdr)
        ren_pos = ren_m.start() if ren_m else cur_pos + 1
        cur_first = cur_pos < ren_pos

        # Look back up to 6 lines for the plan title (prefer non-network medical plan heading)
        plan_name = ""
        fallback_plan = ""
        for back in range(1, min(7, i + 1)):
            cand = clean(lines[i - back])
            if not cand or "$" in cand or "%" in cand or len(cand) > 80:
                continue
            if _TIER_CUR_REN_NOISE_RE.match(cand):
                continue
            if _TIER_CUR_REN_NON_MED_RE.search(cand):
                plan_name = "__NON_MED__"
                break
            if re.search(r"\bnetwork\s*$", cand, re.I) and not re.search(r"\b(hsa|ppo|hmo|hdhp|epo|pos|plan|gold|silver|bronze|platinum|\d{3,4})\b", cand, re.I):
                if not fallback_plan:
                    fallback_plan = cand
                continue
            plan_name = cand
            break
        if plan_name == "__NON_MED__":
            i += 1
            continue
        if not plan_name:
            plan_name = fallback_plan or "Medical Plan"

        j = i + 1
        parsed_any = False
        non_tier_streak = 0
        while j < len(lines):
            row_ln = clean(lines[j])
            if not row_ln:
                j += 1
                continue
            if re.match(r"^(?:monthly\s+cost|annual\s+cost|total\b|additional\s+details|---\s*\[page)", row_ln, re.I):
                break
            m_t = _TIER_CUR_REN_ROW_RE.match(row_ln)
            if m_t:
                tier_std = std_coverage(m_t.group(1))
                amts = [to_money(a) for a in amt_re.findall(row_ln)]
                amts = [a for a in amts if a is not None and a > 0]
                if tier_std in _TIERS and len(amts) >= 2:
                    c_amt, r_amt = (amts[0], amts[1]) if cur_first else (amts[1], amts[0])
                    cur_rates.setdefault((plan_name, tier_std), c_amt)
                    ren_rates.setdefault((plan_name, tier_std), r_amt)
                    parsed_any = True
                    non_tier_streak = 0
                j += 1
                continue
            non_tier_streak += 1
            if (parsed_any and non_tier_streak >= 2) or non_tier_streak >= 4:
                break
            j += 1
        i = j if parsed_any else i + 1

    return ren_rates, cur_rates


def _parse_peo_health_employee_roster(doc: RawDoc) -> tuple[dict, dict[str, str], dict, dict, Optional[date]]:
    """Deterministically extract PEO Renewal 'Health Employee Roster' tables (e.g. Helpside)
    that list each currently enrolled employee's current plan/premium alongside renewal plan/premium.

    Returns ``(employee_rates, plan_mapping, renewal_rates, current_rates, effective_date)``.
    """
    emp_rates: dict = {}
    plan_map: dict[str, str] = {}
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    eff_date: Optional[date] = None

    text = doc.text or ""
    # Detect exact renewal effective date from 'Last Renewal: M/D/YYYY' + '<YYYY> Renewal'
    m_last = re.search(r"Last\s+Renewal\s*:\s*(\d{1,2}/\d{1,2}/\d{4})", text, re.I)
    m_ryr = re.search(r"\b(20\d{2})\s+Renewal\b", text, re.I)
    if m_last:
        last_dt = parse_date(m_last.group(1))
        if last_dt:
            yr = int(m_ryr.group(1)) if m_ryr and int(m_ryr.group(1)) > last_dt.year else (last_dt.year + 1)
            try:
                eff_date = date(yr, last_dt.month, last_dt.day)
            except ValueError:
                eff_date = date(yr, 1, 1)
    elif m_ryr:
        eff_date = date(int(m_ryr.group(1)), 1, 1)

    _NON_MED_ROW_RE = re.compile(
        r"\b(vision|vsp|dental|life\s+insurance|group\s+accident|hospital\s+indemnity|"
        r"critical\s+illness|short\s+term\s+disability|long\s+term\s+disability|lifelock|teladoc)\b",
        re.I,
    )
    _STOP_ROW_RE = re.compile(r"^(?:total|sub\s*total|difference|effective\s+increase)\b", re.I)

    def _clean_plan(p: str) -> str:
        s = re.sub(r"[†‡\*]+", "", clean(p)).strip()
        return s

    for t in (doc.tables or []):
        df = t.df
        if df is None or len(df) < 2 or df.shape[1] < 7:
            continue
        hdr_cells = [clean(v) for v in df.iloc[0].tolist()]
        hdr_blob = " ".join(hdr_cells)
        hdr_low = hdr_blob.lower()
        if not ("first name" in hdr_low and "last name" in hdr_low and "coverage level" in hdr_low and "monthly premium" in hdr_low):
            continue
        plan_years = sorted({int(y) for y in re.findall(r"\b(20\d{2})\s+plan\b", hdr_blob, re.I)})
        if len(plan_years) < 2:
            continue
        # Ensure this is the Health/Medical roster, not Vision/Dental/Supplemental
        body_sample = " ".join(clean(v) for v in df.iloc[1:min(6, len(df))].values.flatten())
        if _NON_MED_ROW_RE.search(body_sample):
            continue

        cur_yr, ren_yr = plan_years[0], plan_years[-1]
        if eff_date is None:
            eff_date = date(ren_yr, 1, 1)

        # Find column of current-year plan (typically the last column labeled '<cur_yr> Plan')
        cur_plan_col = next(
            (idx for idx, h in enumerate(hdr_cells) if re.search(rf"\b{cur_yr}\s+plan\b", h, re.I)),
            df.shape[1] - 1,
        )
        # Detect order of total monthly premium columns (Helpside: ren_yr Total at col 5, cur_yr Total at col 6)
        m_tot_yrs = re.findall(r"\b(20\d{2})\s+total\b", hdr_blob, re.I)
        ren_first = not (len(m_tot_yrs) >= 2 and int(m_tot_yrs[0]) < int(m_tot_yrs[1]))

        for r_idx in range(1, len(df)):
            row = [clean(v) for v in df.iloc[r_idx].tolist()]
            fn = row[0] if len(row) > 0 else ""
            ln = row[1] if len(row) > 1 else ""
            joined_head = f"{fn} {ln}".strip()
            if not fn or not ln or _STOP_ROW_RE.match(fn) or _STOP_ROW_RE.match(joined_head):
                continue
            if any(_STOP_ROW_RE.match(c) for c in row[:5] if c):
                continue

            # Locate coverage level, renewal plan, and first two dollar totals dynamically
            cov_raw = row[3] if len(row) > 3 else ""
            tier = std_coverage(cov_raw)
            if tier not in _TIERS:
                continue
            ren_plan = _clean_plan(row[4] if len(row) > 4 else "")
            cur_plan = _clean_plan(row[cur_plan_col] if cur_plan_col < len(row) else "")
            if not cur_plan or _NON_MED_ROW_RE.search(f"{cur_plan} {ren_plan}"):
                continue

            moneys = [to_money(c) for c in row[5:cur_plan_col] if to_money(c) is not None]
            if len(moneys) < 2:
                continue
            ren_prem = moneys[0] if ren_first else moneys[1]
            cur_prem = moneys[1] if ren_first else moneys[0]
            if ren_prem is None or cur_prem is None or cur_prem <= 0:
                continue

            raw_name = f"{fn} {ln}".strip()
            norm_name = re.sub(r"[^a-z]", "", raw_name.lower())
            if not norm_name:
                continue
            emp_rates[norm_name] = {
                "raw_name": raw_name,
                "first": fn,
                "last": ln,
                "tier": tier,
                "raw_tier": cov_raw,
                "current_plan": cur_plan,
                "current_premium": round(float(cur_prem), 2),
                "renewal_plan": ren_plan,
                "renewal_premium": round(float(ren_prem), 2),
                "source": doc.name,
            }
            if ren_plan:
                plan_map[cur_plan] = ren_plan
                ren_rates[(ren_plan, tier)] = round(float(ren_prem), 2)
            ren_rates[(cur_plan, tier)] = round(float(ren_prem), 2)
            cur_rates[(cur_plan, tier)] = round(float(cur_prem), 2)

    return emp_rates, plan_map, ren_rates, cur_rates, eff_date


def _parse_carrier_enrollment_detail_roster(doc: RawDoc) -> tuple[dict, dict[str, str], dict, dict, Optional[date]]:
    """Deterministically extract carrier Renewal 'Employee Enrollment Detail and Funding Rates'
    tables (e.g. Medical Mutual / COSE MEWA) that show each enrolled employee's medical Contract
    Type, Current Rate, and New (Renewal) Rate alongside Dental/Vision/Total columns.

    Strictly isolates the Medical column group (ignoring Dental, Vision, and Combined Totals).
    Returns ``(employee_rates, plan_mapping, renewal_rates, current_rates, effective_date)``.
    """
    emp_rates: dict = {}
    plan_map: dict[str, str] = {}
    ren_rates: dict[tuple[str, str], float] = {}
    cur_rates: dict[tuple[str, str], float] = {}
    eff_date: Optional[date] = None

    text = doc.text or ""
    if not re.search(r"\bemployee\s+enrollment\s+detail\b", text, re.I):
        return emp_rates, plan_map, ren_rates, cur_rates, eff_date

    # Effective / Renewal date (e.g. "Renewal Date : 02/01/2027")
    m_eff = re.search(r"Renewal\s+Date\s*[:\-]?\s*(\d{1,2}/\d{1,2}/\d{4})", text, re.I)
    if m_eff:
        eff_date = parse_date(m_eff.group(1))

    # Parse carrier Contract Type(s) legend dynamically (e.g. "FCN - Family", "S - Employee")
    contract_map: dict[str, str] = {
        "S": "EE", "EE": "EE", "EO": "EE", "EMP": "EE",
        "ES": "ES", "SP": "ES", "EC": "EC", "CH": "EC",
        "FCN": "FAM", "FAM": "FAM", "EF": "FAM", "F": "FAM",
    }
    m_leg = re.search(r"Contract\s+Type\(s\)(.{0,400})", text, re.I | re.S)
    if m_leg:
        for code_raw, desc_raw in re.findall(r"\b([A-Z0-9]{1,6})\s*[\-–:]\s*([A-Za-z][A-Za-z \+/()]{2,30})", m_leg.group(1)):
            mapped = std_coverage(desc_raw)
            if mapped in _TIERS:
                contract_map[code_raw.strip().upper()] = mapped

    # Identify current medical plan name from renewal text (when a single current plan is shown)
    cur_plan = ""
    for pat in (
        r"Select\s+an\s+Alternate\s+Plan\s+option\s+for\s+([A-Za-z0-9][A-Za-z0-9 \-/]{3,45}?)(?:\.|\n|$)",
        r"([A-Z]{2,6}\s+[0-9A-Za-z\-/]{3,25}(?:\s+RX)?)\s+\$[0-9,]+\.[0-9]{2}\s+Current\b",
        r"EVALUATE\s+YOUR\s+PLAN\s+([A-Z]{2,6}\s+[0-9A-Za-z\-/]{3,25}(?:\s+RX)?)\s+IN[\-\s]NETWORK",
    ):
        m_p = re.search(pat, text, re.I)
        if m_p:
            cand = clean(m_p.group(1))
            if cand and not re.search(r"\b(dental|vision|life)\b", cand, re.I):
                cur_plan = cand
                break

    _STOP_RE = re.compile(r"^(?:total|sub\s*total|grand\s+total|contract\s+type|final\s+billed|all\s+funding|actual\s+monthly|dental\s+and\s+vision|a\s+\$)", re.I)

    for t in (doc.tables or []):
        df = t.df
        if df is None or len(df) < 4 or df.shape[1] < 8:
            continue
        # Locate group-banner row containing both "Census" and "Medical"
        grp_row_idx = None
        med_col = None
        for r_i in range(min(5, len(df))):
            row_vals = [clean(v) for v in df.iloc[r_i].tolist()]
            row_low = [v.lower() for v in row_vals]
            if any("census" in v for v in row_low) and any("medical" in v for v in row_low):
                grp_row_idx = r_i
                med_col = next(idx for idx, v in enumerate(row_low) if "medical" in v)
                break
        if grp_row_idx is None or med_col is None or med_col + 2 >= df.shape[1]:
            continue

        # Data rows start after the sub-header row (grp_row_idx + 2)
        for r_i in range(grp_row_idx + 1, len(df)):
            row = [clean(v) for v in df.iloc[r_i].tolist()]
            raw_name = row[0] if row else ""
            if not raw_name or _STOP_RE.match(raw_name):
                continue
            # Skip rotated/reversed sub-header row (e.g. 'emaN\neeyolpmE')
            if any(tok in raw_name.lower() for tok in ("eman", "eeyolpme", "employee name", "contract")):
                continue
            c_code = (row[med_col] if med_col < len(row) else "").strip().upper()
            tier = contract_map.get(c_code) or std_coverage(c_code)
            cur_prem = to_money(row[med_col + 1] if med_col + 1 < len(row) else "")
            ren_prem = to_money(row[med_col + 2] if med_col + 2 < len(row) else "")
            if tier not in _TIERS or cur_prem is None or cur_prem <= 0:
                continue

            fn, ln = split_full_name(raw_name)
            if not fn or not ln:
                continue
            gender = (row[1].strip().upper()[:1] if len(row) > 1 and row[1].strip().upper()[:1] in ("M", "F") else "")
            norm_name = re.sub(r"[^a-z]", "", f"{fn}{ln}".lower())
            if not norm_name:
                continue
            emp_rates[norm_name] = {
                "raw_name": raw_name,
                "first": fn,
                "last": ln,
                "gender": gender,
                "tier": tier,
                "raw_tier": c_code,
                "current_plan": cur_plan,
                "current_premium": round(float(cur_prem), 2),
                "renewal_plan": cur_plan,
                "renewal_premium": round(float(ren_prem), 2) if ren_prem is not None else None,
                "source": doc.name,
            }
            if cur_plan:
                plan_map[cur_plan] = cur_plan
                cur_rates[(cur_plan, tier)] = round(float(cur_prem), 2)
                if ren_prem is not None and ren_prem > 0:
                    ren_rates[(cur_plan, tier)] = round(float(ren_prem), 2)

    return emp_rates, plan_map, ren_rates, cur_rates, eff_date


def build_invoice_docs_from_renewal_rosters(ren_docs: list[RenewalDoc]) -> list[InvoiceDoc]:
    """Convert renewal documents that include a member-level current-period medical enrollment
    roster (PEO Health Employee Roster or Carrier Employee Enrollment Detail) into
    invoice-equivalent `InvoiceDoc` objects (Section 11.1A / 11.4)."""
    out: list[InvoiceDoc] = []
    for rd in ren_docs or []:
        emp_rates = getattr(rd, "employee_rates", None) or {}
        if not emp_rates:
            continue
        recs: list[InvoiceRecord] = []
        for rec in emp_rates.values():
            cur_plan = clean(rec.get("current_plan"))
            cur_prem = rec.get("current_premium")
            raw_name = clean(rec.get("raw_name"))
            if not raw_name or cur_prem is None or float(cur_prem) <= 0:
                continue
            fn = clean(rec.get("first"))
            ln = clean(rec.get("last"))
            if not fn or not ln:
                spaced_raw = re.sub(r"([a-z])([A-Z])", r"\1 \2", raw_name)
                fn, ln = split_full_name(spaced_raw)
            tier = std_coverage(rec.get("tier") or rec.get("raw_tier")) or "EE"
            ir = InvoiceRecord(
                first=fn,
                last=ln,
                raw_name=raw_name,
                gender=clean(rec.get("gender")),
                tier=tier,
                plan=cur_plan,
                raw_plan=cur_plan,
                premium=round(float(cur_prem), 2),
                current_premium=round(float(cur_prem), 2),
                status="Active",
                source=rec.get("source") or rd.path,
                raw_data={"raw_tier": rec.get("raw_tier") or tier, "from_renewal_roster": True},
            )
            recs.append(ir)
        if recs:
            # Estimate current period as the calendar year prior to renewal effective date
            p_start = p_end = None
            if rd.effective:
                try:
                    p_start = date(rd.effective.year - 1, rd.effective.month, rd.effective.day)
                    p_end = date(rd.effective.year - 1, 12, 31) if rd.effective.month == 1 else rd.effective
                except ValueError:
                    pass
            out.append(
                InvoiceDoc(
                    path=rd.path,
                    records=recs,
                    period_start=p_start,
                    period_end=p_end,
                    entity=f"roster::{rd.path}",
                )
            )
    return out


def parse_renewal(doc: RawDoc) -> RenewalDoc:
    eff, term = _dates(doc)
    rd = RenewalDoc(path=doc.name, effective=eff, termination=term, version_rank=_version_rank(doc))

    # 0a. Deterministic PEO Renewal Health Employee Roster parser (e.g. Helpside current + renewal roster)
    peo_emp_rates, peo_plan_map, peo_ren_rates, peo_cur_rates, peo_eff = _parse_peo_health_employee_roster(doc)
    if peo_emp_rates:
        rd.employee_rates.update(peo_emp_rates)
        rd.plan_mapping.update(peo_plan_map)
        rd.rates.update(peo_ren_rates)
        rd.current_rates.update(peo_cur_rates)
        if peo_eff:
            rd.effective = peo_eff
        log.info(
            "Extracted %d member-level current+renewal medical roster row(s) (eff=%s) from %s",
            len(peo_emp_rates), rd.effective, doc.name,
        )

    # 0b. Deterministic Carrier Renewal 'Employee Enrollment Detail and Funding Rates' parser
    #     (e.g. Medical Mutual / COSE MEWA: isolates Medical Contract Type, Current Rate, New Rate)
    if not rd.employee_rates:
        car_emp_rates, car_plan_map, car_ren_rates, car_cur_rates, car_eff = _parse_carrier_enrollment_detail_roster(doc)
        if car_emp_rates:
            rd.employee_rates.update(car_emp_rates)
            rd.plan_mapping.update(car_plan_map)
            rd.rates.update(car_ren_rates)
            rd.current_rates.update(car_cur_rates)
            if car_eff:
                rd.effective = car_eff
            log.info(
                "Extracted %d carrier renewal Employee Enrollment Detail medical row(s) (eff=%s) from %s",
                len(car_emp_rates), rd.effective, doc.name,
            )

    has_structured_composite = False
    if (doc.text or "").strip():
        emp_rates, plan_map, member_modal_rates = _parse_member_level_renewal(doc.text)
        if emp_rates:
            rd.employee_rates.update(emp_rates)
            rd.plan_mapping.update(plan_map)
            rd.rates.update(member_modal_rates)
            rd.age_banded = True

        comp_ren, comp_cur, comp_map, comp_names = _parse_composite_renewal_blocks(doc.text)
        if comp_names:
            rd.plan_names.update(comp_names)
        if comp_ren:
            rd.rates.update(comp_ren)
            rd.current_rates.update(comp_cur)
            rd.plan_mapping.update(comp_map)
            has_structured_composite = True
            log.info("Extracted %d composite renewal rate(s) and %d current rate(s) across %d plan(s) from %s",
                     len(comp_ren), len(comp_cur), len({p for p, _ in comp_ren}), doc.name)

        if not rd.current_rates:
            tbl_ren, tbl_cur = _parse_tier_current_renewal_tables(doc.text)
            if tbl_cur:
                for k_c, v_c in tbl_cur.items():
                    rd.current_rates.setdefault(k_c, v_c)
                for k_r, v_r in tbl_ren.items():
                    rd.rates.setdefault(k_r, v_r)
                has_structured_composite = True
                log.info(
                    "Extracted %d tabular current rate(s) and %d renewal rate(s) across %d plan(s) from %s",
                    len(tbl_cur), len(tbl_ren), len({p for p, _ in tbl_cur}), doc.name,
                )

    # 0. Deterministic Side-by-Side Renewal Workbook Parser (Section 13 & 19: Cost Analysis / Multi-Plan CURRENT vs RENEWAL)
    if not rd.rates and doc.tables:
        from rules.s19_premiums import parse_side_by_side_renewal_workbook
        sbs = parse_side_by_side_renewal_workbook(doc)
        if sbs["renewal_rates"]:
            rd.rates.update(sbs["renewal_rates"])
            rd.current_rates.update(sbs["current_rates"])
            if sbs["effective"]:
                rd.effective = sbs["effective"]
            if sbs["termination"]:
                rd.termination = sbs["termination"]
            log.info(
                "Extracted %d side-by-side renewal rate(s) (eff=%s, term=%s) from %s",
                len(sbs["renewal_rates"]), rd.effective, rd.termination, doc.name,
            )

    # 1. High-Fidelity Tabular Parsing for structured spreadsheet/CSV renewal rate tables first (0 tokens)
    if not rd.rates and doc.tables:
        for t in doc.tables:
            df = t.df
            for i in range(min(25, len(df))):
                labels = [clean(v) for v in df.iloc[i].tolist()]
                if any(re.search(r"\bage\b|age\s*band", l, re.I) for l in labels):
                    rd.age_banded = True
                tiers = _tier_columns(labels)
                if len(tiers) >= 2:                                    # WIDE: plan | EE | ES | EC | FAM
                    plan_col = next((j for j, l in enumerate(labels) if norm_key(l) in FIELD_ALIASES["plan"]
                                     or "plan" in norm_key(l)), None)
                    if plan_col is None:
                        plan_col = next((j for j in range(len(labels)) if j not in tiers.values()), 0)
                    title = ""
                    for k in range(i - 1, -1, -1):
                        cand = clean(df.iloc[k, 0])
                        if cand:
                            title = cand
                            break
                    for _, row in df.iloc[i + 1:].iterrows():
                        plan = clean(row.iloc[plan_col]) or title
                        if not plan or re.match(r"(sub)?total", plan.lower()):
                            continue
                        for tier, col in tiers.items():
                            amt = to_money(row.iloc[col])
                            if amt is not None and amt > 0:
                                rd.rates[(plan, tier)] = amt
                    break

            hdr = detect_header(df)
            cov_col = hdr.columns.get("coverage") if hdr else None
            if hdr and cov_col is None:
                cov_col = next(
                    (j for j, l in enumerate(hdr.labels) if re.search(r"\b(tier|rate\s*basis|coverage)\b", l or "", re.I)),
                    None,
                )
            if hdr and "plan" in hdr.columns and cov_col is not None:   # LONG layout
                rate_col = next((j for j, l in enumerate(hdr.labels) if norm_key(l) in _RENEW_PREM), None)
                if rate_col is None:
                    # Universal fallback for date-labeled current vs. renewal rate columns
                    # (e.g. "Nov 5, 2026" | "Dec 1, 2026" or "Effective Dec. 1, 2026"):
                    # pick the latest date-labeled column as the renewal rate column.
                    _dated_cols: list[tuple[date, int]] = []
                    for j, l in enumerate(hdr.labels):
                        if re.search(r"\b(change|diff|delta|increase|note)\b", l or "", re.I):
                            continue
                        _clean_d = re.sub(r"^(?:effective|eff\.?|renewal|as\s+of)\s+", "", clean(l), flags=re.I)
                        _dt_val = parse_date(_clean_d)
                        if _dt_val:
                            _dated_cols.append((_dt_val, j))
                    if _dated_cols:
                        _dated_cols.sort(key=lambda x: x[0])
                        _latest_dt, rate_col = _dated_cols[-1]
                        if not rd.effective:
                            rd.effective = _latest_dt
                if rate_col is None:
                    continue
                _benefit_col = next(
                    (j for j, l in enumerate(hdr.labels) if norm_key(l) in ("benefit", "benefittype", "line", "category", "plantype")),
                    None,
                )
                for _, row in body(df, hdr).iterrows():
                    if _benefit_col is not None and _benefit_col < len(row):
                        _bval = clean(row.iloc[_benefit_col]).lower()
                        if _bval and "medical" not in _bval and "health" not in _bval:
                            continue
                    plan = clean(row.iloc[hdr.columns["plan"]])
                    tier = std_coverage(clean(row.iloc[cov_col]))
                    amt = to_money(row.iloc[rate_col])
                    if plan and tier in _TIERS and amt and amt > 0:
                        rd.rates[(plan, tier)] = amt
                        # Also register base plan name before '->' or '→' successor arrow so current census plan matches directly
                        if "→" in plan or "->" in plan:
                            _parts = re.split(r"\s*(?:→|->)\s*", plan, maxsplit=1)
                            _base_p = clean(_parts[0])
                            if _base_p:
                                rd.rates.setdefault((_base_p, tier), amt)
                if rd.rates:
                    break

    from census_config import LLM_FIRST, USE_LLM_FALLBACK
    if not rd.rates and LLM_FIRST and USE_LLM_FALLBACK and (doc.text or "").strip() and not has_structured_composite:
        try:
            log.info("Applying LLM-First semantic extraction for renewal: %s", doc.name)
            from llm_client import extract_renewal_rates
            rates_data = extract_renewal_rates(doc.text)
            for item in rates_data:
                p = clean(item.get("plan"))
                t = std_coverage(clean(item.get("tier")))
                amt = to_money(item.get("rate"))
                if p and t in _TIERS and amt:
                    rd.rates[(p, t)] = amt
            if not rd.effective:
                for item in rates_data:
                    if item.get("effective_date"):
                        eff_cand = parse_date(item["effective_date"])
                        if eff_cand:
                            rd.effective = eff_cand
                            break
            if rd.rates:
                log.info("LLM-First successfully extracted %d renewal rates from %s", len(rd.rates), doc.name)
        except Exception as exc:
            log.warning("LLM-First renewal extraction failed for %s: %s (falling back to table parsers)", doc.name, exc)

    if not rd.rates and (doc.text or "").strip():
        rd.rates = _records_from_renewal_text(doc.text)

    if not rd.rates:
        from census_config import USE_LLM_FALLBACK
        if USE_LLM_FALLBACK and (doc.text or "").strip():
            try:
                from llm_client import extract_renewal_rates
                rates_data = extract_renewal_rates(doc.text)
                for item in rates_data:
                    p = clean(item.get("plan"))
                    t = std_coverage(clean(item.get("tier")))
                    amt = to_money(item.get("rate"))
                    if p and t in _TIERS and amt:
                        rd.rates[(p, t)] = amt
                if not rd.effective:
                    for item in rates_data:
                        if item.get("effective_date"):
                            eff_cand = parse_date(item["effective_date"])
                            if eff_cand:
                                rd.effective = eff_cand
                                break
            except Exception as exc:
                log.warning("LLM renewal extraction failed for %s: %s", doc.name, exc)
    rd.plans = sorted({p for p, _ in rd.rates})
    return rd



def select_renewal(docs: list[RenewalDoc], invoice_end: Optional[date], invoice_start: Optional[date]
                   ) -> tuple[Optional[RenewalDoc], list[str]]:
    findings: list[str] = []
    if not docs:
        return None, ["No renewal document was provided. Renewal Premiums were not populated."]
    ref = invoice_end or invoice_start

    # Check if any document represents the CURRENT plan year (effective <= ref) with renewal > 90 days away.
    # Never discard a valid future renewal (effective > ref) based on its next-year termination date (Section 13).
    from rules.s19_premiums import is_current_year_renewal_over_90_days
    for d in docs:
        if is_current_year_renewal_over_90_days(d.effective, d.termination, ref):
            import datetime
            renewal_date = d.termination + datetime.timedelta(days=1)
            s_str = f"{d.effective:%B %d, %Y}" if d.effective else "current plan year"
            t_str = f"{d.termination:%B %d, %Y}"
            r_str = f"{renewal_date:%B %d, %Y}"
            findings.append(f"Current plan year is {s_str} through {t_str} with a renewal effective date of {r_str}. Renewal premiums are not required as the renewal is more than 90 days away.")
            return None, findings

    future = []
    for d in docs:
        if d.age_banded and not d.rates:
            findings.append(f"{d.path}: age-banded renewal rating could not be mapped; manual review needed.")
            continue
        if not d.rates:
            continue
        if ref and d.effective and d.effective <= ref:
            continue                                   # same/earlier coverage period as the invoice
        if ref and not d.effective:
            findings.append(f"{d.path}: renewal effective date not found; treated as applicable.")
        future.append(d)
    if not future:
        findings.append("No renewal document covering a future coverage period was found. "
                        "Renewal Premiums were not populated.")
        return None, findings
    future.sort(key=lambda d: (d.effective or date.min, d.version_rank, len(d.rates)), reverse=True)
    top = future[0]
    # Multi-entity controlled groups (e.g. 6 Helpside entities renewing on the same effective date):
    # merge all same-effective-date renewal documents so every entity's employee_rates & rates are retained.
    same_eff = [d for d in future if d.effective == top.effective]
    if len(same_eff) > 1:
        merged = RenewalDoc(
            path="; ".join(d.path for d in same_eff),
            effective=top.effective,
            termination=top.termination,
            version_rank=top.version_rank,
            age_banded=any(d.age_banded for d in same_eff),
        )
        for d in same_eff:
            merged.rates.update(d.rates)
            merged.current_rates.update(d.current_rates)
            merged.plan_names.update(d.plan_names)
            merged.employee_rates.update(d.employee_rates)
            merged.plan_mapping.update(d.plan_mapping)
        merged.plans = sorted({p for p, _ in merged.rates})
        return merged, findings
    return top, findings
