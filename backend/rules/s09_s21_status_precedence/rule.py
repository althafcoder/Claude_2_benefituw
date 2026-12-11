"""Deterministic rule engine for Sections 9 & 21.

Governing instructions (single source of truth):
- `9. CENSUS POPULATION, MEDICAL FILTERING, AND STATUS PRECEDENCE.md`
- `21. WP, NE, WO, AND RC STATUS HANDLING.md`

Responsibilities:
1. Detect explicit non-enrollment signals in raw source plan / plan description /
   coverage / waive-reason columns BEFORE placeholder cleanup strips tokens like
   "None" or "No medical enrollment" (fixes NSB Pub 29 WO->EE cascade).
2. Enforce strict §9.3 / §21 blank-coverage precedence: never fabricate `WO` solely
   from demographic fields (hire date / employee ID / worker category) or from
   statutory/non-medical-only rows without explicit waiver evidence (fixes Inspired
   Beauty & Buffalo Society false-WO defects).
3. Synchronize linked medical dependents' coverage tier to the subscriber's validated
   family tier so dependent rows never carry stale/contradictory tiers (fixes Buffalo
   Society ES/EF/EC dependent mismatches).
4. Enforce §21.1-21.3 invariants on comparison & workbook output (blank plan, blank
   current/renewal premiums, no false "Not On Invoice" for WO/NE/RC/blank-status rows;
   SBU Waived = 'Y' only for confirmed WO/waived).
"""
from __future__ import annotations

import re
from typing import Any

ACTIVE_TIER_CODES: frozenset[str] = frozenset({"EE", "ES", "EC", "EF", "FAM"})
NON_ENROLLED_CODES: frozenset[str] = frozenset({"WO", "WP", "NE", "RC"})

_ACTIVE_COV_PATTERNS = re.compile(
    r"^(ee|es|ec|ef|fam|family|single|couple|emp(?:loyee)?(?:\s*\+\s*(?:spouse|child(?:ren)?|dep(?:endent)?s?|family)|\s+only)?|enrolled|active|yes|y|true)$",
    re.I,
)

_WP_PATTERNS = re.compile(
    r"\b(waiting\s*period|within\s+waiting|awaiting\s+eligib\w*|probation(?:ary)?|not\s+yet\s+eligib\w*)\b|^wp$",
    re.I,
)
_NE_PATTERNS = re.compile(
    r"\b(not\s+eligib\w*|ineligib\w*)\b|^ne$",
    re.I,
)
_RC_PATTERNS = re.compile(
    r"\b(refus(?:ed|al)(?:\s+coverage)?)\b|^rc$",
    re.I,
)
_WO_PLAN_PATTERNS = re.compile(
    r"\b(no\s+medical(?:\s+(?:enrollment|coverage|plan|insurance))?"
    r"|not\s+enrolled(?:\s+in\s+medical)?"
    r"|waiv(?:ed|er|ing)(?:\s+(?:medical|coverage|other))?"
    r"|opt(?:ed)?[\s\-]+out"
    r"|declin(?:ed|ing)(?:\s+(?:medical|coverage))?"
    r"|no\s+(?:coverage|plan|election|benefit)"
    r"|other\s+coverage"
    r"|spous(?:e|al)\s+coverage"
    r"|covered\s+elsewhere)\b"
    r"|^(?:wo|waive|waived|waiver|none|n/?a|declined|decline|opt[\s\-]?out)$",
    re.I,
)

# Exact tokens that indicate "no medical plan" rather than a real carrier plan name.
_PLACEHOLDER_NON_PLAN_TOKENS: frozenset[str] = frozenset({
    "none", "n/a", "na", "null", "nan", "0", "0.0", "-", "--",
    "waived", "waive", "waiver", "opt out", "opted out", "declined", "decline",
    "not enrolled", "no medical enrollment", "no medical coverage", "no medical",
    "no coverage", "no plan", "not eligible", "ineligible", "waiting period",
    "refused", "refused coverage", "cost", "other coverage",
})


def _s(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "nat") else s


def is_non_enrollment_plan_text(text: Any) -> bool:
    """Return True if a Plan / Plan Description string actually expresses non-enrollment
    (e.g. 'No medical enrollment', 'None', 'Waived', 'Declined', 'Not Eligible') rather
    than a real medical plan name.
    """
    s = _s(text)
    if not s:
        return False
    low = s.lower()
    if low in _PLACEHOLDER_NON_PLAN_TOKENS:
        return True
    return bool(
        _WO_PLAN_PATTERNS.search(s)
        or _WP_PATTERNS.search(s)
        or _NE_PATTERNS.search(s)
        or _RC_PATTERNS.search(s)
    )


def detect_explicit_non_enrollment(
    *,
    raw_plan: Any = "",
    plan_desc: Any = "",
    cov_raw: Any = "",
    waive_reason: Any = "",
    raw_row: dict[Any, Any] | None = None,
    headers: list[str] | None = None,
) -> tuple[str, str]:
    """Detect explicit non-enrollment status (`WO` / `WP` / `NE` / `RC`) from raw source fields.

    Must be evaluated BEFORE placeholder values such as `"None"` or `"No medical enrollment"`
    are cleared from `plan`. Never overrides an explicit active medical tier in `cov_raw`.

    Returns `(status_code, evidence_reason)`, or `("", "")` if no explicit non-enrollment exists.
    """
    cov_s = _s(cov_raw)
    if cov_s and _ACTIVE_COV_PATTERNS.match(cov_s):
        return "", ""

    # Gather candidate strings in priority order: cov_raw, waive_reason, plan_desc, raw_plan,
    # plus any Plan ID / Plan Description cells present on the raw source row.
    candidates: list[tuple[str, str]] = []
    if cov_s:
        candidates.append(("coverage", cov_s))
    wr_s = _s(waive_reason)
    if wr_s:
        candidates.append(("waive_reason", wr_s))
    pd_s = _s(plan_desc)
    if pd_s:
        candidates.append(("plan_desc", pd_s))
    rp_s = _s(raw_plan)
    if rp_s:
        candidates.append(("plan", rp_s))

    if raw_row and headers:
        for idx, hdr in enumerate(headers):
            h_low = _s(hdr).lower()
            if any(k in h_low for k in ("plan desc", "plan id", "plan name", "medical plan", "waive", "decline", "medical status")):
                val = _s(raw_row.get(idx))
                if val and val not in (rp_s, pd_s, wr_s, cov_s):
                    candidates.append((h_low, val))

    # Check WP, NE, RC first (more specific than generic WO), then WO.
    for label, txt in candidates:
        if _WP_PATTERNS.search(txt):
            return "WP", f"Explicit WP in source {label}: '{txt}'"
    for label, txt in candidates:
        if _NE_PATTERNS.search(txt):
            return "NE", f"Explicit NE in source {label}: '{txt}'"
    for label, txt in candidates:
        if _RC_PATTERNS.search(txt):
            return "RC", f"Explicit RC in source {label}: '{txt}'"
    for label, txt in candidates:
        # Plain "none"/"n/a" in a plan column is only strong WO evidence when cov_raw is blank
        # (e.g. Flagler Tavern: Plan Type=blank, Plan ID=None, Plan Description='No medical enrollment').
        if txt.lower() in ("none", "n/a", "na"):
            if not cov_s and label in ("plan", "plan_desc", "plan id", "plan description", "medical plan"):
                return "WO", f"Explicit non-enrollment in source {label}: '{txt}'"
            continue
        if _WO_PLAN_PATTERNS.search(txt):
            return "WO", f"Explicit non-enrollment in source {label}: '{txt}'"

    return "", ""


def resolve_blank_coverage_status(
    *,
    current_coverage: str = "",
    cov_raw: str = "",
    has_waiver_evidence: bool = False,
    explicit_non_enrolled: str = "",
    is_wp: bool = False,
    roster_authoritative: bool = False,
    on_benefit_roster: bool = False,
    has_active_plan: bool = False,
    is_billed_on_invoice: bool = False,
    has_medical_roster: bool = False,
    derived_active_tier: str = "EE",
) -> tuple[str, str]:
    """Deterministic §9.3 / §21 resolution for an employee whose coverage is unset.

    Precedence:
    1. Existing explicit status (`WO`/`WP`/`NE`/`RC` or active tier) -> preserve.
    2. Explicit non-enrollment signal from source fields -> assign exact code (`WO`/`WP`/`NE`/`RC`).
    3. Verified waiting period (`is_wp`) -> `WP`.
    4. Authoritative benefit roster absence (no waiver) -> `NE`.
    5. Confirmed waiver evidence -> `WO`.
    6. Active enrollment evidence (`cov_raw` active, real medical plan, or billed on invoice)
       -> `derived_active_tier`.
    7. Plain demographic census (`not has_medical_roster`) -> `derived_active_tier`.
    8. Mixed/medical roster where THIS employee has blank coverage, no plan, no waiver,
       and is NOT billed -> leave blank `""` (never fabricate `WO` or `EE`).
    """
    cur = _s(current_coverage).upper()
    if cur in NON_ENROLLED_CODES or cur in ACTIVE_TIER_CODES:
        return cur, "preserved"

    exp = _s(explicit_non_enrolled).upper()
    if exp in NON_ENROLLED_CODES:
        return exp, "explicit_non_enrollment"

    if is_wp:
        return "WP", "verified_waiting_period"

    if roster_authoritative and not on_benefit_roster and not has_waiver_evidence:
        return "NE", "absent_from_authoritative_roster"

    if has_waiver_evidence:
        return "WO", "explicit_waiver_evidence"

    cov_raw_s = _s(cov_raw)
    if (
        (cov_raw_s and _ACTIVE_COV_PATTERNS.match(cov_raw_s))
        or has_active_plan
        or is_billed_on_invoice
    ):
        return derived_active_tier, "active_evidence"

    if not has_medical_roster:
        return derived_active_tier, "demographic_census_default"

    # §1 & §21: never fabricate WO or EE when source medical coverage is blank and unconfirmed.
    return "", "coverage_not_provided"


def sync_dependent_coverage_tiers(emp: Any) -> None:
    """Synchronize every linked medical dependent's coverage tier to the subscriber's validated tier.

    Fixes stale dependent tiers (e.g. dependent carrying `EF` under an `ES` subscriber, or `EC`
    under an `EF` subscriber) so all household rows share the subscriber's authoritative tier.
    """
    sub_cov = _s(getattr(emp, "coverage", "")).upper()
    if not sub_cov:
        return
    for dep in (getattr(emp, "dependents", None) or []):
        if sub_cov in ACTIVE_TIER_CODES:
            dep.coverage = sub_cov
        elif not _s(getattr(dep, "coverage", "")):
            dep.coverage = sub_cov


def resolve_dependent_display_coverage(dep_cov: Any, sub_cov: Any) -> str:
    """Return the authoritative coverage code to display on a dependent workbook row.

    When the subscriber has a validated active tier (`EE`/`ES`/`EC`/`EF`/`FAM`), always prefer
    the subscriber's tier over any stale value cached on the dependent object.
    """
    sub = _s(sub_cov).upper()
    if sub in ACTIVE_TIER_CODES:
        return sub
    dep = _s(dep_cov).upper()
    return dep or sub


def enforce_non_enrolled_workbook_fields(
    *,
    coverage: Any,
    plan: Any,
    premium: Any,
    renewal_premium: Any,
    allow_wp_elected_plan: bool = True,
) -> tuple[str | None, float | None, float | None]:
    """Enforce §21.1-21.3 workbook cell invariants for non-enrolled and blank-status rows.

    - `WO` / `NE` / `RC` / blank (`""`): plan, current premium, and renewal premium MUST be None.
    - `WP`: preserve source-supported elected plan (if not placeholder), current premium MUST be None,
      renewal premium kept ONLY when an elected plan exists.
    - Active tiers: pass through unchanged (cleaning placeholder non-plan text).
    """
    cov = _s(coverage).upper()
    plan_s = _s(plan)
    clean_plan: str | None = None if (not plan_s or is_non_enrollment_plan_text(plan_s)) else plan_s

    if cov in ("WO", "NE", "RC", ""):
        return None, None, None
    if cov == "WP":
        wp_plan = clean_plan if allow_wp_elected_plan else None
        wp_ren = renewal_premium if wp_plan else None
        return wp_plan, None, wp_ren
    return clean_plan, premium, renewal_premium


def is_sbu_waived(emp: Any) -> bool:
    """Section 24.1 + Section 21 SBU `Waived*` column rule for employee rows.

    Returns True (`"Y"`) ONLY for confirmed `WO` / explicit waived-medical employees.
    Returns False (`"N"`) for active employees, `WP`, `NE`, `RC`, and blank/unconfirmed status.
    """
    cov = _s(getattr(emp, "coverage", "")).upper()
    if cov == "WO":
        return True
    if cov in ACTIVE_TIER_CODES or cov in ("WP", "NE", "RC"):
        return False
    # Blank coverage: only mark waived if there is explicit waiver evidence (not statutory-only).
    cov_raw_l = _s(getattr(emp, "cov_raw", "")).lower()
    if "waiv" in cov_raw_l:
        return True
    waive_rsn = _s(getattr(emp, "waive_reason", "")).lower()
    if waive_rsn and "non-medical benefits only" not in waive_rsn:
        if any(k in waive_rsn for k in ("waiv", "opt out", "opt-out", "declin")):
            return True
    return False


def _norm_first_last(first: Any, last: Any) -> tuple[str, str]:
    f = re.sub(r"[^a-z0-9\s]", " ", _s(first).lower()).strip()
    f_tok = f.split()[0] if f else ""
    l = re.sub(r"[^a-z0-9]", "", _s(last).lower())
    return f_tok, l


def _employee_richness(emp: Any) -> tuple[int, int, int, int, int]:
    """Rank two duplicate employee records so the richest authoritative record is kept."""
    has_dob = 1 if getattr(emp, "dob", None) else 0
    has_zip = 1 if _s(getattr(emp, "zip", "")) else 0
    has_plan = 1 if (_s(getattr(emp, "plan", "")) and not is_non_enrollment_plan_text(getattr(emp, "plan", ""))) else 0
    has_cov = 1 if _s(getattr(emp, "coverage", "")) else 0
    has_gender = 1 if _s(getattr(emp, "gender", "")) else 0
    return (has_dob, has_zip, has_plan, has_cov, has_gender)


def deduplicate_employees_by_name_dob(employees: list[Any], people: list[Any] | None = None) -> int:
    """Deterministically merge cross-file duplicate employee records sharing normalized
    `(first_token, last_norm)` when DOB matches OR one record has blank DOB.

    Preserves intentional same-file duplicate rows (`is_duplicate=True`). Mutates `employees`
    (and `people` if provided) in place and returns the number of duplicate records merged.
    """
    if not employees or len(employees) < 2:
        return 0
    kept: list[Any] = []
    removed_ids: set[int] = set()
    by_key: dict[tuple[str, str], list[Any]] = {}
    merged_count = 0

    for emp in employees:
        if getattr(emp, "is_duplicate", False):
            kept.append(emp)
            continue
        key = _norm_first_last(getattr(emp, "first", ""), getattr(emp, "last", ""))
        if not key[0] or not key[1]:
            kept.append(emp)
            continue
        emp_dob = getattr(emp, "dob", None)
        match = None
        for cand in by_key.get(key, []):
            c_dob = getattr(cand, "dob", None)
            if c_dob == emp_dob or c_dob is None or emp_dob is None:
                match = cand
                break
        if match is None:
            kept.append(emp)
            by_key.setdefault(key, []).append(emp)
            continue

        # Decide winner (richer record) vs loser (merged into winner)
        if _employee_richness(emp) > _employee_richness(match):
            winner, loser = emp, match
            idx_m = kept.index(match)
            kept[idx_m] = winner
            by_key[key][by_key[key].index(match)] = winner
        else:
            winner, loser = match, emp

        # Copy any missing non-empty attributes from loser onto winner
        for attr in (
            "dob", "zip", "gender", "coverage", "plan", "premium", "cobra",
            "hire_date", "effective_date", "salary", "sub_id", "job_title",
            "worker_category", "eligibility_class", "position_status", "waive_reason",
            "preferred_first", "middle_name",
        ):
            if not getattr(winner, attr, None) and getattr(loser, attr, None):
                setattr(winner, attr, getattr(loser, attr))
        # Merge email/phone in raw_data
        w_rd = getattr(winner, "raw_data", None)
        l_rd = getattr(loser, "raw_data", None)
        if isinstance(w_rd, dict) and isinstance(l_rd, dict):
            for rk in ("email", "phone"):
                if not w_rd.get(rk) and l_rd.get(rk):
                    w_rd[rk] = l_rd[rk]
        # Merge dependents
        w_deps = getattr(winner, "dependents", None)
        l_deps = getattr(loser, "dependents", None)
        if isinstance(w_deps, list) and isinstance(l_deps, list):
            for d in l_deps:
                if d not in w_deps:
                    d.employee = winner
                    w_deps.append(d)
        removed_ids.add(id(loser))
        merged_count += 1

    if merged_count:
        employees[:] = kept
        if people is not None:
            people[:] = [p for p in people if id(p) not in removed_ids]
    return merged_count


_PT_SHEET_OR_CRITERIA_RE = re.compile(
    r"part[\s\-_]*time|not\s+ben(?:efits?)?\s+elig",
    re.I,
)
_EMAIL_NEWHIRE_HINT_RE = re.compile(
    r"\b(new\s*hire|newly\s*hired|recently\s*hired|just\s*hired|added\s+employee|start\s*date)\b",
    re.I,
)


def _collect_doc_employee_names(doc: Any) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Return `(ft_names, pt_names)` of normalized `(first_token, last_norm)` pairs from a spreadsheet doc."""
    from classifier import body, detect_header
    from utils import split_full_name

    ft_names: set[tuple[str, str]] = set()
    pt_names: set[tuple[str, str]] = set()
    for tbl in (getattr(doc, "tables", None) or []):
        df = getattr(tbl, "df", None)
        if df is None or getattr(df, "empty", True):
            continue
        hdr = detect_header(df)
        if not hdr:
            continue
        cols = hdr.columns
        if not any(k in cols for k in ("full_name", "first_name", "last_name")):
            continue
        sheet_is_pt = bool(_PT_SHEET_OR_CRITERIA_RE.search(str(getattr(tbl, "name", "") or "")))
        sel_col = next(
            (idx for idx, lab in enumerate(hdr.labels) if "selectioncriteria" in re.sub(r"[^a-z0-9]", "", _s(lab).lower())),
            None,
        )
        wc_col = cols.get("worker_category") or cols.get("employment_type") or cols.get("status")
        bdf = body(df, hdr)
        for _, row in bdf.iterrows():
            fn, ln = "", ""
            if "first_name" in cols and "last_name" in cols:
                fn = _s(row.iloc[cols["first_name"]]) if cols["first_name"] < len(row) else ""
                ln = _s(row.iloc[cols["last_name"]]) if cols["last_name"] < len(row) else ""
            elif "full_name" in cols:
                raw_n = _s(row.iloc[cols["full_name"]]) if cols["full_name"] < len(row) else ""
                if raw_n:
                    fn, ln = split_full_name(raw_n)
            key = _norm_first_last(fn, ln)
            if not key[0] or not key[1]:
                continue
            row_is_pt = sheet_is_pt
            if not row_is_pt and sel_col is not None and sel_col < len(row):
                if _PT_SHEET_OR_CRITERIA_RE.search(_s(row.iloc[sel_col])):
                    row_is_pt = True
            if not row_is_pt and wc_col is not None and wc_col < len(row):
                wc_v = _s(row.iloc[wc_col]).upper()
                if wc_v in ("PT", "PART TIME", "PART-TIME") or _PT_SHEET_OR_CRITERIA_RE.search(wc_v):
                    row_is_pt = True
            if row_is_pt:
                pt_names.add(key)
            else:
                ft_names.add(key)
    return ft_names, pt_names


def filter_absent_from_authoritative_ft_pt_roster(
    census: Any,
    docs: list[Any],
    invoice_records: list[Any] | None = None,
) -> list[str]:
    """Section 9.1 Authoritative Active FT/PT Roster filter (works for both deterministic & Agent-Python-First builds).

    When a submission contains 2+ spreadsheet census files and one of them explicitly enumerates
    BOTH active full-time (>=5) and active part-time/non-benefits-eligible (>=5) employees covering
    >=50% of the workforce, that file is the authoritative active-employee roster. Any employee
    present only in another spreadsheet (absent from both FT and PT rosters), NOT actively billed
    on the selected medical invoice, and NOT mentioned as an email-added new hire is excluded as
    terminated/inactive (`EXCLUDE_TERMINATED`).
    """
    employees = getattr(census, "employees", None) or []
    if len(employees) < 5 or not docs:
        return []

    excel_docs = [
        d for d in docs
        if getattr(d, "tables", None) and str(getattr(d, "ext", "") or "").lower() in (".xlsx", ".xlsm", ".xls", ".ods", ".csv")
    ]
    if len(excel_docs) < 2:
        return []

    # Identify authoritative FT/PT roster file(s) directly from the uploaded spreadsheets
    auth_names: set[tuple[str, str]] = set()
    auth_doc_names: list[str] = []
    other_excel_names: set[tuple[str, str]] = set()
    doc_name_sets: list[tuple[Any, set[tuple[str, str]], set[tuple[str, str]]]] = []

    all_emps_incl_pt = list(employees) + [
        ex for ex in (getattr(census, "excluded_employees", None) or [])
        if ex not in employees
    ]
    total_workforce = max(len(all_emps_incl_pt), 1)

    for d in excel_docs:
        ft_n, pt_n = _collect_doc_employee_names(d)
        doc_name_sets.append((d, ft_n, pt_n))
        combined = ft_n | pt_n
        if len(ft_n) >= 5 and len(pt_n) >= 5 and len(combined) >= total_workforce * 0.50:
            auth_names |= combined
            auth_doc_names.append(getattr(d, "name", "authoritative_roster"))

    if not auth_names:
        return []

    for d, ft_n, pt_n in doc_name_sets:
        if getattr(d, "name", "") not in auth_doc_names:
            other_excel_names |= (ft_n | pt_n)

    # Collect active invoice subscriber keys (only records with positive billed premium or explicit invoice presence)
    inv_keys: set[tuple[str, str]] = set()
    for r in (invoice_records or []):
        k = _norm_first_last(getattr(r, "first", ""), getattr(r, "last", ""))
        if k[0] and k[1]:
            inv_keys.add(k)

    # Collect email text to guard against stripping email-added new hires
    email_text = "\n".join(
        str(getattr(d, "text", "") or "").lower()
        for d in docs
        if "email" in str(getattr(d, "name", "") or "").lower() or str(getattr(d, "ext", "") or "").lower() in (".txt", ".msg", ".eml")
    )

    to_remove_ids: set[int] = set()
    removed_names: list[str] = []
    for e in list(employees):
        if getattr(e, "invoice_only", False) or str(getattr(e, "disposition", "") or "").startswith("EXCLUDE_"):
            continue
        ek = _norm_first_last(getattr(e, "first", ""), getattr(e, "last", ""))
        if not ek[0] or not ek[1]:
            continue
        if ek in auth_names:
            continue
        # Only exclude if present in a secondary spreadsheet (not exclusively added from an email/new-hire note)
        if other_excel_names and ek not in other_excel_names:
            continue
        # Never exclude an employee actively billed on the selected medical invoice
        if ek in inv_keys:
            continue
        # Guard against email-added new hires
        if email_text and ek[1] in email_text and ek[0] in email_text and _EMAIL_NEWHIRE_HINT_RE.search(email_text):
            continue

        e.disposition = "EXCLUDE_TERMINATED"
        e.eligibility_status = "EXCLUDE_TERMINATED"
        excl_list = getattr(census, "excluded_employees", None)
        if isinstance(excl_list, list) and e not in excl_list:
            excl_list.append(e)
        to_remove_ids.add(id(e))
        for dep in list(getattr(e, "dependents", None) or []):
            to_remove_ids.add(id(dep))
        removed_names.append(getattr(e, "display", f"{getattr(e, 'first', '')} {getattr(e, 'last', '')}".strip()))

    if to_remove_ids:
        if hasattr(census, "people") and isinstance(census.people, list):
            census.people = [p for p in census.people if id(p) not in to_remove_ids]
        if not isinstance(getattr(type(census), "employees", None), property):
            census.employees = [e for e in census.employees if id(e) not in to_remove_ids]
    return removed_names


_NON_PERSON_LEGEND_RE = re.compile(
    r"\b(signifies|affordable\s+care\s+act|able\s+care\s+act|indemnity|"
    r"footnote|legend|grand\s+total|total\s+employees|continued\s+on\s+next)\b",
    re.I,
)


def is_non_person_legend_name(first: Any, last: Any) -> bool:
    """Guard 2: Return True if a parsed name is obvious non-person PDF legend/footnote text
    or a single-character fragment (e.g. 'y', 'able Care Act', 'Signifies Indemnity').
    """
    f = _s(first)
    l = _s(last)
    full = f"{f} {l}".strip()
    if not full:
        return True
    alpha_only = re.sub(r"[^A-Za-z]", "", full)
    if len(alpha_only) <= 1:
        return True
    if _NON_PERSON_LEGEND_RE.search(full):
        return True
    return False


def should_block_sparse_pdf_new_employee(
    person: Any,
    *,
    source_ext: str = "",
    has_spreadsheet_employees: bool = False,
) -> bool:
    """Guard 1 + Guard 2: Decide whether an UNMATCHED candidate employee row should be blocked
    from creating a brand-new employee record.

    - Always blocks obvious non-person legend/single-letter rows (Guard 2).
    - When structured spreadsheet census file(s) (.xlsx/.xlsm/.xls/.csv) have already populated
      canonical employees, blocks unmatched secondary PDF rows that lack BOTH DOB and Gender
      (or have missing/1-char name fragments with blank DOB), preventing fractured pdfplumber
      PDF tables (e.g. Insperity Schedule A) from inflating census headcount (Guard 1).
    - Never blocks PDF-only census submissions, matched PDF enrichment rows, or valid PDF rows
      carrying complete demographics.
    """
    first = getattr(person, "first", "")
    last = getattr(person, "last", "")
    if is_non_person_legend_name(first, last):
        return True

    if source_ext.lower() != ".pdf" or not has_spreadsheet_employees:
        return False

    dob = getattr(person, "dob", None)
    gender = _s(getattr(person, "gender", ""))
    if not dob and not gender:
        return True

    f_alpha = re.sub(r"[^A-Za-z]", "", _s(first))
    l_alpha = re.sub(r"[^A-Za-z]", "", _s(last))
    if not dob and (not f_alpha or len(l_alpha) <= 1):
        return True

    return False


_STRICT_NON_MEDICAL_PLAN_RE = re.compile(
    r"\b(health\s*fsa|medical\s*fsa|limited\s*purpose\s*fsa|dependent\s*care\s*fsa|"
    r"flexible\s*spending|fsa|commuter\s*benefits?|adoption\s*assistance|"
    r"educational\s*(?:reimbursement|assistance)|tuition\s*reimbursement|"
    r"dental|vision|vsp|basic\s*life|voluntary\s*life|ad&?d|"
    r"short\s*term\s*disability|long\s*term\s*disability|eap|employee\s*assistance)\b",
    re.I,
)
_MEDICAL_PLAN_GUARD_RE = re.compile(
    r"\b(ppo|hmo|epo|pos|hdhp|choice\s*plus|blue\s*care|blue\s*options|oamc|oap|oaepo|kaiser|medical)\b",
    re.I,
)


def is_strict_non_medical_plan(plan: Any) -> bool:
    """Return True if a plan name is strictly non-medical (e.g. Health FSA, Dental, Vision,
    Commuter Benefit, Adoption Assistance) and NOT a medical plan."""
    p = _s(plan)
    if not p:
        return False
    if _MEDICAL_PLAN_GUARD_RE.search(p) and "fsa" not in p.lower():
        return False
    return bool(_STRICT_NON_MEDICAL_PLAN_RE.search(p))


def reconcile_wide_dependents_and_non_medical_plans(
    census: Any,
    docs: list[Any],
    invoice_records: list[Any] | None = None,
) -> dict[str, int]:
    """Deterministic post-build safeguard for Agent-Python-First and wide-format BERs:

    1. Strip strictly non-medical plans (`Health FSA`, `Commuter Benefit`, `Adoption Assistance`,
       `Educational Reimbursement`, etc.) from employee elections and invoice records so non-medical
       accounts never inflate Enrolled Employees or create bogus SBC/Summary plan tables.
    2. Exclude non-enrolled `Seasonal` employees (not actively billed on medical invoice) when a
       spreadsheet census explicitly classifies them as `Seasonal` (Section 9.1).
    3. Backfill missing horizontal multi-slot dependents (slots 2..N in wide-format BERs such as
       Insperity Benefit Enrollment Reports) onto already-enrolled family-tier subscribers (`ES`,
       `EC`, `EF`, `FAM`) whenever Agent-Python-First only extracted slot 1.
    """
    stats = {"non_med_cleared": 0, "inv_non_med_removed": 0, "seasonal_excluded": 0, "wide_deps_added": 0}
    employees = getattr(census, "employees", None) or []
    if not employees:
        return stats

    # 1. Clean strictly non-medical plans and metadata footer rows from invoice_records
    if isinstance(invoice_records, list) and invoice_records:
        orig_len = len(invoice_records)
        invoice_records[:] = [
            r for r in invoice_records
            if not is_strict_non_medical_plan(getattr(r, "plan", "") or getattr(r, "raw_plan", ""))
            and not re.search(
                r"\bclient\s*id\s*[-:#]",
                f"{getattr(r, 'raw_name', '')} {getattr(r, 'first', '')} {getattr(r, 'last', '')}",
                re.I,
            )
        ]
        stats["inv_non_med_removed"] = orig_len - len(invoice_records)

    # Active medical invoice subscriber keys (after stripping non-medical lines)
    inv_keys: set[tuple[str, str]] = set()
    for r in (invoice_records or []):
        k = _norm_first_last(getattr(r, "first", ""), getattr(r, "last", ""))
        if k[0] and k[1]:
            inv_keys.add(k)

    # 1B. Clean strictly non-medical plans from census employees
    for e in employees:
        if is_strict_non_medical_plan(getattr(e, "plan", "")):
            e.plan = ""
            if _s(getattr(e, "coverage", "")).upper() in ACTIVE_TIER_CODES:
                e.coverage = ""
            e.premium = None
            stats["non_med_cleared"] += 1

    # 2. Exclude non-enrolled Seasonal employees (not on active medical invoice)
    seasonal_keys: set[tuple[str, str]] = set()
    from classifier import body, detect_header
    from utils import split_full_name

    for d in (docs or []):
        if str(getattr(d, "ext", "") or "").lower() not in (".xlsx", ".xlsm", ".xls", ".ods", ".csv"):
            continue
        for tbl in (getattr(d, "tables", None) or []):
            df = getattr(tbl, "df", None)
            if df is None or getattr(df, "empty", True):
                continue
            hdr = detect_header(df)
            if not hdr:
                continue
            cols = hdr.columns
            wc_col = cols.get("worker_category") or cols.get("employment_type")
            if wc_col is None or not any(k in cols for k in ("full_name", "first_name", "last_name")):
                continue
            bdf = body(df, hdr)
            for _, row in bdf.iterrows():
                wc_v = _s(row.iloc[wc_col]).lower() if wc_col < len(row) else ""
                if "seasonal" not in wc_v:
                    continue
                if "first_name" in cols and "last_name" in cols:
                    fn = _s(row.iloc[cols["first_name"]]) if cols["first_name"] < len(row) else ""
                    ln = _s(row.iloc[cols["last_name"]]) if cols["last_name"] < len(row) else ""
                else:
                    raw_n = _s(row.iloc[cols["full_name"]]) if cols["full_name"] < len(row) else ""
                    fn, ln = split_full_name(raw_n) if raw_n else ("", "")
                k = _norm_first_last(fn, ln)
                if k[0] and k[1]:
                    seasonal_keys.add(k)

    if seasonal_keys:
        to_rm: set[int] = set()
        for e in list(employees):
            if getattr(e, "invoice_only", False) or str(getattr(e, "disposition", "") or "").startswith("EXCLUDE_"):
                continue
            ek = _norm_first_last(getattr(e, "first", ""), getattr(e, "last", ""))
            if ek in seasonal_keys and ek not in inv_keys and _s(getattr(e, "coverage", "")).upper() not in ACTIVE_TIER_CODES:
                e.disposition = "EXCLUDE_PART_TIME"
                e.eligibility_status = "EXCLUDE_PART_TIME"
                excl = getattr(census, "excluded_employees", None)
                if isinstance(excl, list) and e not in excl:
                    excl.append(e)
                to_rm.add(id(e))
                for dep in list(getattr(e, "dependents", None) or []):
                    to_rm.add(id(dep))
                stats["seasonal_excluded"] += 1
        if to_rm:
            if hasattr(census, "people") and isinstance(census.people, list):
                census.people = [p for p in census.people if id(p) not in to_rm]
            if not isinstance(getattr(type(census), "employees", None), property):
                census.employees = [e for e in census.employees if id(e) not in to_rm]
            employees = getattr(census, "employees", None) or []

    # 3. Backfill missing horizontal multi-slot wide dependents (slots 2..N) from wide-format BER/census sheets
    wide_docs = []
    for d in (docs or []):
        if str(getattr(d, "ext", "") or "").lower() not in (".xlsx", ".xlsm", ".xls", ".ods", ".csv"):
            continue
        has_multi_wide = any(
            len(getattr(detect_header(t.df), "wide_deps", None) or {}) >= 2
            for t in (getattr(d, "tables", None) or [])
            if getattr(t, "df", None) is not None and not getattr(t.df, "empty", True) and detect_header(t.df)
        )
        if has_multi_wide:
            wide_docs.append(d)

    if wide_docs and employees:
        from census_builder import build_census
        det_census, _ = build_census(wide_docs)
        det_by_key: dict[tuple[str, str], Any] = {}
        for de in (getattr(det_census, "employees", None) or []):
            if not getattr(de, "dependents", None):
                continue
            dk = _norm_first_last(getattr(de, "first", ""), getattr(de, "last", ""))
            if dk[0] and dk[1]:
                det_by_key[dk] = de

        for emp in employees:
            cov = _s(getattr(emp, "coverage", "")).upper()
            if cov not in ("ES", "EC", "EF", "FAM") and not getattr(emp, "dependents", None):
                continue
            ek = _norm_first_last(getattr(emp, "first", ""), getattr(emp, "last", ""))
            det_emp = det_by_key.get(ek)
            if not det_emp:
                continue
            existing_deps = list(getattr(emp, "dependents", None) or [])
            existing_keys = {
                _norm_first_last(getattr(d, "first", ""), getattr(d, "last", ""))
                for d in existing_deps
            }
            existing_dobs = {
                (getattr(d, "dob", None), _s(getattr(d, "role", "")).upper())
                for d in existing_deps
                if getattr(d, "dob", None) is not None
            }
            added_for_emp = []
            for det_dep in (getattr(det_emp, "dependents", None) or []):
                dk = _norm_first_last(getattr(det_dep, "first", ""), getattr(det_dep, "last", ""))
                d_dob = getattr(det_dep, "dob", None)
                d_role = _s(getattr(det_dep, "role", "")).upper()
                if dk in existing_keys:
                    # Sync explicit Domestic Partner (DP) role from wide-format BER onto existing
                    # Agent-Python-First dependent if it was previously defaulted to CH/SP.
                    if d_role == "DP":
                        for ed in existing_deps:
                            if _norm_first_last(getattr(ed, "first", ""), getattr(ed, "last", "")) == dk:
                                if _s(getattr(ed, "role", "")).upper() != "DP":
                                    ed.role = "DP"
                                    if getattr(det_dep, "rel_raw", ""):
                                        ed.rel_raw = det_dep.rel_raw
                                    stats["dp_roles_synced"] = stats.get("dp_roles_synced", 0) + 1
                                break
                    continue
                if d_dob is not None and any(
                    getattr(ed, "dob", None) == d_dob
                    and _norm_first_last(getattr(ed, "first", ""), getattr(ed, "last", ""))[0][:3] == dk[0][:3]
                    for ed in existing_deps
                ):
                    if d_role == "DP":
                        for ed in existing_deps:
                            if (
                                getattr(ed, "dob", None) == d_dob
                                and _norm_first_last(getattr(ed, "first", ""), getattr(ed, "last", ""))[0][:3] == dk[0][:3]
                                and _s(getattr(ed, "role", "")).upper() != "DP"
                            ):
                                ed.role = "DP"
                                if getattr(det_dep, "rel_raw", ""):
                                    ed.rel_raw = det_dep.rel_raw
                                stats["dp_roles_synced"] = stats.get("dp_roles_synced", 0) + 1
                                break
                    continue
                det_dep.employee = emp
                det_dep.coverage = cov or getattr(det_dep, "coverage", "")
                det_dep.plan = getattr(emp, "plan", "") or getattr(det_dep, "plan", "")
                if not _s(getattr(det_dep, "zip", "")) and _s(getattr(emp, "zip", "")):
                    det_dep.zip = emp.zip
                emp.dependents.append(det_dep)
                existing_deps.append(det_dep)
                existing_keys.add(dk)
                if d_dob is not None:
                    existing_dobs.add((d_dob, d_role))
                added_for_emp.append(det_dep)
                stats["wide_deps_added"] += 1

            if added_for_emp and hasattr(census, "people") and isinstance(census.people, list):
                # Insert right after the employee's last existing dependent (or right after the employee)
                anchor_ids = {id(emp)} | {id(d) for d in existing_deps if d not in added_for_emp}
                insert_at = len(census.people)
                for idx_p in range(len(census.people) - 1, -1, -1):
                    if id(census.people[idx_p]) in anchor_ids:
                        insert_at = idx_p + 1
                        break
                for offset, nd in enumerate(added_for_emp):
                    census.people.insert(insert_at + offset, nd)

    # 4. Live + Offline parity: resolve blank-coverage WO from multi-benefit BER ancillary-only
    #    elections and legend-verified PEO Schedule A 'W' rows, while flagging Full-Time vs
    #    Schedule A 'I' (Seasonal/Ineligible) conflicts without coercing them to WO.
    #    This ensures Agent-Python-First live builds get identical waiver & conflict handling
    #    to deterministic offline builds (even when refine_non_enrolled_statuses was skipped).
    blank_active_emps = [
        e for e in employees
        if not getattr(e, "invoice_only", False)
        and not str(getattr(e, "disposition", "") or "").startswith("EXCLUDE_")
        and not _s(getattr(e, "coverage", ""))
        and not (_s(getattr(e, "plan", "")) and _s(getattr(e, "plan", "")).upper() not in ("NA", "N/A"))
    ]
    if blank_active_emps and docs:
        # 4a. Parse Schedule A legend-verified W / I rows
        sched_by_name: dict[tuple[str, str], dict[str, str]] = {}
        sched_by_last: dict[str, list[tuple[str, dict[str, str]]]] = {}
        for _d in docs:
            _txt = getattr(_d, "text", "") or ""
            if not _txt:
                continue
            if not (re.search(r"\bW\s*[-–=:]\s*Waived\b", _txt, re.I) and re.search(r"\bI\s*[-–=:]\s*Ineligible\b", _txt, re.I)):
                continue
            _lines = _txt.splitlines()
            for _li, _ln in enumerate(_lines):
                _m_row = re.match(r"^\s*\d{2}\s+\d+\s+([A-Z][A-Z'\-]+(?:-[A-Z'\-]+)*),\s*(.+)$", _ln)
                if not _m_row:
                    continue
                _m_cov = re.search(r"\b[BSWM]\s+[YN]\s+([ESCKFIW])\s+\d+(?:\.\d+)?\b", _ln)
                if not _m_cov:
                    continue
                _last_raw = _m_row.group(1).strip()
                _rest = _m_row.group(2)
                _m_st = re.search(r"\b[A-Z]{2}\s+\d{5}\b", _rest)
                _first_part = _rest[:_m_st.start()].strip() if _m_st else ""
                _first_tok = re.sub(r"[^a-z]", "", (_first_part.split()[0] if _first_part.split() else "").lower())
                if not _first_tok and _li + 1 < len(_lines):
                    _m_next = re.match(r"^\s*(?:\d+\s+)?([A-Z][A-Z'\-]{1,})\b", _lines[_li + 1])
                    if _m_next:
                        _first_tok = re.sub(r"[^a-z]", "", _m_next.group(1).lower())
                _last_tok = re.sub(r"[^a-z]", "", _last_raw.lower())
                _m_wc = re.search(r"\b[A-Z]{2}\s+([FPS])\s+[YN]\s+\d+\s+[SHC]\b", _ln)
                _info = {
                    "cov_level": _m_cov.group(1).upper(),
                    "work_code": _m_wc.group(1).upper() if _m_wc else "",
                    "source": getattr(_d, "name", "") or "Schedule A",
                }
                if _last_tok:
                    if _first_tok:
                        sched_by_name[(_first_tok, _last_tok)] = _info
                    sched_by_last.setdefault(_last_tok, []).append((_first_tok, _info))

        # 4b. Identify employees with active ancillary-only elections on any multi-benefit BER spreadsheet
        anc_only_keys: set[tuple[str, str]] = set()
        from census_builder import _is_non_medical
        for _d in docs:
            if str(getattr(_d, "ext", "") or "").lower() not in (".xlsx", ".xlsm", ".xls", ".ods", ".csv"):
                continue
            for _tbl in (getattr(_d, "tables", None) or []):
                _df = getattr(_tbl, "df", None)
                if _df is None or getattr(_df, "empty", True):
                    continue
                _hdr = detect_header(_df)
                if not _hdr:
                    continue
                _c = _hdr.columns
                if not any(k in _c for k in ("full_name", "first_name", "last_name")) or "plan" not in _c:
                    continue
                _med_keys_tbl: set[tuple[str, str]] = set()
                _anc_keys_tbl: set[tuple[str, str]] = set()
                for _, _ser in body(_df, _hdr).iterrows():
                    _pl = _s(_ser.iloc[_c["plan"]]) if _c["plan"] < len(_ser) else ""
                    _pt = _s(_ser.iloc[_c["plan_type"]]) if ("plan_type" in _c and _c["plan_type"] < len(_ser)) else ""
                    if not _pl and not _pt:
                        continue
                    if "first_name" in _c and "last_name" in _c:
                        _fn = _s(_ser.iloc[_c["first_name"]]) if _c["first_name"] < len(_ser) else ""
                        _ln = _s(_ser.iloc[_c["last_name"]]) if _c["last_name"] < len(_ser) else ""
                    else:
                        _rn = _s(_ser.iloc[_c["full_name"]]) if _c["full_name"] < len(_ser) else ""
                        _fn, _ln = split_full_name(_rn) if _rn else ("", "")
                    _k = _norm_first_last(_fn, _ln)
                    if not (_k[0] and _k[1]):
                        continue
                    if _pl.lower() in ("na", "n/a", "none", "waived", "declined"):
                        continue
                    if _is_non_medical(_pl, _pt):
                        _anc_keys_tbl.add(_k)
                    elif _pl:
                        _med_keys_tbl.add(_k)
                if _med_keys_tbl and _anc_keys_tbl:
                    anc_only_keys |= (_anc_keys_tbl - _med_keys_tbl)

        for emp in blank_active_emps:
            _emp_wc = f"{getattr(emp, 'worker_category', '')} {getattr(emp, 'job_title', '')} {getattr(emp, 'position_status', '')}".lower()
            if re.search(r"\b(terminat|inactive|separat|cobra|part[\s\-]?time|pt|seasonal|temp)\b", _emp_wc):
                continue
            _ek = _norm_first_last(getattr(emp, "first", ""), getattr(emp, "last", ""))
            if not _ek[1]:
                continue
            _sched_rec = sched_by_name.get(_ek) if _ek[0] else None
            if _sched_rec is None and _ek[1] in sched_by_last:
                _same_l = sched_by_last[_ek[1]]
                if len(_same_l) == 1 and (not _same_l[0][0] or not _ek[0] or _same_l[0][0] == _ek[0]):
                    _sched_rec = _same_l[0][1]

            _is_sched_inelig = False
            if _sched_rec:
                _sc_lvl = _sched_rec.get("cov_level", "")
                _sc_wc = _sched_rec.get("work_code", "")
                _sc_src = _sched_rec.get("source", "Schedule A")
                if _sc_lvl == "I":
                    _is_sched_inelig = True
                    _wc_desc = "Seasonal / Ineligible" if _sc_wc == "S" else "Ineligible"
                    _conflict_msg = (
                        f"Conflict: census lists Full Time, but {_sc_src} lists {_wc_desc} (Coverage Level I) "
                        f"- please confirm employment status and medical eligibility."
                    )
                    if not any("Coverage Level I" in str(nt) for nt, _ in (getattr(emp, "notes", None) or [])):
                        emp.note(_conflict_msg, red=True)
                    _email_conflict = f"{emp.display}: {_conflict_msg}"
                    if hasattr(census, "census_notes") and _email_conflict not in census.census_notes:
                        census.census_notes.append(_email_conflict)
                elif _sc_lvl == "W" and _sc_wc != "P":
                    emp.coverage = "WO"
                    emp.plan = "NA"
                    if not getattr(emp, "cobra", ""):
                        emp.cobra = "N"
                    emp.disposition = "RETAIN_MEDICAL_STATUS"
                    emp.eligibility_status = "WAIVED"
                    if not getattr(emp, "waive_reason", ""):
                        emp.waive_reason = f"Waived on {_sc_src} (Coverage Level W)"
                    stats["waived_reconciled"] = stats.get("waived_reconciled", 0) + 1
                    continue

            if not _is_sched_inelig and _ek in anc_only_keys:
                emp.coverage = "WO"
                emp.plan = "NA"
                if not getattr(emp, "cobra", ""):
                    emp.cobra = "N"
                emp.disposition = "RETAIN_MEDICAL_STATUS"
                emp.eligibility_status = "WAIVED"
                if not getattr(emp, "waive_reason", ""):
                    emp.waive_reason = "Elected ancillary benefits only (no medical election on benefit enrollment report)"
                stats["waived_reconciled"] = stats.get("waived_reconciled", 0) + 1

    return stats
