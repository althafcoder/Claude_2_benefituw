"""Build ONE standardised census from every uploaded census / enrollment / dependent file."""
from __future__ import annotations

import datetime as _dt
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd

from classifier import Header, body, detect_header
from models import Census, Person
from readers import RawDoc
from rules.s09_s21_status_precedence import (
    detect_explicit_non_enrollment,
    is_non_enrollment_plan_text,
    resolve_blank_coverage_status,
    sync_dependent_coverage_tiers,
)
from utils import (build_gender_candidate, clean, display_name, is_blank, is_effective_waive_reason,
                   is_unavailable_gender, is_valid_person_name, name_key, norm_key, parse_date,
                   recover_ocr_name, resolve_gender_candidates, split_full_name,
                   std_cobra, std_coverage, std_gender, std_relationship, std_zip, to_money,
                   coverage_code_inferred)

log = logging.getLogger("census.builder")


@dataclass
class _DepRef:
    """A dependent waiting to be linked to its employee."""
    person: Person
    sub_id: str = ""
    emp_key: str = ""
    positional: Optional[Person] = None     # canonical employee from the same row/table position
    file: str = ""
    table: str = ""
    is_non_med: bool = False
    plan_type: str = ""
    plan: str = ""
    coverage_tier: str = ""


@dataclass
class _State:
    census: Census = field(default_factory=Census)
    by_id: dict = field(default_factory=dict)
    by_nd: dict = field(default_factory=dict)       # (name_key, dob) -> Person
    by_name: dict = field(default_factory=dict)     # name_key -> [Person]
    files_of: dict = field(default_factory=dict)    # id(Person) -> set(files)
    tables_of: dict = field(default_factory=dict)   # id(Person) -> set((file, table))
    med_tables_of: dict = field(default_factory=dict) # id(Person) -> set((file, table)) with medical rows
    employees: list = field(default_factory=list)
    dep_refs: list = field(default_factory=list)
    has_cov_col: bool = False
    has_hire_col: bool = False
    hire_missing: list = field(default_factory=list)
    saw_dependent_source: bool = False
    record_counter: int = 0
    anchored_medical_plans: set = field(default_factory=set)
    inferred_non_med_plans: set = field(default_factory=set)
    pt_defining_files: set = field(default_factory=set)
    has_spreadsheet_employees: bool = False
    current_doc_ext: str = ""
    table_name_order_votes: dict = field(default_factory=dict)  # (file, table) -> {"reversed": int, "normal": int}


def _next_record_id(st: _State) -> str:
    st.record_counter += 1
    return f"rec_{st.record_counter:04d}"



# --------------------------------------------------------------------- row --
class _Row:
    def __init__(self, hdr: Header, series: pd.Series):
        self.h, self.s = hdr, series

    def g(self, f: str):
        i = self.h.columns.get(f)
        if i is None:
            return None
        v = self.s.iloc[i]
        vmaps = getattr(self.h, "value_maps", None)
        if vmaps and f in vmaps:
            from column_semantics import resolve
            v = resolve(v, vmaps[f])
        return v

    def t(self, f: str) -> str:
        return clean(self.g(f))

    def col_label(self, f: str) -> str:
        """Original source header text of the column mapped to field ``f`` (blank if unmapped)."""
        try:
            i = self.h.columns.get(f)
            labels = getattr(self.h, "labels", None) or []
            return clean(labels[i]) if i is not None and i < len(labels) else ""
        except Exception:
            return ""

    def gender_candidates(
        self,
        is_dep: bool = False,
        demo_is_employee: bool = False,
        source_file: str = "",
        wide_slot: Optional[tuple[str, str]] = None,
    ) -> list[dict]:
        """Collect all candidate gender/sex columns for this person in physical column order."""
        col_pairs: list[tuple[int, str]] = []
        if wide_slot is not None:
            wide_cands = getattr(self.h, "wide_candidate_columns", {}).get(wide_slot, {}).get("gender", [])
            if wide_cands:
                col_pairs.extend(wide_cands)
            else:
                flds = self.h.wide_deps.get(wide_slot, {})
                if "gender" in flds:
                    idx = flds["gender"]
                    lab = self.h.labels[idx] if idx < len(self.h.labels) else "gender"
                    col_pairs.append((idx, lab))
        elif is_dep:
            dep_cands = getattr(self.h, "candidate_columns", {}).get("dep_gender", [])
            if dep_cands:
                col_pairs.extend(dep_cands)
            elif "dep_gender" in self.h.columns:
                idx = self.h.columns["dep_gender"]
                col_pairs.append((idx, self.h.labels[idx] if idx < len(self.h.labels) else "dep_gender"))
            if not demo_is_employee and not col_pairs:
                emp_cands = getattr(self.h, "candidate_columns", {}).get("gender", [])
                if emp_cands:
                    col_pairs.extend(emp_cands)
                elif "gender" in self.h.columns:
                    idx = self.h.columns["gender"]
                    col_pairs.append((idx, self.h.labels[idx] if idx < len(self.h.labels) else "gender"))
        else:
            if not demo_is_employee:
                # When this row represents a dependent (e.g. Spouse/Child) in a stacked roster,
                # the generic 'gender' column belongs to the dependent, NOT to the employee.
                # Only collect explicit employee gender candidate columns ('emp_gender').
                emp_cands = getattr(self.h, "candidate_columns", {}).get("emp_gender", [])
                if emp_cands:
                    col_pairs.extend(emp_cands)
                elif "emp_gender" in self.h.columns:
                    idx = self.h.columns["emp_gender"]
                    col_pairs.append((idx, self.h.labels[idx] if idx < len(self.h.labels) else "emp_gender"))
            else:
                emp_cands = getattr(self.h, "candidate_columns", {}).get("emp_gender", [])
                if not emp_cands:
                    emp_cands = getattr(self.h, "candidate_columns", {}).get("gender", [])
                if emp_cands:
                    col_pairs.extend(emp_cands)
                elif "emp_gender" in self.h.columns:
                    idx = self.h.columns["emp_gender"]
                    col_pairs.append((idx, self.h.labels[idx] if idx < len(self.h.labels) else "emp_gender"))
                elif "gender" in self.h.columns:
                    idx = self.h.columns["gender"]
                    col_pairs.append((idx, self.h.labels[idx] if idx < len(self.h.labels) else "gender"))

        vmaps = getattr(self.h, "value_maps", None) or {}
        g_vmap = vmaps.get("gender")
        out: list[dict] = []
        for idx, lab in col_pairs:
            raw_v = self.s.iloc[idx] if idx < len(self.s) else None
            if g_vmap:
                from column_semantics import resolve
                raw_v = resolve(raw_v, g_vmap)
            out.append(build_gender_candidate(raw_v, source=source_file, column_index=idx, header=lab))
        return out


def _col_label(r: "_Row", f: str) -> str:
    """Original source header text of the column mapped to field ``f`` (blank if unmapped)."""
    return r.col_label(f)


def _is_masked_or_empty(s: str) -> bool:
    if not s:
        return True
    s_clean = s.strip()
    if not s_clean:
        return True
    if re.fullmatch(r"[*Xx\s\-./#?]+", s_clean):
        return True
    if s_clean.upper() in {"N/A", "NA", "NONE", "UNKNOWN", "NOT APPLICABLE", "NULL"}:
        return True
    return False


def _is_non_medical(plan_name: str, plan_type: str = "") -> bool:
    combined = f"{clean(plan_name)} {clean(plan_type)}".lower().strip()
    if not combined:
        return False
    # Demographic / relationship terms (e.g. 'Dependent', 'Child', 'Spouse') are not benefit types
    cleaned = re.sub(r"\b(dependents?|dep|child|children|spouse)\b", " ", combined).strip()
    if not cleaned:
        return False

    # Non-medical lines (excluding 'hsa' because high-deductible medical plans routinely include 'HSA' in plan titles)
    non_med_res = (
        r"\b(dent|dental)\b", r"\b(vis|vision)\b", r"\b(life|lif)[\d\-]*\b", r"\b(disab|disability)\b",
        r"\b(ltd|std)[\d\-]*\b", r"\b(accid|accident)\b", r"\b(fsa|dca)\b", r"\b(legal)\b", r"\b(pet)\b",
        r"\b(indemn|indemnity|hosp|hospital|hos|wagmo|gtl|lgl|crl)\b", r"\b(crit|critical)\b", r"\b(identity)\b", r"\bad&d\b",
        r"\b(basic\s+life|group\s+life|voluntary\s+life|add\s+\d+k?)\b",
        r"\b(spending|401k|401\(k\)|401\s*k|retirement|pension|commuter|transit|parking|eap)\b",
        r"\b(educational\s+(?:assistance|reimbursement)|tuition\s+(?:assistance|reimbursement)|adoption\s+assistance)\b",
    )

    # Unambiguous non-medical spending/reimbursement accounts (even when 'Health' or carrier name appears, e.g. 'UHC Health FSA')
    if re.search(
        r"\b(?:health(?:care)?\s*fsa|limited[\s\-]*purpose\s*fsa|dependent\s*care\s*(?:fsa|account)|"
        r"fsa|dca|commuter\s*benefit|transit\s*benefit|parking\s*benefit|"
        r"educational\s+(?:assistance|reimbursement)|tuition\s+(?:assistance|reimbursement)|adoption\s+assistance)\b",
        cleaned,
    ):
        return True

    # 1. Explicit plan_type / Benefit column takes highest precedence when present
    pt = clean(plan_type).lower().strip()
    if pt:
        pt_cleaned = re.sub(r"\b(dependents?|dep|child|children|spouse)\b", " ", pt).strip()
        if pt_cleaned:
            if any(re.search(pat, pt_cleaned) for pat in non_med_res) or re.search(
                r"\b(den|dmo|dmd|dnt|vsp|wis|ltl|voluntary|suppl|supplemental|hosp|hospital|canc|cancer)\b",
                pt_cleaned,
            ):
                if not any(m in pt_cleaned for m in ("medical", "health", "hsa")):
                    return True
            if pt_cleaned == "medical" or "med" in pt_cleaned or "health" in pt_cleaned:
                return False

    # Core medical plan signals (network types, plan acronyms, benefit designs)
    med_signals = (
        "ppo", "pos", "cpos", "cposii", "hmo", "epo", "oaas", "oap", "afa", "sgp", "awh",
        "open access", "hdhp", "cdhp", "copay", "coinsurance", "deductible", "medical",
        "choice plus", "choice", "uhc", "united", "unitedhealthcare", "kaiser", "anthem",
        "cigna", "aetna", "humana", "bcbs", "blue cross", "blue shield", "florida blue",
        "optum", "ppo hdhp", "hdhp ppo"
    )
    has_medical_signal = any(s in cleaned for s in med_signals)

    # Strong, unambiguous non-medical line signals take priority: provider/plan codes such as
    # AETDEN / AET-DMO DEN / VSP / METLDI LIF / METLDI LTD / LTD20281 / BBSIMETDENTALPPO2000.
    # These override weak tokens like 'ppo' that appear inside dental/ancillary plan codes.
    if not any(m in cleaned for m in ("medical", "health")):
        if re.search(
            r"(dental|vision|accident|critical\s*illness|criticalillness|hospital\s*indemnity|voluntary\s*(?:life|ltd|std|add)|lifeadd|voluntaryltd|voluntarystd|idtheft|identity\s*theft)",
            cleaned,
        ):
            return True
    if re.search(r"\b(den|dental|dmo|dmd|dnt|dppo|dhmo|vsp|wis|ltl|dbl|pfl|tdb|sdi|fmli|ad[&_ ]?d)\b", cleaned):
        return True
    if re.search(r"\b(mco\s*tax|state\s*tax|surcharge|admin\s*fee)\b", cleaned):
        return True
    if re.search(r"\b(life|lif|ltd|std)[\d\-]*\b", cleaned):
        return True

    # Standalone HSA spending accounts (without medical plan indicators)
    if re.search(r"\b(hsa\s*(?:fee|contribution|spending|deposit|account|bank|admin))\b", cleaned):
        return True
    if cleaned in ("hsa", "hsa account", "hsa contribution", "hsa fee", "hsa bank"):
        return True

    if any(re.search(pat, cleaned) for pat in non_med_res):
        if not has_medical_signal:
            return True

    if pt:
        pt_cleaned = re.sub(r"\b(dependents?|dep|child|children|spouse)\b", " ", pt).strip()
        if pt_cleaned:
            if any(re.search(pat, pt_cleaned) for pat in non_med_res) or re.search(
                r"\b(den|dmo|dmd|dnt|vsp|wis|ltl|voluntary|suppl|supplemental|hosp|hospital|canc|cancer|commuter|transit|parking|fsa|dca|life|disab)\b",
                pt_cleaned,
            ):
                if not any(m in pt_cleaned for m in ("medical", "health", "choice", "uhc")):
                    return True

    pn = clean(plan_name).lower()
    if pn:
        pn_cleaned = re.sub(r"\b(dependents?|dep|child|children|spouse)\b", " ", pn).strip()
        if any(re.search(pat, pn_cleaned) for pat in non_med_res) and not has_medical_signal:
            return True
    return False


def _fill(person: Person, **kw):
    for k, v in kw.items():
        if v in (None, ""):
            continue
        if k == "aliases" and isinstance(v, list):
            for a in v:
                if a and a not in person.aliases:
                    person.aliases.append(a)
            continue
        curr = getattr(person, k, None)
        if (
            not curr
            or (k == "coverage" and str(curr).lower() in ("enrolled", "active", "yes") and str(v).lower() not in ("enrolled", "active", "yes"))
            or (k == "cobra" and str(curr).upper() == "N" and str(v).upper() == "Y")
        ):
            setattr(person, k, v)


def _resolve_person_gender(p: Person) -> None:
    """Resolve all same-person gender/sex candidates across columns and files without guessing."""
    if not p.gender_candidates:
        return
    # Deduplicate identical observations while preserving physical order
    deduped: list[dict] = []
    seen_keys: set[tuple] = set()
    for c in p.gender_candidates:
        k = (c.get("source", ""), c.get("column_index", -1), c.get("header", ""), c.get("raw", ""))
        if k not in seen_keys:
            seen_keys.add(k)
            deduped.append(c)
    p.gender_candidates = deduped

    resolved, status, detail = resolve_gender_candidates(p.gender_candidates)
    p.gender = resolved
    p.gender_resolution_status = status

    # Clear stale gender notes before applying current resolution state
    p.notes = [
        n for n in p.notes
        if not str(n[0]).startswith(("Missing Gender", "Invalid Gender Value", "Conflicting Gender Values"))
    ]
    if status == "CONFLICT":
        p.note(f"Conflicting Gender Values ({detail}) - requires clarification", red=True)
    elif status == "INVALID":
        p.note(f"Invalid Gender Value: '{detail}'", red=True)


def _standardise(p: Person, row_vals: dict, is_employee: bool, st: _State) -> None:
    """Apply template standards + validation notes to a freshly parsed person."""
    g_cands = row_vals.get("gender_candidates")
    if g_cands:
        p.gender_candidates.extend(g_cands)
    elif "gender" in row_vals:
        g_raw = row_vals.get("gender", "")
        p.gender_candidates.append(build_gender_candidate(g_raw, source=p.source, column_index=-1, header="gender"))
    _resolve_person_gender(p)
    d_raw = row_vals.get("dob")
    p.dob = parse_date(d_raw)
    if not is_blank(d_raw) and not p.dob:
        p.note(f"Invalid Date of Birth: '{clean(d_raw)}'")
    elif not p.dob:
        p.note("Missing Date of Birth")
    raw_zip_val, ok = std_zip(row_vals.get("zip"))
    if ok:
        p.zip = raw_zip_val
    else:
        # Never carry or truncate an invalid ZIP into output deliverables; leave blank and request from client.
        p.zip = ""
        p.raw_data["invalid_zip"] = raw_zip_val
        p.note(f"Invalid ZIP Format: '{raw_zip_val}' (left blank - confirm with client)")
    p.address = clean(row_vals.get("address"))
    # "Medical/Plan/Election/Tier/Coverage" column containing EE/ES/EC/EF/WO/WP/NE
    # but the header says "PLAN" or "MEDICAL PLAN" - scan the row values for coverage codes.
    cov = row_vals.get("coverage") if row_vals.get("coverage") is not None else ""
    cov_str = clean(cov)
    from utils import decode_insperity_coverage
    insperity_res = decode_insperity_coverage(cov_str)
    if insperity_res.get("is_insperity_code"):
        if insperity_res.get("medical_plan") and not getattr(p, "plan", ""):
            p.plan = insperity_res["medical_plan"]
        if insperity_res.get("suggested_status") == "WO":
            cov = "WO"
            cov_str = "WO"
        else:
            if getattr(p, "coverage", ""):
                cov = p.coverage
                cov_str = p.coverage
            else:
                cov = ""
                cov_str = ""

    if (not clean(cov)) and is_employee:
        for k in ("plan", "status"):
            v = row_vals.get(k)
            s = clean(v)
            if s and std_coverage(s):
                row_vals = dict(row_vals)
                row_vals["coverage"] = s
                break
    _cov_stripped = str(cov or "").strip()
    p.cov_raw = clean(cov) or (_cov_stripped if _cov_stripped.lower() in ("na", "n/a") else "")
    p.coverage = std_coverage(cov)
    if row_vals.get("coverage_header"):
        p.raw_data["coverage_header"] = clean(row_vals.get("coverage_header"))
    if is_employee and p.coverage and coverage_code_inferred(cov):
        # Non-standard source code standardized heuristically (e.g. 'QW' -> WO); keep the
        # source code as evidence and flag it for agent confirmation.
        p.raw_data["coverage_inferred_from"] = clean(cov)
        if p.coverage in ("WO", "RC") and not getattr(p, "waive_reason", ""):
            p.waive_reason = f"Source code '{clean(cov)}'"
        p.note(f"Coverage code '{clean(cov)}' interpreted as {p.coverage} - confirm with agent", orange=True)
    w_reason = clean(row_vals.get("waive_reason", getattr(p, "waive_reason", "")))
    if w_reason and is_effective_waive_reason(
        w_reason,
        coverage=p.coverage,
        cov_raw=p.cov_raw,
        plan=clean(row_vals.get("plan")),
    ):
        p.waive_reason = w_reason
    else:
        w_reason = ""
    _cov_low = clean(cov).lower()
    if _cov_low in ("waived", "wo", "waiver", "opt out", "opted out", "w", "no", "n", "no coverage", "not enrolled") or (not p.coverage and w_reason):
        p.coverage = "WO"
    if is_employee and clean(cov) and not p.coverage and _cov_low not in ("enrolled", "active", "yes", "na", "n/a") and not _cov_low.startswith("yes "):
        p.note(f"Invalid Coverage Code: '{clean(cov)}'", red=True)
    if is_employee:
        p.preferred_first = clean(row_vals.get("preferred_first", getattr(p, "preferred_first", "")))
        p.middle_name = clean(row_vals.get("middle_name", getattr(p, "middle_name", "")))
        if p.preferred_first and p.last:
            a1 = f"{p.preferred_first} {p.last}".strip()
            if a1 not in p.aliases:
                p.aliases.append(a1)
        if p.middle_name and p.last and p.middle_name.lower() != p.preferred_first.lower():
            a2 = f"{p.middle_name} {p.last}".strip()
            if a2 not in p.aliases:
                p.aliases.append(a2)
        def _explicit_cobra_text(val: Any) -> str:
            s = clean(val).lower()
            return "Y" if ("cobra" in s or "continuation" in s) else ""

        cobra_cand = (
            std_cobra(row_vals.get("cobra"))
            or _explicit_cobra_text(row_vals.get("status"))
            or _explicit_cobra_text(row_vals.get("worker_category"))
            or _explicit_cobra_text(row_vals.get("position_status"))
            or _explicit_cobra_text(row_vals.get("eligibility_class"))
            or _explicit_cobra_text(row_vals.get("relationship"))
            or _explicit_cobra_text(row_vals.get("plan"))
        )
        p.cobra = "Y" if cobra_cand == "Y" else (cobra_cand or getattr(p, "cobra", "") or "N")
        raw_plan_val = clean(row_vals.get("plan"))
        # Section 9 & 21 deterministic rule: check explicit non-enrollment in Plan / Plan Description
        # BEFORE placeholder cleanup strips tokens like "None" or "No medical enrollment".
        exp_code, exp_reason = detect_explicit_non_enrollment(
            raw_plan=raw_plan_val,
            cov_raw=p.cov_raw,
            waive_reason=w_reason,
            raw_row=p.raw_data.get("row") if isinstance(p.raw_data, dict) else None,
            headers=p.raw_data.get("headers") if isinstance(p.raw_data, dict) else None,
        )
        if exp_code and not p.coverage:
            p.coverage = exp_code
            if exp_code in ("WO", "RC") and not getattr(p, "waive_reason", ""):
                p.waive_reason = exp_reason
        if (
            raw_plan_val.lower() in ("0", "0.0", "none", "null", "nan", "cobra", "cobra enrollee", "cobra participant")
            or is_non_enrollment_plan_text(raw_plan_val)
        ):
            if p.coverage in ("WO", "RC") and raw_plan_val and raw_plan_val.lower() not in ("0", "0.0", "none", "null", "nan") and not getattr(p, "waive_reason", ""):
                p.waive_reason = raw_plan_val
            raw_plan_val = ""
        p.plan = raw_plan_val
        if clean(cov) in ("0", "0.0") and not p.plan:
            p.coverage = "WO"
        p.premium = to_money(row_vals.get("premium"))
        p.hire_date = parse_date(row_vals.get("hire"))
        if st.has_hire_col and not p.hire_date:
            p.note("Missing Hire Date")
        p.effective_date = parse_date(row_vals.get("effective_date"))
        p.eligibility_class = clean(row_vals.get("eligibility_class"))
        p.worker_category = clean(row_vals.get("worker_category"))
        p.position_status = clean(row_vals.get("position_status"))
        raw_wr_emp = clean(row_vals.get("waive_reason"))
        if raw_wr_emp and is_effective_waive_reason(raw_wr_emp, coverage=p.coverage, cov_raw=p.cov_raw, plan=p.plan):
            p.waive_reason = raw_wr_emp
        else:
            p.waive_reason = getattr(p, "waive_reason", "")
        p.job_title = clean(row_vals.get("job_title"))
        p.salary = clean(row_vals.get("salary"))
        # Section 10 deterministic rule: preserve employee Email & Phone into raw_data for SBU/RAPT output
        from rules.s10_standardization import populate_sbu_optional_fields
        populate_sbu_optional_fields(p)
        if p.coverage in ("WO", "RC"):
            if p.plan and p.plan.lower() in ("cost", "waive", "waived", "waiver", "opt out", "opted out", "other", "other coverage", "spouse", "spousal", "medicare", "va", "none", "na", "n/a", "declined", "decline", "refused", "refuse"):
                if not p.waive_reason:
                    p.waive_reason = p.plan
                p.plan = ""
        elif p.coverage == "WP":
            if p.plan and p.plan.lower() in ("waiting period", "wp", "waiting", "in waiting period"):
                p.plan = ""
    else:
        cobra_cand = (
            std_cobra(row_vals.get("cobra"))
            or std_cobra(row_vals.get("status"))
            or std_cobra(row_vals.get("worker_category"))
        )
        p.cobra = "Y" if cobra_cand == "Y" else (cobra_cand or getattr(p, "cobra", "") or "N")
        raw_wr_dep = clean(row_vals.get("waive_reason"))
        if raw_wr_dep and is_effective_waive_reason(raw_wr_dep, coverage=p.coverage, cov_raw=p.cov_raw, plan=p.plan):
            p.waive_reason = raw_wr_dep
        else:
            p.waive_reason = getattr(p, "waive_reason", "")

    if not p.first or not p.last:
        p.note("Missing Employee Name" if is_employee else "Missing Dependent Name")


def _eligibility_vals(r: _Row) -> dict:
    """Authoritative benefit-eligibility columns (classification evidence). Optional - only present
    when the source file carries them, so downstream logic can rely on their presence rather than
    guessing a coverage status."""
    out = {}
    for key, fld in (("eligibility_class", "eligibility_class"), ("worker_category", "worker_category"),
                     ("position_status", "position_status"), ("waive_reason", "waive_reason"),
                     ("job_title", "job_title")):
        v = r.g(key)
        if v is not None and not is_blank(v):
            out[fld] = v
    # Map status column values like 'FT', 'PT', 'Full Time', 'Part Time' to worker_category
    st_val = clean(r.g("status") or "")
    if st_val:
        st_low = st_val.lower()
        if st_low in ("pt", "part time", "part-time", "parttime") or re.search(r"(?:^|[\s\-_/])(part[\s\-]?time|pt\d*)\b", st_low):
            out["worker_category"] = "PT"
        elif st_low in ("ft", "full time", "full-time", "fulltime") or re.search(r"\b(full[\s\-]?time|ft)\b", st_low):
            if "worker_category" not in out:
                out["worker_category"] = "FT"
    return out


_DISCLAIMER_WORDS = re.compile(
    r"\b(see\s+(attached|dep\w*|doc\w*|file|schedule|list|roster|page|tab|sheet|above|below|separate\w*)|"
    r"separately\s+attached|attached\s+separately|refer\s+to|reference\s+to|"
    r"no\s+dependents?|none\s+enrolled|not\s+applicable|as\s+per|enclosed|"
    r"placeholder|instructions?|footnote|disclaimer|row\s+labels|number\s+of\s+employees|"
    r"sum\s+of\s+annual\s+pay|grand\s+total|pivot\s+table|subtotal)\b",
    re.I
)

_JUNK_NAME_WORDS = {"required", "optional", "first", "firstname", "first name", "ee", "sp", "ch",
                    "separately", "attached", "document", "none", "notes", "note", "n/a", "na",
                    "last", "lastname", "last name", "name", "row labels", "number of employees",
                    "grand total", "sum of annual pay", "sum of pay", "row label",
                    "legal first name", "legal last name", "employee", "spouse", "child", "dependent",
                    "relationship definition", "coverage type definition", "entitysourceid", "carrierid",
                    "gender", "male", "female"}

_HEADER_NAME_PHRASES = (
    "legal first", "legal last", "first name", "last name", "employee name",
    "dependent name", "member name", "birth date", "date of birth", "home zip",
    "coverage tier", "contract tier", "contract type", "plan name",
    "relationship definition", "coverage type definition", "paste values",
    "required field", "select one",
)


def _names(r: _Row, first_f="first_name", last_f="last_name", full_f="full_name") -> tuple[str, str]:
    first, last = r.t(first_f), r.t(last_f)
    if not first and "preferred_first" in r.h.columns:
        first = r.t("preferred_first")
    if (not first or not last) and r.t(full_f) and not (first and last):
        f2, l2 = split_full_name(r.t(full_f))
        first, last = first or f2, last or l2
    full = f"{first} {last}".strip()
    if not full:
        return "", ""
    if first.startswith("*") or last.startswith("*"):
        return "", ""
    low_full = full.lower()
    if any(ph in low_full for ph in _HEADER_NAME_PHRASES):
        return "", ""
    if _DISCLAIMER_WORDS.search(full):
        return "", ""
    if first.lower() in _JUNK_NAME_WORDS or last.lower() in _JUNK_NAME_WORDS:
        return "", ""
    if re.fullmatch(r"\d+", first) or re.fullmatch(r"\d+", last):
        return "", ""
    return first, last


def _match_employee_by_name(st: _State, first: str = "", last: str = "", emp_key: str = "") -> list[Person]:
    """Find matching employee(s) by exact name_key, falling back to primary-first + punctuation-insensitive last name."""
    nk = emp_key or name_key(first, last)
    if nk and st.by_name.get(nk):
        return st.by_name[nk]
    if not first and not last and emp_key:
        first, last = split_full_name(emp_key)
    p_first = re.sub(r"[^a-z0-9]", "", (first.split()[0] if first and first.split() else "").lower())
    p_last = re.sub(r"[^a-z0-9]", "", (last or "").lower())
    if not p_first or not p_last:
        return []
    matches = []
    for cand in st.employees:
        if getattr(cand, "is_duplicate", False):
            continue
        c_first = re.sub(r"[^a-z0-9]", "", (cand.first.split()[0] if cand.first and cand.first.split() else "").lower())
        c_last = re.sub(r"[^a-z0-9]", "", (cand.last or "").lower())
        if c_first == p_first and c_last == p_last:
            matches.append(cand)
            continue
        c_pref = re.sub(r"[^a-z0-9]", "", (cand.preferred_first.split()[0] if cand.preferred_first and cand.preferred_first.split() else "").lower())
        c_mid = re.sub(r"[^a-z0-9]", "", (cand.middle_name.split()[0] if cand.middle_name and cand.middle_name.split() else "").lower())
        if c_last == p_last and (p_first in (c_pref, c_mid)):
            matches.append(cand)
    return matches


# ----------------------------------------------------------- registration ---
def _register_employee(
    p: Person,
    fname: str,
    st: _State,
    is_dep_listing: bool = False,
    tname: str = "",
    is_non_med: bool = False,
) -> Person:
    """Merge across files, flag same-file duplicates, return the canonical Person."""
    nk = name_key(p.first, p.last)
    name_cands = _match_employee_by_name(st, p.first, p.last, nk)
    existing = None
    if p.sub_id and p.sub_id in st.by_id:
        existing = st.by_id[p.sub_id]
    elif (nk, p.dob) in st.by_nd and p.dob:
        existing = st.by_nd[(nk, p.dob)]
    elif nk and not p.dob and name_cands:
        existing = name_cands[0]
    elif nk and p.dob and name_cands:
        cand = [e for e in name_cands if not e.dob or e.dob == p.dob]
        existing = cand[0] if cand else None

    if existing is not None:
        files = st.files_of[id(existing)]
        tables = st.tables_of.setdefault(id(existing), set())
        med_tables = st.med_tables_of.setdefault(id(existing), set())
        if (fname, tname) in tables and not is_dep_listing and not is_non_med and (fname, tname) in med_tables:
            # same file and same table with prior medical row => true duplicate employee
            p.note("Duplicate Employee", red=True)
            p.is_duplicate = True
            st.census.raw_employee_rows += 1
            st.census.duplicate_employees += 1
            st.files_of[id(p)] = {fname}
            st.tables_of[id(p)] = {(fname, tname)}
            st.med_tables_of[id(p)] = {(fname, tname)}
            st.employees.append(p)
            st.census.people.append(p)
            return existing                                  # dependents link to the first record

        # Different table/page within the same file, benefit line, OR another file => merge complementary data
        if fname not in files:
            st.census.raw_employee_rows += 1
            st.census.cross_file_merges += 1
            files.add(fname)
        tables.add((fname, tname))
        if not is_non_med:
            med_tables.add((fname, tname))

        if existing.coverage and p.coverage and existing.coverage != p.coverage:
            existing.note(f"Coverage differs across census files ({existing.coverage} vs {p.coverage}); "
                          f"first file kept")
        if p.gender_candidates:
            existing.gender_candidates.extend(p.gender_candidates)
            _resolve_person_gender(existing)
        if p.coverage_associations:
            existing.coverage_associations.extend(p.coverage_associations)
        # Explicit separate First Name + Last Name columns ALWAYS outrank a single combined
        # 'Employee Name' column guess (fixes comma-less 'LAST FIRST [MIDDLE]' rosters).
        if getattr(existing, "_from_combined_name", False) and not getattr(p, "_from_combined_name", False) and p.first and p.last:
            orig_key = getattr(existing, "_source_table_key", None)
            if orig_key:
                votes = st.table_name_order_votes.setdefault(orig_key, {"reversed": 0, "normal": 0})
                orig_raw = clean(getattr(existing, "_orig_full_name", "") or "")
                orig_toks = [re.sub(r"[^a-z]", "", t.lower()) for t in orig_raw.split() if re.sub(r"[^a-z]", "", t.lower())]
                p_last_toks = [re.sub(r"[^a-z]", "", t.lower()) for t in clean(p.last).split() if re.sub(r"[^a-z]", "", t.lower())]
                p_first_toks = [re.sub(r"[^a-z]", "", t.lower()) for t in clean(p.first).split() if re.sub(r"[^a-z]", "", t.lower())]
                if orig_toks and p_last_toks and orig_toks[0] == p_last_toks[0] and (not p_first_toks or orig_toks[0] != p_first_toks[0]):
                    votes["reversed"] += 1
                else:
                    votes["normal"] += 1
            existing.first = p.first
            existing.last = p.last
            if p.middle_name:
                existing.middle_name = p.middle_name
            existing._from_combined_name = False
            new_nk = name_key(existing.first, existing.last)
            if new_nk:
                st.by_name.setdefault(new_nk, [])
                if existing not in st.by_name[new_nk]:
                    st.by_name[new_nk].append(existing)
                if existing.dob:
                    st.by_nd[(new_nk, existing.dob)] = existing

        # When an explicit elected medical row merges into an employee who previously only had
        # unelected/waived offer rows, let the active elected coverage/plan/premium win cleanly.
        if (
            p.coverage in ("EE", "ES", "EC", "FAM", "EF", "COUPLE")
            and p.plan
            and (not existing.coverage or existing.coverage in ("WO", "NE", "WP", "RC"))
        ):
            existing.coverage = p.coverage
            existing.plan = p.plan
            if p.premium is not None:
                existing.premium = p.premium
            existing.waive_reason = ""
            existing.notes = [
                (nt, nr) for nt, nr in (existing.notes or [])
                if "medical coverage termination" not in str(nt).lower()
            ]

        _fill(existing, first=p.first, last=p.last, preferred_first=p.preferred_first,
              middle_name=p.middle_name, aliases=p.aliases, gender=p.gender, dob=p.dob, zip=p.zip,
              coverage=p.coverage, cobra=p.cobra, plan=p.plan, premium=p.premium,
              sub_id=p.sub_id, hire_date=p.hire_date, effective_date=p.effective_date, salary=p.salary,
              job_title=p.job_title, worker_category=p.worker_category,
              eligibility_class=p.eligibility_class, position_status=p.position_status,
              waive_reason=p.waive_reason)
        # Non-destructively merge extra contact fields (email/phone) from raw_data across multi-file censuses
        if isinstance(getattr(p, "raw_data", None), dict):
            if not isinstance(getattr(existing, "raw_data", None), dict):
                existing.raw_data = {}
            for _rk in ("email", "employee_email", "work_email", "phone", "employee_phone"):
                if not existing.raw_data.get(_rk) and p.raw_data.get(_rk):
                    existing.raw_data[_rk] = p.raw_data[_rk]
            # Also copy email/phone cells from p.raw_data["row"] if existing lacks an explicit email/phone
            _p_row = p.raw_data.get("row")
            if isinstance(_p_row, dict) and (not existing.raw_data.get("email") or not existing.raw_data.get("phone")):
                for _ck, _cv in _p_row.items():
                    _ck_l = str(_ck).strip().lower()
                    _cv_s = clean(_cv)
                    if not _cv_s:
                        continue
                    if not existing.raw_data.get("email") and "email" in _ck_l and "@" in _cv_s:
                        existing.raw_data["email"] = _cv_s
                    elif not existing.raw_data.get("phone") and "phone" in _ck_l and sum(ch.isdigit() for ch in _cv_s) >= 7:
                        existing.raw_data["phone"] = _cv_s
        if not existing.salary and p.salary:
            existing.salary = p.salary
        if not existing.dob and p.dob:
            existing.notes = [n for n in existing.notes if n[0] != "Missing Date of Birth"]
        if not existing.hire_date and p.hire_date:
            existing.notes = [n for n in existing.notes if n[0] != "Missing Hire Date"]
        if p.sub_id and p.sub_id not in st.by_id:
            st.by_id[p.sub_id] = existing
        if nk and existing not in st.by_name.get(nk, []):
            st.by_name.setdefault(nk, []).append(existing)
        return existing

    # Guard 1 + Guard 2: Never let unmatched sparse/fractured PDF rows (blank DOB & Gender)
    # or obvious non-person legend/single-letter rows create brand-new employees when
    # structured spreadsheet census files have already populated canonical employees.
    from rules.s09_s21_status_precedence import should_block_sparse_pdf_new_employee
    if should_block_sparse_pdf_new_employee(
        p,
        source_ext=st.current_doc_ext,
        has_spreadsheet_employees=st.has_spreadsheet_employees,
    ):
        log.info(
            "Skipping unmatched sparse/non-person row '%s %s' from %s (ext=%s, dob=%r, gender=%r, spreadsheet_emps=%s)",
            p.first, p.last, fname, st.current_doc_ext, p.dob, p.gender, st.has_spreadsheet_employees,
        )
        return p

    if not p.record_id:
        p.record_id = _next_record_id(st)
    st.census.raw_employee_rows += 1
    st.files_of[id(p)] = {fname}
    st.tables_of[id(p)] = {(fname, tname)}
    st.med_tables_of[id(p)] = set() if is_non_med else {(fname, tname)}
    st.employees.append(p)
    st.census.people.append(p)
    if p.sub_id:
        st.by_id[p.sub_id] = p
    st.by_nd[(nk, p.dob)] = p
    st.by_name.setdefault(nk, []).append(p)
    return p


def _plan_matches_anchor(plan_name: str, anchored_plans: set[str]) -> bool:
    """Return True if plan_name matches any anchored medical plan (exact or core alphanumeric token)."""
    p_low = clean(plan_name).lower().strip()
    if not p_low:
        return False
    if p_low in anchored_plans:
        return True
    p_tokens = {
        t for t in re.findall(r"[a-z0-9]{4,}", p_low)
        if not t.isdigit() and t not in ("base", "buyup", "buy", "plan", "option", "choice", "plus", "core", "select")
    }
    for anc in anchored_plans:
        anc_low = clean(anc).lower().strip()
        if not anc_low:
            continue
        if anc_low in p_low or p_low in anc_low:
            return True
        anc_tokens = {
            t for t in re.findall(r"[a-z0-9]{4,}", anc_low)
            if not t.isdigit() and t not in ("base", "buyup", "buy", "plan", "option", "choice", "plus", "core", "select")
        }
        if p_tokens and anc_tokens and (p_tokens & anc_tokens):
            return True
    return False


def _looks_like_medical_plan_design(plan_name: str) -> bool:
    """Return True if plan_name carries structural medical plan design tokens or carrier medical model patterns."""
    p_low = clean(plan_name).lower().strip()
    if not p_low:
        return False
    med_signals = (
        "ppo", "pos", "cpos", "cposii", "hmo", "epo", "oaas", "oap", "afa", "sgp", "awh",
        "open access", "hdhp", "cdhp", "copay", "coinsurance", "deductible", "medical", "hsa",
    )
    if any(s in p_low for s in med_signals):
        return True
    # Carrier medical plan code pattern (e.g. E2000i8022B, PROE250020i7024B)
    if re.search(r"\b[a-z]{1,5}\d{3,6}[a-z]\d{3,5}[a-z]?\b", p_low):
        return True
    return False


def _infer_table_benefit_lines(body_df: pd.DataFrame, hdr: Header, st: _State) -> bool:
    """Pre-scan table to infer plan->benefit mappings and enforce the 1-Employee-1-Medical-Plan Invariant.

    Returns True if the table is a stacked multi-benefit table (same employee appears on multiple plan rows).
    """
    cols = hdr.columns
    if "plan" not in cols and "plan_type" not in cols and "plan_category" not in cols:
        return False

    emp_row_counts: dict[str, int] = {}
    emp_plans: dict[str, list[tuple[str, str]]] = {}

    for _, series in body_df.iterrows():
        r = _Row(hdr, series)
        pt_val = r.t("plan_type") if "plan_type" in cols else (r.t("plan_category") if "plan_category" in cols else "")
        p_val = r.t("plan") if "plan" in cols else ""
        if p_val and not is_non_enrollment_plan_text(p_val) and p_val.strip().upper() not in ("NA", "N/A", "NONE", "WAIVED", "WAIVE", "DECLINE", "DECLINED", "OPT OUT"):
            if _is_non_medical(p_val, pt_val):
                st.inferred_non_med_plans.add(p_val.strip().lower())
            elif pt_val and any(w in pt_val.lower() for w in ("medical", "health", "med")):
                st.anchored_medical_plans.add(p_val.strip().lower())

        rel_raw = r.t("relationship") if "relationship" in cols else ""
        rel = std_relationship(rel_raw) if rel_raw else "EE"
        if rel not in ("", "EE"):
            continue
        ef, el = _names(r)
        emp_key = r.t("sub_id") or f"{ef.strip().lower()}|{el.strip().lower()}"
        if not emp_key or emp_key == "|":
            continue
        emp_row_counts[emp_key] = emp_row_counts.get(emp_key, 0) + 1
        if p_val or pt_val:
            emp_plans.setdefault(emp_key, []).append((p_val.strip(), pt_val.strip()))

    is_stacked = False
    # Enforce 1-Employee-1-Medical-Plan Invariant across co-occurring plans for the same employee
    for emp_key, pairs in emp_plans.items():
        distinct_plans = {
            p for p, _ in pairs
            if p and not is_non_enrollment_plan_text(p)
            and p.upper() not in ("NA", "N/A", "NONE", "WAIVED", "WAIVE", "DECLINE", "DECLINED", "OPT OUT")
        }
        distinct_pts = {pt.lower() for _, pt in pairs if pt}
        if len(distinct_plans) > 1 or len(distinct_pts) > 1:
            is_stacked = True
        if len(distinct_plans) <= 1:
            continue
        # Identify which of this employee's plans is their single Medical plan
        med_candidates = set()
        for p, pt in pairs:
            p_low = p.lower()
            if p_low in st.inferred_non_med_plans or _is_non_medical(p, pt):
                continue
            if (
                (pt and any(w in pt.lower() for w in ("medical", "health", "med")))
                or _plan_matches_anchor(p, st.anchored_medical_plans)
                or _looks_like_medical_plan_design(p)
            ):
                med_candidates.add(p_low)

        if len(med_candidates) == 1:
            st.anchored_medical_plans.update(med_candidates)
            for p in distinct_plans:
                if p.lower() not in med_candidates:
                    st.inferred_non_med_plans.add(p.lower())

    return is_stacked


# ------------------------------------------------------------ table parse ---
def _parse_table(
    doc: RawDoc,
    tname: str,
    df: pd.DataFrame,
    st: _State,
    force_llm_remap: bool = False,
    blueprint_schema: Any = None,
    superseded_draft: bool = False,
) -> bool:
    if any(w in tname.lower() for w in ["note", "company", "info", "summary", "population"]):
        for _, row in df.iterrows():
            text_vals = [clean(v) for v in row.dropna() if clean(v)]
            if text_vals:
                st.census.census_notes.append(" | ".join(text_vals))
    if _is_non_census_or_example_sheet(tname, df):
        return False

    hdr = detect_header(
        df,
        force_llm_remap=force_llm_remap,
        file_name=doc.name,
        blueprint_schema=blueprint_schema,
    )
    if not hdr:
        return False
    cols = hdr.columns
    has_name = any(k in cols for k in ("first_name", "last_name", "full_name", "dep_first", "dep_last", "dep_full"))
    if not has_name:
        return False
    # invoice-looking tables (premium + plan but no dob/coverage) are not census tables
    if "premium" in cols and "dob" not in cols and "coverage" not in cols and not hdr.wide_deps:
        return False
    # lookup/dropdown validation grids with only 'dep_full' and no demographic/employee columns are not census tables
    if ("dep_full" in cols and "dep_first" not in cols and "dep_last" not in cols
            and not any(k in cols for k in ("dob", "dep_dob", "gender", "dep_gender", "relationship",
                                            "first_name", "last_name", "full_name",
                                            "emp_first", "emp_last", "emp_full", "sub_id"))):
        return False
    # Attestation / ownership tables (e.g. 'Owner/Controller?' with no dob/coverage/plan/hire) are not census tables
    if any(re.search(r"\b(owner\s*/\s*controller|beneficial\s*owner)\b", str(lab), re.I) for lab in hdr.labels):
        if not any(k in cols for k in ("dob", "gender", "coverage", "plan", "hire_date", "salary")):
            return False

    st.has_cov_col |= "coverage" in cols
    st.has_hire_col |= "hire_date" in cols
    dep_listing = any(k in cols for k in ("dep_first", "dep_last", "dep_full"))
    # Detect HR-only 'Employee Dependents Report' PDFs (no coverage/plan/premium columns, often overprint bold text)
    # when structured spreadsheet medical census & dependents are already parsed: skip polluting medical dependents.
    _is_hr_dep_report_pdf = bool(
        st.current_doc_ext == ".pdf"
        and re.search(r"employee\s+dependents?\s+report", f"{doc.name} {(doc.text or '')[:800]}", re.I)
        and not any(k in cols for k in ("coverage", "plan", "premium", "er_cost", "ee_cost"))
    )
    if _is_hr_dep_report_pdf and st.has_spreadsheet_employees and st.saw_dependent_source:
        log.info("Skipping HR-only '%s' PDF table (structured spreadsheet medical dependents already parsed)", doc.name)
        return True

    # Detect multi-offer benefit census sheets where each employee has multiple offer rows
    # (blank tier & blank premium on unelected/waived offers, populated tier + premium on the elected row).
    # Works BOTH when deterministic mapping puts tiers in 'plan_type' AND when LLM/Blueprint already mapped them to 'coverage'.
    is_multi_offer_sheet = False
    body_df = body(df, hdr)
    if "plan_type" in cols and not body_df.empty:
        _pt_ci = cols["plan_type"]
        _pt_vals = [clean(v) for v in body_df.iloc[:, _pt_ci].tolist() if not is_blank(v)] if _pt_ci < body_df.shape[1] else []
        _tier_pt_hits = sum(1 for v in _pt_vals if std_coverage(v) in ("EE", "ES", "EC", "FAM", "EF"))
        _cov_all_blank = True
        if "coverage" in cols and cols["coverage"] < body_df.shape[1]:
            _cov_all_blank = not any(not is_blank(v) for v in body_df.iloc[:, cols["coverage"]].tolist())
        if _tier_pt_hits >= 2 and _cov_all_blank and _tier_pt_hits >= 0.5 * max(1, len(_pt_vals)):
            is_multi_offer_sheet = True
            cols["coverage"] = cols.pop("plan_type")
            st.has_cov_col = True
            log.info("Detected multi-offer benefit census sheet '%s' in %s (promoted Plan Type -> coverage; skipping unelected offer rows)", tname, doc.name)
    if not is_multi_offer_sheet and "coverage" in cols and "plan" in cols and not body_df.empty:
        _cov_ci = cols["coverage"]
        _pl_ci = cols["plan"]
        _id_ci = cols.get("sub_id")
        if _cov_ci < body_df.shape[1] and _pl_ci < body_df.shape[1]:
            _cov_col_vals = [clean(v) for v in body_df.iloc[:, _cov_ci].tolist()]
            _pl_col_vals = [clean(v) for v in body_df.iloc[:, _pl_ci].tolist()]
            _active_cov_cnt = sum(1 for v in _cov_col_vals if std_coverage(v) in ("EE", "ES", "EC", "FAM", "EF"))
            _blank_cov_with_plan_cnt = sum(1 for c_v, p_v in zip(_cov_col_vals, _pl_col_vals) if not c_v and p_v)
            _repeated_ids = False
            if _id_ci is not None and _id_ci < body_df.shape[1]:
                _id_vals = [clean(v) for v in body_df.iloc[:, _id_ci].tolist() if not is_blank(v)]
                if _id_vals and len(_id_vals) >= len(set(_id_vals)) * 2:
                    _repeated_ids = True
            if _active_cov_cnt >= 2 and _blank_cov_with_plan_cnt >= 3 and _repeated_ids:
                is_multi_offer_sheet = True
                log.info("Detected multi-offer benefit census sheet '%s' in %s (coverage already mapped; skipping unelected offer rows)", tname, doc.name)

    # A table that carries plan / eligibility-class structure is a benefit-eligibility roster:
    # it enumerates the population the plan actually covers, so absence from it is meaningful.
    is_roster = any(k in cols for k in ("eligibility_class", "plan", "plan_type")) or is_multi_offer_sheet
    # Detect sheet-level Part-Time / Non-Benefits-Eligible tabs (e.g. "Active part time not Ben eligib" or Selection Criteria = "Type Class 'Part-Time'")
    _sel_crit_col = next((idx for idx, lab in enumerate(hdr.labels) if "selectioncriteria" in norm_key(lab)), None)
    _sheet_pt_re = re.compile(r"part[\s\-]*time|not\s+ben(?:efits?)?\s+elig", re.I)
    _sheet_is_pt = bool(_sheet_pt_re.search(tname or ""))
    fname = doc.name
    last_emp: Optional[Person] = None
    used = False
    is_stacked_multi_benefit = _infer_table_benefit_lines(body_df, hdr, st)
    med_col_indices = [
        idx for idx, lab in enumerate(hdr.labels)
        if norm_key(lab).startswith("medical")
        and any(w in norm_key(lab) for w in ("plan", "coverage", "effective", "tier", "option", "elected", "marketing"))
        and "waive" not in norm_key(lab)
        and "term" not in norm_key(lab)
    ]
    anc_col_indices = [
        idx for idx, lab in enumerate(hdr.labels)
        if norm_key(lab).startswith(("dental", "vision", "life", "std", "ltd", "accident", "critical", "disability"))
        and any(w in norm_key(lab) for w in ("plan", "coverage", "effective", "tier", "option", "elected", "marketing"))
        and "term" not in norm_key(lab)
    ]
    is_wide_multi_benefit = bool(med_col_indices and anc_col_indices)

    # Universal structural guard #1: detect a sequential 1, 2, 3... row-index column in the
    # leading columns (0 or 1). When present, any unnumbered leading rows BEFORE index '1'
    # (such as blank-template sample/example blocks) are structurally excluded without relying
    # on a hardcoded list of fake names.
    _seq_col: Optional[int] = None
    _seq_start_pos: Optional[int] = None
    _body_rows = list(body_df.iterrows())
    for _cand_c in range(min(2, len(hdr.labels))):
        if _cand_c in set(cols.values()):
            continue
        _nums: list[tuple[int, int]] = []
        for _pos, (_, _ser) in enumerate(_body_rows[:40]):
            if _cand_c >= len(_ser):
                continue
            _v_str = clean(_ser.iloc[_cand_c])
            if re.fullmatch(r"\d+(?:\.0+)?", _v_str):
                _nums.append((_pos, int(float(_v_str))))
        # Require at least 3 consecutive integers starting at 1 (1, 2, 3)
        for _idx_i in range(len(_nums) - 2):
            if (
                _nums[_idx_i][1] == 1
                and _nums[_idx_i + 1][1] == 2
                and _nums[_idx_i + 2][1] == 3
            ):
                _seq_col = _cand_c
                _seq_start_pos = _nums[_idx_i][0]
                break
        if _seq_col is not None:
            break

    _PROMPT_CELL_RE = re.compile(
        r"^(?:please\s+(?:provide|select|enter|choose|include|list|specify|type|fill)|"
        r"select\s+from\s+(?:the\s+)?dropdown|mm/dd/yyyy|dd/mm/yyyy|yyyy-mm-dd|"
        r"permanent\s+address|legal\s+name|first\s+name|last\s+name)$",
        re.I,
    )
    _PLACEHOLDER_SURNAMES = {"sample", "template", "example", "census", "placeholder", "dummy"}

    # Detect explicit report/export as-of date from pre-header metadata rows or leading document text
    # (used strictly to evaluate dedicated Coverage Termination Date columns without relying on today()).
    _table_as_of_date: Optional[_dt.date] = None
    if "coverage_end_date" in cols:
        _as_of_re = re.compile(
            r"(?:created\s+by\b[^\n]{0,80}?\bon\s+|"
            r"(?:report|run|export|generated|printed|as\s+of|census)\s*(?:date|on)?\s*[:\-]?\s*)"
            r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})",
            re.I,
        )
        _pre_lines: list[str] = []
        for _pre_i in range(min(hdr.row_idx, len(df))):
            _pre_vals = [clean(v) for v in df.iloc[_pre_i].tolist() if clean(v)]
            if _pre_vals:
                _pre_lines.append(" ".join(_pre_vals))
        _pre_blob = "\n".join(_pre_lines) + "\n" + ((doc.text or "")[:2000])
        _m_asof = _as_of_re.search(_pre_blob)
        if _m_asof:
            _table_as_of_date = parse_date(_m_asof.group(1))

    for _row_pos, (_, series) in enumerate(_body_rows):
        r = _Row(hdr, series)
        non_empty = [clean(v) for v in series.tolist() if clean(v)]
        if not non_empty:
            continue

        # Skip unnumbered or zero-indexed leading template/example rows above sequential row #1
        if _seq_start_pos is not None and _row_pos < _seq_start_pos:
            _idx_cell = clean(series.iloc[_seq_col]) if (_seq_col is not None and _seq_col < len(series)) else ""
            if not (re.fullmatch(r"\d+(?:\.0+)?", _idx_cell) and int(float(_idx_cell)) >= 1):
                continue

        # Universal structural guard #2: skip instructional / form-prompt sub-header rows
        # (e.g. "Please provide each person's legal name | Please select from the dropdown | mm/dd/yyyy")
        _prompt_hits = sum(1 for _v in non_empty if _PROMPT_CELL_RE.search(_v))
        if _prompt_hits >= 2:
            continue

        # Filter template example / sample rows (e.g. 'Ex', 'Example', 'Sample' in leading cells or column A/B)
        first_non_empty = non_empty[0].lower() if non_empty else ""
        if first_non_empty in ("ex", "example", "sample", "eg", "e.g.", "ex.", "example:"):
            continue
        if any(clean(series.iloc[c]).lower() in ("ex", "example", "sample", "eg", "e.g.", "ex.", "example:")
               for c in range(min(4, len(series)))):
            continue
        # Guard against template placeholder surnames paired with generic 'Plan 1'/'Plan 2' or blank plan
        if "last_name" in cols:
            _ln_chk = clean(r.g("last_name")).lower()
            _pl_chk = clean(r.g("plan")).lower() if "plan" in cols else ""
            if _ln_chk in _PLACEHOLDER_SURNAMES and (not _pl_chk or re.fullmatch(r"plan\s*\d+", _pl_chk)):
                continue
        joined = " ".join(v.lower() for v in non_empty)
        if joined.startswith(("total", "totals", "grand total", "count", "subtotal", "ztotal")):
            # If no subsequent row in this table has a valid DOB or gender, this is a trailing
            # Totals/footer section (e.g. summary counts + instructions below Totals): archive
            # trailing notes and stop parsing so prose lines are never ingested as employees.
            has_later_person = False
            for _, _fut_ser in _body_rows[_row_pos + 1:]:
                _fr = _Row(hdr, _fut_ser)
                if ("dob" in cols and parse_date(_fr.g("dob"))) or ("gender" in cols and std_gender(_fr.t("gender")) in ("M", "F")):
                    has_later_person = True
                    break
            if not has_later_person:
                for _, _fut_ser in _body_rows[_row_pos + 1:]:
                    _fne = [clean(v) for v in _fut_ser.tolist() if clean(v)]
                    if _fne:
                        st.census.census_notes.append(" | ".join(_fne))
                break
            continue
        if _DISCLAIMER_WORDS.search(joined) and len(non_empty) <= 3:
            st.census.census_notes.append(" | ".join(non_empty))
            continue

        pt_val = r.t("plan_type") if "plan_type" in cols else (r.t("plan_category") if "plan_category" in cols else "")
        p_val = r.t("plan") if "plan" in cols else ""
        cov_hdr_low = _col_label(r, "coverage").lower() if "coverage" in cols else ""
        cov_std_row = std_coverage(r.g("coverage")) if "coverage" in cols else ""
        # If the table has an explicit 'Medical Coverage Tier' column with an active medical tier (EE/ES/EC/FAM)
        # and no multi-benefit 'plan_type' column, a stray ancillary word like 'Dental' in the optional plan-name cell
        # must not turn an enrolled medical employee into a non-medical-only waiver.
        if (
            not pt_val
            and not is_stacked_multi_benefit
            and "medical" in cov_hdr_low
            and cov_std_row in ("EE", "ES", "EC", "FAM")
            and p_val
            and _is_non_medical(p_val, "")
        ):
            p_val = ""
        is_non_med = bool(
            ((pt_val or p_val) and _is_non_medical(p_val, pt_val))
            or (p_val and p_val.strip().lower() in st.inferred_non_med_plans)
        )
        if is_wide_multi_benefit and not is_non_med:
            has_med_col_data = any(
                c < len(series) and not is_blank(series.iloc[c])
                and clean(series.iloc[c]).lower() not in ("none", "n/a", "na", "waived", "declined")
                for c in med_col_indices
            )
            has_anc_col_data = any(
                c < len(series) and not is_blank(series.iloc[c])
                and clean(series.iloc[c]).lower() not in ("none", "n/a", "na", "waived", "declined")
                for c in anc_col_indices
            )
            if not has_med_col_data and has_anc_col_data:
                is_non_med = True
        has_benefit_lines = bool(
            dep_listing or is_stacked_multi_benefit or is_wide_multi_benefit
            or "plan_type" in cols or "plan_category" in cols
            or ("plan" in cols and "premium" in cols)
        )
        cov_assoc = {
            "file": fname,
            "table": tname,
            "plan_type": pt_val or ("Non-Medical" if is_non_med else ("Medical" if p_val else "Census")),
            "plan": p_val,
            "tier": clean(r.g("coverage")) if "coverage" in cols else "",
            "is_medical": not is_non_med,
        }
        if dep_listing:
            # Table has dependent columns (dep_first, dep_last, etc.)
            ef, el = _names(r)
            dfirst, dlast = _names(r, "dep_first", "dep_last", "dep_full")
            rel_raw = r.t("relationship")
            rel_std = std_relationship(rel_raw) if rel_raw else ""
            is_dep_row = bool(dfirst or dlast or rel_std in {"SP", "CH", "DP"})
            demo_is_employee = not is_dep_row

            if not (ef or el) and any(k in cols for k in ("emp_first", "emp_last", "emp_full")):
                ef, el = _names(r, "emp_first", "emp_last", "emp_full")

            is_same_person_as_dep = bool(dfirst and dlast and name_key(ef, el) == name_key(dfirst, dlast))
            canon = None
            if (ef or el) and not is_same_person_as_dep:
                emp_dob = r.g("emp_dob") if "emp_dob" in cols else (r.g("dob") if (demo_is_employee or "dep_dob" in cols) else None)
                emp_gender = r.t("emp_gender") if "emp_gender" in cols else (r.t("gender") if (demo_is_employee or "dep_gender" in cols) else "")
                values = {"gender": emp_gender,
                          "gender_candidates": r.gender_candidates(is_dep=False, demo_is_employee=(demo_is_employee or "dep_gender" in cols), source_file=fname),
                          "dob": emp_dob, "zip": r.g("zip"),
                          "address": r.t("address") if "address" in cols else "",
                          "preferred_first": r.t("preferred_first") if "preferred_first" in cols else "",
                          "middle_name": r.t("middle_name") if "middle_name" in cols else "",
                          "hire": r.g("hire_date"), "status": r.g("status"), "salary": r.g("salary")}
                values.update(_eligibility_vals(r))
                _row_sel_crit = clean(series.iloc[_sel_crit_col]) if (_sel_crit_col is not None and _sel_crit_col < len(series)) else ""
                if (_sheet_is_pt or (_row_sel_crit and _sheet_pt_re.search(_row_sel_crit))) and not values.get("worker_category"):
                    values["worker_category"] = "PT"
                if not is_non_med:
                    prem = r.g("premium")
                    if prem is None and ("ee_cost" in cols or "er_cost" in cols):
                        ee_c = to_money(r.g("ee_cost")) or 0.0
                        er_c = to_money(r.g("er_cost")) or 0.0
                        if ee_c > 0 or er_c > 0:
                            prem = round(ee_c + er_c, 2)
                    values.update({"coverage": r.g("coverage"), "cobra": r.g("cobra"),
                                   "plan": r.g("plan"), "premium": prem, "effective_date": r.g("effective_date"),
                                   "salary": r.g("salary"), "coverage_header": _col_label(r, "coverage")})
                p_emp = Person("EE", ef, el, source=fname, sub_id=r.t("sub_id"), rel_raw="EE")
                p_emp.record_id = _next_record_id(st)
                p_emp.raw_data = {"file": fname, "table": tname, "row": series.to_dict(), "headers": list(hdr.labels)}
                p_emp.coverage_associations.append(dict(cov_assoc))
                _standardise(p_emp, values, True, st)
                canon = _register_employee(p_emp, fname, st, is_dep_listing=True, tname=tname, is_non_med=is_non_med)
                canon.benefit_roster = canon.benefit_roster or is_roster
                last_emp = canon
                used = True
            elif (ef or el) and is_same_person_as_dep:
                canon = last_emp

            raw_dep_str = f"{r.t('dep_first')} {r.t('dep_last')} {r.t('dep_full')}".strip()
            if _is_masked_or_empty(dfirst) and _is_masked_or_empty(dlast):
                if raw_dep_str:
                    st.census.masked_dependent_slots.append({
                        "file": fname, "table": tname, "employee": f"{ef} {el}".strip(),
                        "raw_value": raw_dep_str, "reason": "MASKED_PLACEHOLDER",
                    })
            elif dfirst or dlast or is_dep_row:
                p = Person("CH", dfirst, dlast, source=fname, rel_raw=rel_raw)
                p.record_id = _next_record_id(st)
                p.raw_data = {"file": fname, "table": tname, "row": series.to_dict(), "headers": list(hdr.labels)}
                p.coverage_associations.append(dict(cov_assoc))
                if demo_is_employee:
                    d_gender = r.t("dep_gender") if "dep_gender" in cols else ""
                    d_dob = r.g("dep_dob") if "dep_dob" in cols else None
                else:
                    d_gender = r.t("dep_gender") or r.t("gender")
                    d_dob = r.g("dep_dob") if r.g("dep_dob") is not None else r.g("dob")
                d_gcands = r.gender_candidates(is_dep=True, demo_is_employee=demo_is_employee, source_file=fname)
                _standardise(p, {"gender": d_gender, "gender_candidates": d_gcands, "dob": d_dob, "zip": r.g("zip"),
                                 "address": r.t("address") if "address" in cols else ""}, False, st)
                rel = std_relationship(rel_raw)
                if rel in {"SP", "CH", "DP"}:
                    p.role = rel
                else:
                    p.role = "CH"
                    p.note("Missing Dependent Relationship" if not rel_raw else
                           f"Unrecognised Relationship: '{rel_raw}'", red=True)
                emp_ref = name_key(ef, el) or name_key(*split_full_name(r.t("emp_full")))
                ref = _DepRef(p, sub_id=r.t("sub_id"), emp_key=emp_ref, positional=last_emp,
                              file=fname, table=tname, is_non_med=is_non_med,
                              plan_type=pt_val, plan=p_val, coverage_tier=clean(r.g("coverage")))
                st.dep_refs.append(ref)
                if not is_non_med:
                    st.census.raw_dependent_rows += 1
                    st.saw_dependent_source = True
                used = True
            continue

        first, last = _names(r)
        if not (first or last):
            continue
        # Universal Section 8.1 / 10.1 prose & section-banner guard: reject single-cell section
        # dividers, summary lines, or instructions (e.g. "— Active W-2 employees NOT on ... —",
        # "How to complete this census", "Sources: ...") that lack person demographics.
        _has_any_demo = bool(
            ("dob" in cols and parse_date(r.g("dob")))
            or ("gender" in cols and std_gender(r.t("gender")) in ("M", "F"))
            or ("relationship" in cols and std_relationship(r.t("relationship")) in {"EE", "SP", "CH", "DP"})
            or ("coverage" in cols and std_coverage(r.g("coverage")))
        )
        if not _has_any_demo and (not (first and last) or len(non_empty) == 1):
            _cand_txt = f"{first} {last}".strip()
            if (
                re.search(r"[—–\|:=;\(\)]", _cand_txt)
                or len(_cand_txt.split()) >= 4
                or _cand_txt.endswith((".", "—", "–", ":"))
                or not is_valid_person_name(_cand_txt)
            ):
                st.census.census_notes.append(" | ".join(non_empty))
                continue
        rel_raw = r.t("relationship")
        rel = std_relationship(rel_raw) if "relationship" in cols else "EE"
        # When primary relationship column is generic ('Dependent'), read secondary Relation Description ('SPOUSE'/'CHILD')
        if "dep_relationship" in cols and (rel in ("?", "") or clean(rel_raw).lower() in ("dependent", "dep")):
            dep_rel_raw = r.t("dep_relationship")
            if dep_rel_raw:
                dep_rel_std = std_relationship(dep_rel_raw)
                if dep_rel_std in ("SP", "CH", "DP"):
                    rel_raw = dep_rel_raw
                    rel = dep_rel_std
        _rel_cov_typo = ""
        _rel_worker_cat = ""
        if "relationship" in cols and rel_raw and not rel:
            # Dynamic guard: if the client or LLM Blueprint mapped a FT/PT column (e.g. 'Member Type'
            # holding 'Full Time' / 'Part Time') to 'relationship', treat the row as Employee (EE)
            # and forward the value to worker_category rather than coercing it into an unassigned dependent.
            if re.match(
                r"^(?:full[\s\-]*time|part[\s\-]*time|ft|pt|hourly|salaried|salary|"
                r"seasonal|temporary|temp|contractor|1099|intern|active|exempt|non[\s\-]*exempt)(?:\s*\(.*\))?$",
                clean(rel_raw),
                re.I,
            ):
                rel = "EE"
                _rel_worker_cat = clean(rel_raw)
            else:
                # Dynamic guard: if the client accidentally entered a coverage tier/status code
                # (e.g. EC, ES, FAM, EF, WO, WP, NE, RC) in the Relationship column, treat the
                # row as an Employee (EE) rather than coercing it into a Child (CH) dependent.
                _rel_nk = norm_key(rel_raw)
                _COVERAGE_CODES_IN_REL = {
                    "es", "ec", "fam", "ef", "wo", "wp", "ne", "rc",
                    "employeeonly", "employeespouse", "employeeandspouse", "employeeplusspouse",
                    "employeechild", "employeechildren", "employeeandchild", "employeeandchildren",
                    "employeepluschild", "employeepluschildren", "employeefamily", "employeefam",
                    "family", "waived", "waive", "waitingperiod", "noteligible", "refused",
                }
                if _rel_nk in _COVERAGE_CODES_IN_REL:
                    rel = "EE"
                    _rel_cov_typo = std_coverage(rel_raw)
                else:
                    rel = "?"            # present but unrecognised -> treated as a dependent w/o relationship
        if "relationship" in cols and not rel_raw:
            rel = "EE"

        # Check job title / position for stacked dependent relationships (Section 8.1B / 9.5)
        job_val = r.t("job_title") if "job_title" in cols else ""
        rel_from_job = std_relationship(job_val) if job_val else ""
        if rel_from_job in ("SP", "CH", "DP"):
            rel = rel_from_job

        # Mis-tagged Employee Guard: if the relationship column accidentally tags a row as Spouse/Child/DP
        # (e.g. 'Spouse of Employee'), but the row carries explicit adult employee employment attributes
        # (non-relationship Job Title + Salary/HireDate/WorkerCategory) and does NOT match the preceding
        # employee's household (different surname & different ZIP, or preceding employee already has a spouse),
        # promote the row to Employee (EE) with a clarification note so it is neither dropped nor attached
        # as a duplicate spouse to an unrelated employee.
        _promoted_from_dep_tag = ""
        if rel in ("SP", "CH", "DP") and job_val and not rel_from_job:
            _sal_val = to_money(r.g("salary")) if "salary" in cols else None
            _has_emp_attrs = bool(
                (_sal_val is not None and _sal_val > 0)
                or ("hire_date" in cols and parse_date(r.g("hire_date")))
                or ("worker_category" in cols and clean(r.g("worker_category")))
            )
            _cand_dob = parse_date(r.g("dob")) if "dob" in cols else None
            _is_minor = bool(
                _cand_dob and ((_dt.date.today().year - _cand_dob.year) < 18)
            )
            if _has_emp_attrs and not _is_minor:
                _row_zip5 = (std_zip(r.g("zip")) or "")[:5] if "zip" in cols else ""
                _row_ln_a = re.sub(r"[^a-z]", "", last.lower())
                _prev_zip5 = (last_emp.zip or "")[:5] if last_emp else ""
                _prev_ln_a = re.sub(r"[^a-z]", "", (last_emp.last or "").lower()) if last_emp else ""
                _same_hh_prev = bool(
                    last_emp
                    and ((_row_ln_a and _row_ln_a == _prev_ln_a) or (_row_zip5 and _row_zip5 == _prev_zip5))
                )
                if not _same_hh_prev:
                    _promoted_from_dep_tag = rel_raw or rel
                    rel = "EE"

        if "relationship" not in cols and rel not in ("SP", "CH", "DP"):
            cov_val = clean(r.g("coverage")) if "coverage" in cols else ""
            is_emp_dep_col = any("dependent" in lab.lower() for lab in hdr.labels[:3])
            row_dob = parse_date(r.g("dob"))
            existing_emp_matches = _match_employee_by_name(st, first, last)
            matches_existing_emp_identity = any(
                (not row_dob or not e_m.dob or row_dob == e_m.dob)
                for e_m in existing_emp_matches
            )
            has_emp_evidence = bool(
                r.g("hire_date") or r.g("salary") or (r.g("job_title") and not rel_from_job) or
                r.g("worker_category") or r.g("position_status") or r.t("sub_id") or
                matches_existing_emp_identity
            )
            has_dep_demo = bool(r.g("dob") or r.t("gender") or is_emp_dep_col)
            row_plan = clean(r.g("plan")) if "plan" in cols else ""
            plan_conflicts = bool(
                row_plan and last_emp and last_emp.plan
                and row_plan.strip().lower() not in (last_emp.plan.strip().lower(), "na", "n/a")
            )
            if (last_emp and not has_emp_evidence and has_dep_demo and not plan_conflicts
                    and (is_emp_dep_col or last_emp.coverage in ("ES", "EC", "FAM", "EF", "COUPLE"))):
                if not cov_val:
                    if last_emp.coverage == "ES":
                        rel = "SP"
                    elif last_emp.coverage in ("FAM", "EF", "FAMILY"):
                        has_sp = any(getattr(d, 'role', '') == 'SP' for d in getattr(last_emp, 'dependents', []))
                        d_dob = parse_date(r.g("dob"))
                        is_adult = d_dob and ((_dt.date.today().year - d_dob.year) >= 26)
                        rel = "SP" if (not has_sp and is_adult) else "CH"
                    else:
                        rel = "CH"

        if is_non_med and rel not in {"SP", "CH", "DP", "?"}:
            # Section 8.1C / 9.2: Register employee demographics without setting non-medical plan/coverage
            # so non-medical-only employees are retained in census and resolve to WO.
            values = {"gender": r.t("gender"),
                      "gender_candidates": r.gender_candidates(is_dep=False, demo_is_employee=True, source_file=fname),
                      "dob": r.g("dob"), "zip": r.g("zip"),
                      "relationship": rel_raw,
                      "address": r.t("address") if "address" in cols else "",
                      "preferred_first": r.t("preferred_first") if "preferred_first" in cols else "",
                      "middle_name": r.t("middle_name") if "middle_name" in cols else "",
                      "hire": r.g("hire_date"), "status": r.g("status"), "effective_date": None,
                      "salary": r.g("salary")}
            values.update(_eligibility_vals(r))
            if _rel_worker_cat and not values.get("worker_category"):
                values["worker_category"] = _rel_worker_cat
            _row_sel_crit = clean(series.iloc[_sel_crit_col]) if (_sel_crit_col is not None and _sel_crit_col < len(series)) else ""
            if (_sheet_is_pt or (_row_sel_crit and _sheet_pt_re.search(_row_sel_crit))) and not values.get("worker_category"):
                values["worker_category"] = "PT"
            p_emp = Person("EE", first, last, source=fname, sub_id=r.t("sub_id"))
            p_emp.record_id = _next_record_id(st)
            p_emp.raw_data = {"file": fname, "table": tname, "row": series.to_dict()}
            p_emp.coverage_associations.append(dict(cov_assoc))
            _standardise(p_emp, values, True, st)
            last_emp = _register_employee(p_emp, fname, st, is_dep_listing=True, tname=tname, is_non_med=True)
            last_emp.benefit_roster = last_emp.benefit_roster or is_roster
            used = True
            continue

        prem = to_money(r.g("premium")) if "premium" in cols else None
        dep_prem_val = to_money(r.g("dep_premium")) if "dep_premium" in cols else None
        ee_c = to_money(r.g("ee_cost")) or 0.0 if "ee_cost" in cols else 0.0
        er_c = to_money(r.g("er_cost")) or 0.0 if "er_cost" in cols else 0.0
        if prem is not None and dep_prem_val is not None and dep_prem_val > 0:
            prem = round(prem + dep_prem_val, 2)
        elif prem is None and (ee_c > 0 or er_c > 0):
            prem = round(ee_c + er_c, 2)
        elif prem is not None and (ee_c > 0 or er_c > 0) and (ee_c + er_c) > prem + 0.01:
            # Employee-only premium column vs total ER+EE monthly contribution: prefer full tier total
            prem = round(ee_c + er_c, 2)
        is_dep_row = rel in {"SP", "CH", "DP", "?"}
        # On multi-offer benefit sheets, rows with blank elected tier AND no premium are unelected plan offers:
        # preserve demographics & Waive Reason, but never lock in an unelected offered plan or mark active.
        _is_unelected_offer = False
        if is_multi_offer_sheet:
            _row_elected_tier = std_coverage(r.g("coverage"))
            if is_dep_row:
                if _row_elected_tier not in ("EE", "ES", "EC", "FAM", "EF"):
                    continue
            elif _row_elected_tier not in ("EE", "ES", "EC", "FAM", "EF") and not (prem and prem > 0):
                _is_unelected_offer = True
        # Section 9 & 21: honor a dedicated Coverage Termination Date / Coverage End Date on medical rows
        # when strictly prior to the census report/export as-of date.
        # - Terminated dependent medical rows are skipped (not active covered dependents).
        # - Terminated employee medical rows with an active tier leave coverage & plan blank
        #   (Coverage Not Determined) with a confirmation note rather than counting as actively enrolled.
        _cov_end_dt = parse_date(r.g("coverage_end_date")) if ("coverage_end_date" in cols and not is_non_med) else None
        _is_terminated_med_cov = bool(
            _cov_end_dt is not None
            and _table_as_of_date is not None
            and _cov_end_dt < _table_as_of_date
            and not is_non_med
        )
        if _is_terminated_med_cov and is_dep_row:
            continue
        _row_cov_std_chk = std_coverage(r.g("coverage")) if "coverage" in cols else ""
        _term_active_med_emp = bool(
            _is_terminated_med_cov
            and not is_dep_row
            and _row_cov_std_chk in ("EE", "ES", "EC", "FAM", "EF")
        )

        values = {"gender": r.t("gender"),
                  "gender_candidates": r.gender_candidates(is_dep=is_dep_row, demo_is_employee=not is_dep_row, source_file=fname),
                  "dob": r.g("dob"), "zip": r.g("zip"),
                  "relationship": rel_raw,
                  "address": r.t("address") if "address" in cols else "",
                  "preferred_first": r.t("preferred_first") if "preferred_first" in cols else "",
                  "middle_name": r.t("middle_name") if "middle_name" in cols else "",
                  "coverage": r.g("coverage") if (not is_non_med and not _is_unelected_offer and not _term_active_med_emp) else "",
                  "coverage_header": _col_label(r, "coverage"),
                  "cobra": r.g("cobra") if not is_non_med else "",
                  "plan": r.g("plan") if (not is_non_med and not _is_unelected_offer and not _term_active_med_emp) else "",
                  "premium": prem if (not is_non_med and not _is_unelected_offer and not _term_active_med_emp) else None,
                  "hire": r.g("hire_date"), "status": r.g("status"),
                  "effective_date": r.g("effective_date") if (not _is_unelected_offer and not _term_active_med_emp) else None,
                  "salary": r.g("salary")}
        values.update(_eligibility_vals(r))
        if _rel_worker_cat and not values.get("worker_category"):
            values["worker_category"] = _rel_worker_cat
        _row_sel_crit = clean(series.iloc[_sel_crit_col]) if (_sel_crit_col is not None and _sel_crit_col < len(series)) else ""
        if (_sheet_is_pt or (_row_sel_crit and _sheet_pt_re.search(_row_sel_crit))) and not values.get("worker_category"):
            values["worker_category"] = "PT"
        if str(values.get("worker_category", "")).strip().upper() == "PT":
            st.pt_defining_files.add(fname)

        if is_dep_row:
            if not is_non_med:
                st.saw_dependent_source = True
            p = Person("CH" if rel == "?" else rel, first, last, source=fname, rel_raw=rel_raw)
            p.record_id = _next_record_id(st)
            p.raw_data = {"file": fname, "table": tname, "row": series.to_dict(), "headers": list(hdr.labels)}
            p.coverage_associations.append(dict(cov_assoc))
            _standardise(p, values, False, st)
            if rel == "?":
                p.note(f"Unrecognised Relationship: '{rel_raw}' - requires review", red=True)
            ef, el = clean(r.g("emp_first")), clean(r.g("emp_last"))
            emp_ref = name_key(ef, el) or name_key(*split_full_name(r.t("emp_full")))
            # when first/last hold the dependent, a separate full_name column names the employee
            if not emp_ref and r.t("full_name") and r.t("first_name") and r.t("last_name"):
                emp_ref = name_key(*split_full_name(r.t("full_name")))
            st.dep_refs.append(_DepRef(p, sub_id=r.t("sub_id"), emp_key=emp_ref,
                                       positional=last_emp, file=fname, table=tname,
                                       is_non_med=is_non_med, plan_type=pt_val, plan=p_val,
                                       coverage_tier=clean(r.g("coverage"))))
            if not is_non_med:
                st.census.raw_dependent_rows += 1
            used = True
            continue

        # ---- employee row
        p = Person("EE", first, last, source=fname, sub_id=r.t("sub_id"), rel_raw=rel_raw)
        p._from_combined_name = bool("full_name" in cols and not ("first_name" in cols and "last_name" in cols))
        p._source_table_key = (fname, tname)
        p._orig_full_name = r.t("full_name") if "full_name" in cols else ""
        if _rel_cov_typo:
            if not values.get("coverage"):
                values["coverage"] = _rel_cov_typo
            p.note(
                f"Source Relationship column held coverage code '{rel_raw}'; treated as Employee (EE) - please confirm.",
                red=False,
            )
        if _promoted_from_dep_tag:
            p.note(
                f"Census Enrollee Type = '{_promoted_from_dep_tag}', but row carries employee Job Title/Salary - treated as Employee (EE); please confirm.",
                red=False,
            )
        if _term_active_med_emp and _cov_end_dt is not None:
            p.note(
                f"Coverage Not Determined - census shows medical coverage termination {_cov_end_dt:%m/%d/%Y}",
                red=False,
            )
        p.record_id = _next_record_id(st)
        p.raw_data = {"file": fname, "table": tname, "row": series.to_dict(), "headers": list(hdr.labels)}
        p.coverage_associations.append(dict(cov_assoc))
        _standardise(p, values, True, st)
        # Section 6 / 8.1: in a superseded older draft of a census whose FINAL version was already
        # parsed, never resurrect removed draft-only rows that carry zero demographics and no active
        # medical coverage/plan.
        if superseded_draft and not _match_employee_by_name(st, p.first, p.last):
            _has_demo_or_cov = bool(
                p.dob or p.gender or p.zip or p.plan
                or (p.coverage and p.coverage.upper() in ("EE", "ES", "EC", "FAM", "EF", "WO", "WP", "NE", "RC"))
            )
            if not _has_demo_or_cov:
                log.info(
                    "Skipping superseded draft-only employee '%s' from %s (no demographics/coverage; absent from FINAL census)",
                    p.display, fname,
                )
                st.census.census_notes.append(
                    f"Superseded draft employee '{p.display}' ({fname}) had no demographics/coverage and was absent from the FINAL census."
                )
                continue
        # Supplemental dependent-only spreadsheet guard: when a secondary file is explicitly a
        # dependent-only listing (lacks employee-roster columns like hire_date/salary/job_title/coverage/plan)
        # and a primary employee census (>=2x employees) is already populated, do not inject stray
        # unmatched 'Self'/'Employee' rows as active/NE census employees; log them for confirmation instead.
        _is_supp_dep_only_table = bool(
            st.has_spreadsheet_employees
            and len(st.employees) >= 5
            and re.search(r"dependent", fname or "", re.I)
            and not re.search(r"employee", fname or "", re.I)
            and not any(k in cols for k in ("hire_date", "salary", "job_title", "worker_category", "coverage", "plan", "eligibility_class"))
        )
        if _is_supp_dep_only_table and not _match_employee_by_name(st, p.first, p.last):
            if p.first and p.last:
                _supp_note = (
                    f"{p.display} appears as an employee on {fname} but is not on the primary employee census. "
                    f"Please confirm whether they are a current full-time employee and their medical coverage status."
                )
                if _supp_note not in st.census.census_notes:
                    st.census.census_notes.append(_supp_note)
                log.info("Skipped stray unmatched employee '%s' from supplemental dependent file %s", p.display, fname)
            last_emp = p
            used = True
            continue
        canon = _register_employee(
            p, fname, st,
            is_dep_listing=bool(has_benefit_lines or _is_unelected_offer or is_multi_offer_sheet or _term_active_med_emp),
            tname=tname,
            is_non_med=bool(is_non_med or _is_unelected_offer),
        )
        canon.benefit_roster = canon.benefit_roster or is_roster
        last_emp = canon
        used = True

        # wide-format dependents on the employee row
        for (kind, n), flds in sorted(hdr.wide_deps.items()):
            gv = lambda k: clean(series.iloc[flds[k]]) if k in flds else ""
            dfirst, dlast = gv("first"), gv("last")
            if not (dfirst or dlast) and gv("name"):
                dfirst, dlast = split_full_name(gv("name"))
            ddob = series.iloc[flds["dob"]] if "dob" in flds else None
            if not (dfirst or dlast or not is_blank(ddob)):
                continue
            if _is_masked_or_empty(dfirst) and _is_masked_or_empty(dlast):
                raw_wide = f"{dfirst} {dlast} {gv('name')}".strip()
                if raw_wide:
                    st.census.masked_dependent_slots.append({
                        "file": fname, "table": tname, "employee": f"{first} {last}".strip(),
                        "slot": f"{kind}{n}", "raw_value": raw_wide, "reason": "MASKED_PLACEHOLDER",
                    })
                continue
            dp_role = kind
            rel_str = gv("rel")
            if rel_str:
                std_r = std_relationship(rel_str)
                if std_r in ("SP", "DP", "CH"):
                    dp_role = std_r
            dp = Person(dp_role, dfirst, dlast, source=fname, rel_raw=rel_str or kind)
            dp.record_id = _next_record_id(st)
            dp.raw_data = {"file": fname, "table": tname, "row": series.to_dict()}
            dp.coverage_associations.append(dict(cov_assoc))
            wide_gcands = r.gender_candidates(wide_slot=(kind, n), source_file=fname)
            _standardise(dp, {"gender": gv("gender"), "gender_candidates": wide_gcands, "dob": ddob, "relationship": rel_str or dp_role}, False, st)
            st.dep_refs.append(_DepRef(dp, positional=canon, file=fname, table=tname, is_non_med=is_non_med))
            if not is_non_med:
                st.census.raw_dependent_rows += 1
                st.saw_dependent_source = True
    return used


# ------------------------------------------------------------ dependents ----
# A plan states its waiting period in one of two structural forms:
#   * a number of days     -> 'Waiting Period 30 Days'
#   * a calendar rule      -> 'Waiting Period 1st of Month > DOH'
# Legal/ACA wording ('a waiting period will be no greater than 60 days') CAPS the period but does
# not declare it, so it must never be read as the plan's waiting period.
_WAIT_LIMIT_RE = re.compile(
    r"(?:no\s+greater\s+than|not\s+to\s+exceed|not\s+more\s+than|no\s+more\s+than|"
    r"maximum|max\.|up\s+to|less\s+than|fewer\s+than|limitation)", re.I)

# Tight adjacency forms: the declared value must follow its label directly.
_WAIT_RULE_RES = (
    re.compile(r"wait(?:ing)?\s*period\s*[:=\-]?\s*1st\s+of\s+(?:the\s+)?month\s*>\s*"
               r"(?:DOH|Date\s*of\s*Hire)", re.I),
    re.compile(r"wait(?:ing)?\s*period\s*[:=\-]?\s*first\s+of\s+(?:the\s+)?month\s+"
               r"(?:following|after)\s+(?:the\s+)?(?:date\s*of\s*hire|DOH)", re.I),
)
_WAIT_DAYS_RES = (
    re.compile(r"wait(?:ing)?\s*period\s*[:=\-]?\s*(\d{1,3})\s*days?\b", re.I),
    re.compile(r"(\d{1,3})[-\s]*day\s+wait(?:ing)?\s*period", re.I),
)


def extract_waiting_period_rule(docs: list[RawDoc]) -> Optional[dict]:
    """Read the plan's declared waiting-period rule from plan-design text.

    Returns {"kind": "days", "days": N} for a numeric period, {"kind": "first_of_month"} for a
    calendar rule ('1st of Month > DOH' = the first day of the month after the hire month), or
    None when the submission states no waiting period. Both forms are structural: the value and
    the rule are read from the submission, never assumed.
    """
    texts = [d.text or "" for d in docs if (d.text or "").strip()]

    # 1) Calendar rule - the most specific declaration, so it wins over any numeric wording.
    for text in texts:
        # Check for 'first day of the month following N days'
        m_fom_days = re.search(r"(?:first|1st)\s+day\s+of\s+(?:the\s+)?month\s+following\s+(\d{1,3})\s*days?", text, re.I)
        if m_fom_days:
            return {"kind": "first_of_month_after_days", "days": int(m_fom_days.group(1))}
        for pat in _WAIT_RULE_RES:
            if pat.search(text):
                return {"kind": "first_of_month", "days": None}

    # 2) Numeric period. Prefer a value that sits directly beside its label; fall back to a
    #    looser search that ignores ACA-style limits ('no greater than 60 days').
    best = None
    for text in texts:
        for pat in _WAIT_DAYS_RES:
            for m in pat.finditer(text):
                gap = text[max(0, m.start() - 12):m.start()]
                if _WAIT_LIMIT_RE.search(gap):
                    continue
                v = int(m.group(1))
                if 0 < v <= 365:
                    best = v if best is None else min(best, v)
    if best is not None:
        return {"kind": "days", "days": best}

    # 3) Looser numeric search, rejecting any match whose gap states a limit.
    for text in texts:
        for m in re.finditer(r"wait(?:ing)?\s*period([^0-9\n]{0,30}?)(\d{1,3})\s*days?\b", text, re.I):
            if _WAIT_LIMIT_RE.search(m.group(1)):
                continue
            v = int(m.group(2))
            if 0 < v <= 365:
                return {"kind": "days", "days": v}
    return None


def extract_waiting_period_days(docs: list[RawDoc]) -> Optional[int]:
    """The declared waiting period in days, or None when the plan states a non-numeric rule
    (e.g. '1st of Month > DOH') or states none at all."""
    rule = extract_waiting_period_rule(docs)
    if rule and rule.get("kind") in ("days", "first_of_month_after_days"):
        return rule.get("days")
    return None


def _waiting_period_end(hire, rule: Optional[dict]):
    """Date on which an employee hired on `hire` completes the plan's waiting period."""
    if hire is None or not rule:
        return None
    kind = rule.get("kind")
    if kind == "days":
        days = rule.get("days")
        if not days:
            return None
        return hire + _dt.timedelta(days=int(days))
    if kind == "first_of_month_after_days":
        days = rule.get("days", 60)
        target = hire + _dt.timedelta(days=int(days))
        year, month = target.year, target.month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return _dt.date(year, month, 1)
    if kind == "first_of_month":
        # '1st of Month > DOH' - the first day of the month AFTER the hire month.
        year, month = hire.year, hire.month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return _dt.date(year, month, 1)
    return None



def _category_code(value: str) -> str:
    """Extract the leading structural code from a coded value such as 'F - Full Time' -> 'F'."""
    v = clean(value)
    m = re.match(r"\s*([A-Za-z0-9]+)\s*[-–:]", v)
    return (m.group(1) if m else v).upper()


def refine_non_enrolled_statuses(census: Census, reference_date=None,
                                 waiting_days: Optional[int] = None,
                                 waiting_rule: Optional[dict] = None,
                                 docs: Optional[list[RawDoc]] = None,
                                 effective_date=None,
                                 tracer=None) -> None:
    """Assign NE / WP / WO to eligible-but-not-enrolled employees using STRUCTURAL evidence from the
    submission itself - never a hardcoded name, class label, or fixed date. The 'eligible' sets are
    learned from the employees who ARE enrolled:

      * an employee whose worker-category code is not represented among enrolled employees, and who
        has no waiver and no enrollment, is NOT ELIGIBLE for the plan -> NE;
      * an employee whose eligibility-class code is not represented among enrolled employees, with no
        waiver and no enrollment, is similarly -> NE;
      * an otherwise-eligible, non-enrolled employee whose waiting period has not yet elapsed on the
        reference date -> WP (the period is read from the plan design: N days, or a calendar rule
        such as '1st of Month > DOH');
      * an employee with no benefit-eligibility record at all who is absent from a benefit roster
        that enumerates the majority of the census -> NE (they are outside the covered population);
      * every remaining eligible, non-enrolled employee -> WO (waived / not enrolled);
      * employees with no evidence at all are left unchanged (never fabricated).

    Explicit source codes (WP/NE/RC/WO) are preserved; this only fills genuinely-unclassified rows,
    unless submission notes/broker evidence specifically identify employees currently in waiting period.
    """
    rule = waiting_rule
    if rule is None and waiting_days:
        rule = {"kind": "days", "days": int(waiting_days)}

    def _as_date(d):
        if d is None:
            return None
        return d.date() if isinstance(d, _dt.datetime) else d

    ref = _as_date(reference_date)
    eff_dt = _as_date(effective_date)

    # 0) Scan submission / broker documents for waiting-period employee evidence
    texts = [d.text or "" for d in docs] if docs else []
    for d in docs or []:
        if d.text:
            for line in d.text.splitlines():
                if any(w in line.lower() for w in ("term", "waiting period", "waive", "invoice")):
                    census.census_notes.append(line.strip())

    wp_notes_count = 0
    wp_broker_flag = False
    for t in texts:
        m_count = re.search(r"(\d+)\s+(?:additional\s+)?(?:EE['’]?s?|employees?)\s+(?:on\s+census\s+)?(?:currently\s+)?in\s+their\s+waiting\s+period", t, re.I)
        if m_count:
            wp_notes_count = int(m_count.group(1))
            wp_broker_flag = True
            break
        if re.search(r"\bwaiting\s+period\b.*(?:eligible|come\s+onto)", t, re.I):
            wp_broker_flag = True

    if wp_broker_flag and wp_notes_count > 0:
        candidates = []
        for e in census.employees:
            if e.plan and e.plan.upper() not in ("NA", "N/A", "COST", "WAIVED", "NOT ELIGIBLE"):
                continue
            h = _as_date(e.hire_date)
            is_recent_hire = False
            if h and eff_dt and (eff_dt - h).days <= 150 and (eff_dt - h).days >= 0:
                is_recent_hire = True
            elif h and ref and (ref - h).days <= 120:
                is_recent_hire = True
            if is_recent_hire and (clean(e.cov_raw).lower() in ("not eligible", "ne", "") or e.coverage in ("NE", "")):
                candidates.append((h or _dt.date.min, e))
        candidates.sort(key=lambda x: x[0], reverse=True)
        num_to_mark = wp_notes_count if wp_notes_count > 0 else len(candidates)
        for _, e in candidates[:num_to_mark]:
            e.coverage = "WP"
            e.plan = ""
            e.cobra = "N"

    enrolled = [e for e in census.employees if e.plan and e.plan.upper() not in ("NA", "N/A")]
    enrolled_classes = {_category_code(e.eligibility_class) for e in enrolled if e.eligibility_class}

    total_emps = len(census.employees)
    roster_emps = [e for e in census.employees if getattr(e, "benefit_roster", False)]
    # Section 9 & 21: only treat a benefit roster as authoritative for inferring NE (Not Eligible)
    # when that roster actually carries explicit eligibility-class or NE status structure — never
    # fabricate NE merely because an active employee with blank medical coverage is absent from an
    # enrollment-only plan list.
    roster_authoritative = bool(
        total_emps and roster_emps and len(roster_emps) * 2 >= total_emps
        and any(not (e.plan and e.plan.upper() not in ("NA", "N/A")) for e in roster_emps)
        and any(
            getattr(e, "eligibility_class", "")
            or (clean(getattr(e, "cov_raw", "")) and (e.coverage or "").upper() == "NE")
            for e in roster_emps
        )
    )

    _cat_counts: dict[str, int] = {}
    for e in census.employees:
        c = _category_code(e.worker_category)
        if c:
            _cat_counts[c] = _cat_counts.get(c, 0) + 1
    dominant_cat = max(_cat_counts, key=_cat_counts.get) if _cat_counts else ""

    # Identify multi-benefit enrollment report files that enumerate BOTH active medical plans and
    # ancillary/non-medical lines (e.g. Dental/Vision). An eligible employee who actively elected
    # ancillary benefits on such a report while carrying no medical election has waived medical (WO).
    _file_has_med: set[str] = set()
    _file_has_non_med: set[str] = set()
    for _e in census.employees:
        for _ca in (getattr(_e, "coverage_associations", None) or []):
            _cf = clean(_ca.get("file", ""))
            if not _cf:
                continue
            _cp = clean(_ca.get("plan", ""))
            _cpt = clean(_ca.get("plan_type", ""))
            if _ca.get("is_medical") and _cp and _cp.upper() not in ("NA", "N/A", "NONE", "WAIVED") and not _is_non_medical(_cp, _cpt):
                _file_has_med.add(_cf)
            elif not _ca.get("is_medical") and (_cp or _cpt):
                _file_has_non_med.add(_cf)
    multi_benefit_med_files = _file_has_med & _file_has_non_med

    # Parse explicit PEO Schedule A / roster coverage codes when a submitted document defines
    # a coverage legend (e.g. "I - Ineligible  W - Waived"). Maps (norm_first_token, norm_last)
    # -> {"cov_level": "W"|"I"|..., "work_code": "F"|"P"|"S"|"", "source": doc.name}.
    schedule_cov_by_name: dict[tuple[str, str], dict[str, str]] = {}
    schedule_cov_by_last: dict[str, list[tuple[str, dict[str, str]]]] = {}
    for _d in (docs or []):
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
                # Wrapped first name on continuation line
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
                    schedule_cov_by_name[(_first_tok, _last_tok)] = _info
                schedule_cov_by_last.setdefault(_last_tok, []).append((_first_tok, _info))

    for e in census.employees:
        if e.plan and e.plan.upper() not in ("NA", "N/A"):
            continue                                    # enrolled - leave alone
        # An explicit status stated by the source census / enrollment document is preserved
        # unless updated by broker waiting-period evidence above.
        if clean(e.cov_raw) and e.coverage.upper() in ("WO", "NE", "WP", "RC"):
            continue
        if e.coverage and e.coverage.upper() not in ("", "ENROLLED", "ACTIVE", "YES", "Y", "TRUE"):
            continue                                    # a real tier already assigned - leave alone

        has_waiver = is_effective_waive_reason(
            getattr(e, "waive_reason", ""),
            coverage=e.coverage,
            cov_raw=getattr(e, "cov_raw", ""),
            plan=getattr(e, "plan", ""),
        )
        # Explicit PEO Schedule A coverage code lookup FIRST (legend-verified W=Waived vs I=Ineligible).
        # Must run before ancillary-only inference so a Full-Time census vs Schedule A Seasonal/Ineligible (I)
        # conflict is preserved as Coverage Not Determined + clarification rather than coerced to WO.
        _schedule_ineligible_conflict = False
        if not has_waiver and schedule_cov_by_last and e.last:
            _ef_tok = re.sub(r"[^a-z]", "", ((e.first or "").split()[0] if (e.first or "").split() else "").lower())
            _el_tok = re.sub(r"[^a-z]", "", (e.last or "").lower())
            _sched_rec = schedule_cov_by_name.get((_ef_tok, _el_tok)) if (_ef_tok and _el_tok) else None
            if _sched_rec is None and _el_tok in schedule_cov_by_last:
                _same_last = schedule_cov_by_last[_el_tok]
                if len(_same_last) == 1 and (not _same_last[0][0] or not _ef_tok or _same_last[0][0] == _ef_tok):
                    _sched_rec = _same_last[0][1]
            if _sched_rec:
                _sc_lvl = _sched_rec.get("cov_level", "")
                _sc_wc = _sched_rec.get("work_code", "")
                _sc_src = _sched_rec.get("source", "Schedule A")
                if _sc_lvl == "W" and _sc_wc != "P":
                    has_waiver = True
                    if not getattr(e, "waive_reason", ""):
                        e.waive_reason = f"Waived on {_sc_src} (Coverage Level W)"
                elif _sc_lvl == "I":
                    _emp_disp = str(getattr(e, "disposition", "") or "")
                    _emp_wc_info = f"{e.worker_category} {e.job_title} {e.position_status}".lower()
                    _is_already_non_ft = bool(
                        _emp_disp.startswith("EXCLUDE_")
                        or re.search(r"\b(part[\s\-]?time|pt|temp|temporary|intern|seasonal|prn|per\s*diem)\b", _emp_wc_info)
                    )
                    if not _is_already_non_ft:
                        _schedule_ineligible_conflict = True
                        _wc_desc = "Seasonal / Ineligible" if _sc_wc == "S" else "Ineligible"
                        _conflict_msg = (
                            f"Conflict: census lists Full Time, but {_sc_src} lists {_wc_desc} (Coverage Level I) "
                            f"- please confirm employment status and medical eligibility."
                        )
                        if not any("Coverage Level I" in str(nt) for nt, _ in (e.notes or [])):
                            e.note(_conflict_msg, red=True)
                        _email_conflict = f"{e.display}: {_conflict_msg}"
                        if _email_conflict not in census.census_notes:
                            census.census_notes.append(_email_conflict)

        # Ancillary-only enrollment on a multi-benefit enrollment report (e.g. Dental/Vision elected,
        # no medical line on a BER that carries active medical enrollees) confirms medical waiver (WO),
        # unless Schedule A flagged an explicit Ineligible/Seasonal conflict.
        if not has_waiver and not _schedule_ineligible_conflict and multi_benefit_med_files:
            _has_anc_election = any(
                clean(_ca.get("file", "")) in multi_benefit_med_files
                and not _ca.get("is_medical")
                and clean(_ca.get("plan", "")).lower() not in ("", "na", "n/a", "none", "waived", "declined")
                and (
                    clean(_ca.get("tier", "")).lower() not in ("waived", "declined", "none")
                )
                for _ca in (getattr(e, "coverage_associations", None) or [])
            )
            if _has_anc_election:
                has_waiver = True
                if not getattr(e, "waive_reason", ""):
                    e.waive_reason = "Elected ancillary benefits only (no medical election on benefit enrollment report)"
        cat = _category_code(e.worker_category)
        eclass = _category_code(e.eligibility_class)

        # 1) Positive non-eligibility evidence (structural)
        ineligible = False
        worker_info = f"{e.worker_category} {e.job_title} {e.position_status} {e.salary}".lower()
        if re.search(r"\b(temp|temporary|intern|seasonal|prn|per\s*diem)\b", worker_info):
            ineligible = True
        elif re.search(r"\b(part[\s\-]?time|pt)\b", worker_info) and not has_waiver:
            ineligible = True
        else:
            # Check for hours < 30 per week (e.g. "20 hrs", "25 hours/week", "hours: 24")
            m_hrs = re.search(r"(\d+(?:\.\d+)?)\s*(?:hrs?|hours?|hours?/week|hrs?/wk)", worker_info)
            if m_hrs and float(m_hrs.group(1)) < 30.0 and not has_waiver:
                ineligible = True
            elif cat and dominant_cat and cat != dominant_cat and not has_waiver:
                ineligible = True
            elif eclass and enrolled_classes and eclass not in enrolled_classes and not has_waiver:
                ineligible = True

        if ineligible:
            e.coverage = "NE"
            if not e.plan:
                e.plan = "NA"
            if not e.cobra:
                e.cobra = "N"
            continue

        # 2) Waiting period (Section 21): NEVER fabricate a 30-day default waiting period when no
        # waiting-period rule is documented in the submission.
        # - When a waiting-period rule IS documented -> evaluate hire_date + rule against ref_date / eff_date.
        # - When NO waiting-period rule is documented -> only mark explicit future hires (hire_date > ref_date) as WP.
        hire = _as_date(e.hire_date)
        if hire:
            is_wp = False
            ref_d = _as_date(ref) if ref else None
            eff_d = _as_date(eff_dt) if eff_dt else None
            if rule is not None:
                end = _waiting_period_end(hire, rule)
                # Condition A: Waiting period not elapsed as of invoice/submission reference date (and hired on or before ref)
                if ref_d and hire <= ref_d:
                    if end and end > ref_d:
                        is_wp = True
                # Condition B: Hired after reference date (or no invoice) - check against proposed effective date
                elif eff_d and hire <= eff_d:
                    if (end and end > eff_d) or (ref_d and hire > ref_d):
                        is_wp = True
                elif ref_d and hire > ref_d:
                    is_wp = True
            else:
                # No waiting-period rule documented: only explicit future hires after the billing/reference date are WP
                if ref_d and hire > ref_d:
                    is_wp = True

            if is_wp:
                e.coverage = "WP"
                if not e.plan:
                    e.plan = "NA"
                if not e.cobra:
                    e.cobra = "N"
                continue


        # 2b) Roster absence
        if roster_authoritative and not getattr(e, "benefit_roster", False) and not has_waiver:
            e.coverage = "NE"
            if not e.plan:
                e.plan = "NA"
            if not e.cobra:
                e.cobra = "N"
            continue

        # 3) Section 9.3 & 21 deterministic fallback: NEVER fabricate WO merely because
        # demographic fields (hire_date, sub_id, eligibility_class, worker_category) exist.
        # Only assign WO when explicit waiver or explicit non-enrollment evidence is present;
        # otherwise leave coverage blank so downstream reports "Coverage Status Not Provided".
        has_blocker = False
        pos = clean(e.position_status)
        if pos and re.search(r"\b(terminat|inactive|separat|cobra)\b", pos, re.I):
            has_blocker = True
        if any("medical coverage termination" in str(nt).lower() for nt, _ in (e.notes or [])):
            has_blocker = True
        exp_code, exp_reason = detect_explicit_non_enrollment(
            raw_plan=getattr(e, "plan", ""),
            cov_raw=getattr(e, "cov_raw", ""),
            waive_reason=getattr(e, "waive_reason", ""),
            raw_row=e.raw_data.get("row") if isinstance(getattr(e, "raw_data", None), dict) else None,
            headers=e.raw_data.get("headers") if isinstance(getattr(e, "raw_data", None), dict) else None,
        )
        if not has_blocker:
            resolved_cov, _ = resolve_blank_coverage_status(
                current_coverage=e.coverage,
                cov_raw=getattr(e, "cov_raw", ""),
                has_waiver_evidence=bool(has_waiver),
                explicit_non_enrolled=exp_code,
                is_wp=False,
                roster_authoritative=False,
                has_active_plan=bool(clean(e.plan) and not is_non_enrollment_plan_text(e.plan)),
                is_billed_on_invoice=False,
                has_medical_roster=True,
                derived_active_tier="",
            )
            if resolved_cov:
                e.coverage = resolved_cov
                if resolved_cov in ("WO", "NE", "WP", "RC"):
                    if not e.plan or is_non_enrollment_plan_text(e.plan):
                        e.plan = "NA"
                    if not e.cobra:
                        e.cobra = "N"
                    if resolved_cov in ("WO", "RC") and exp_reason and not getattr(e, "waive_reason", ""):
                        e.waive_reason = exp_reason

    # Census-wide blank coverage tier derivation: when NO employee has a populated coverage code
    # (e.g. an unpopulated 'Medical Coverage (Y/N)' column) AND dependents are listed on the census,
    # derive active tiers (EE/ES/EC/FAM) from each employee's listed dependents instead of deleting
    # all dependents as EXCLUDE_NON_MEDICAL.
    active_non_inv_emps = [e for e in census.employees if not getattr(e, "invoice_only", False)]
    all_blank_coverage = (
        bool(active_non_inv_emps)
        and all(not (e.coverage or "").strip() for e in active_non_inv_emps)
        and any(e.dependents for e in active_non_inv_emps)
    )
    if all_blank_coverage:
        for e in active_non_inv_emps:
            dep_roles = {(d.role or "").strip().upper() for d in e.dependents}
            has_sp = bool(dep_roles & {"SP", "DP"})
            has_ch = "CH" in dep_roles
            if has_sp and has_ch:
                derived = "FAM"
            elif has_sp:
                derived = "ES"
            elif has_ch:
                derived = "EC"
            else:
                derived = "EE"
            e.coverage = derived
            for d in e.dependents:
                d.coverage = derived
        _der_note = (
            "Census medical coverage column was blank for all members; coverage tiers (EE/ES/EC/FAM) "
            "were derived from listed dependents pending confirmation."
        )
        if _der_note not in census.census_notes:
            census.census_notes.append(_der_note)

    # Check explicit 'SP (Y/N)' spouse indicator vs listed spouse rows (dynamic structural check)
    for e in active_non_inv_emps:
        raw_row = (e.raw_data or {}).get("row") if isinstance(e.raw_data, dict) else None
        raw_hdrs = (e.raw_data or {}).get("headers") if isinstance(e.raw_data, dict) else None
        sp_flag_yes = False
        if isinstance(raw_row, dict):
            for rk, rv in raw_row.items():
                lbl = (raw_hdrs[rk] if isinstance(rk, int) and isinstance(raw_hdrs, list) and 0 <= rk < len(raw_hdrs) else str(rk))
                lbl_s = clean(lbl).lower()
                if re.fullmatch(r"sp(?:\s*\(y/n\))?|spouse\s*\(y/n\)", lbl_s) and clean(rv).upper() in ("Y", "YES", "1", "TRUE"):
                    sp_flag_yes = True
                    break
        if sp_flag_yes and not any((d.role or "").upper() in ("SP", "DP") for d in e.dependents):
            e.note(
                "Census indicates Spouse = Y, but no spouse row is listed; confirm whether a spouse is covered under medical (and provide name, DOB, gender if enrolled).",
                red=True,
            )

    # Finalize eligibility_status, part-time & terminated exclusions, dispositions, and subscriber linkage on all people
    excluded_pt_deps: list[Person] = []
    excluded_pt_emps: list[Person] = []
    excluded_term_deps: list[Person] = []
    excluded_term_emps: list[Person] = []
    excluded_non_med_deps: list[Person] = []

    for e in census.employees:
        worker_info = f"{e.worker_category} {e.eligibility_class} {e.job_title} {e.position_status} {e.salary}".lower()
        m_hrs = re.search(r"(\d+(?:\.\d+)?)\s*(?:hrs?|hours?|hours?/week|hrs?/wk)", worker_info)
        is_pt = bool(
            re.search(r"(?:^|[\s\-_/])(part[\s\-]?time|pt\d*|1099|independent\s+contractor)\b", worker_info)
            or (e.worker_category and e.worker_category.upper() in ("PT", "1099"))
            or (m_hrs and float(m_hrs.group(1)) < 30.0)
        )
        pos_status_str = clean(e.position_status)
        is_cobra_member = (
            (e.cobra or "").strip().upper() == "Y"
            or bool(re.search(r"\bcobra\b", f"{pos_status_str} {e.worker_category} {e.eligibility_class}", re.I))
        )
        is_terminated = (
            not is_cobra_member
            and bool(
                pos_status_str
                and re.search(
                    r"\b(terminat\w*|inactive|separat\w*|resign\w*|retir\w*|deceas\w*|former)\b",
                    pos_status_str,
                    re.I,
                )
            )
        )
        if is_terminated:
            e.eligibility_status = "EXCLUDED_TERMINATED"
            e.disposition = "EXCLUDE_TERMINATED"
            e.coverage = "NE"
            if e not in census.excluded_employees:
                census.excluded_employees.append(e)
            excluded_term_emps.append(e)
            if e.dependents:
                for dep in list(e.dependents):
                    dep.disposition = "EXCLUDE_TERMINATED"
                    dep.eligibility_status = "EXCLUDED_TERMINATED"
                    dep.subscriber_id = e.record_id
                    if dep not in census.excluded_dependents:
                        census.excluded_dependents.append(dep)
                    excluded_term_deps.append(dep)
                e.dependents.clear()
        elif is_pt:
            e.eligibility_status = "EXCLUDED_PART_TIME"
            e.disposition = "EXCLUDE_PART_TIME"
            e.coverage = "NE"
            if e not in census.excluded_employees:
                census.excluded_employees.append(e)
            excluded_pt_emps.append(e)
            if e.dependents:
                for dep in list(e.dependents):
                    dep.disposition = "EXCLUDE_PART_TIME"
                    dep.eligibility_status = "EXCLUDED_PART_TIME"
                    dep.subscriber_id = e.record_id
                    if dep not in census.excluded_dependents:
                        census.excluded_dependents.append(dep)
                    excluded_pt_deps.append(dep)
                e.dependents.clear()
        elif e.coverage in ("EE", "ES", "EC", "FAM", "EF", "COUPLE") or (e.plan and e.plan not in ("", "NA", "N/A")):
            e.eligibility_status = "ENROLLED"
            e.disposition = "INCLUDE_ACTIVE_MEDICAL"
        elif e.coverage == "WP":
            e.eligibility_status = "WAITING_PERIOD"
            e.disposition = "RETAIN_MEDICAL_STATUS"
        elif e.coverage == "WO":
            e.eligibility_status = "WAIVED"
            e.disposition = "RETAIN_MEDICAL_STATUS"
        elif e.coverage == "NE":
            e.eligibility_status = "NOT_ELIGIBLE"
            e.disposition = "RETAIN_MEDICAL_STATUS"
        elif e.coverage == "RC":
            e.eligibility_status = "REFUSED"
            e.disposition = "RETAIN_MEDICAL_STATUS"
        else:
            e.eligibility_status = "UNRESOLVED"
            e.disposition = "UNRESOLVED"

        if not is_pt and not is_terminated:
            med_cov = (e.coverage or "").strip().upper()
            for dep in list(e.dependents):
                dep_rel = (dep.role or "").strip().upper()
                # Under Section 9.2, include dependent only if covered under medical coverage tier
                is_med_dep = False
                if med_cov in ("ES", "EC", "FAM", "EF", "FAMILY"):
                    if med_cov == "ES" and dep_rel == "CH":
                        is_med_dep = False
                    elif med_cov == "EC" and dep_rel == "SP":
                        is_med_dep = False
                    else:
                        is_med_dep = True
                if is_med_dep:
                    dep.eligibility_status = "DEPENDENT"
                    dep.subscriber_id = e.record_id
                    if not dep.disposition:
                        dep.disposition = "INCLUDE_ACTIVE_MEDICAL"
                else:
                    dep.disposition = "EXCLUDE_NON_MEDICAL"
                    dep.eligibility_status = "EXCLUDED_NON_MEDICAL"
                    dep.subscriber_id = e.record_id
                    if dep not in census.excluded_dependents:
                        census.excluded_dependents.append(dep)
                    excluded_non_med_deps.append(dep)
                    e.dependents.remove(dep)

    if excluded_term_emps:
        _term_note = (
            f"Excluded {len(excluded_term_emps)} terminated/inactive non-COBRA employee(s) "
            f"(and {len(excluded_term_deps)} associated dependent(s)) from the active quoting census per Employment Status."
        )
        if _term_note not in census.census_notes:
            census.census_notes.append(_term_note)

    excluded_all = excluded_pt_deps + excluded_term_deps + excluded_non_med_deps
    if excluded_all:
        ex_ids = {id(p) for p in excluded_all}
        census.people = [p for p in census.people if id(p) not in ex_ids]

    recalculate_row_numbers(census)
    update_candidate_dispositions(census)

    if tracer:
        for p in census.people:
            tracer.record_eligibility(
                record_id=p.record_id,
                name=f"{p.first} {p.last}".strip(),
                coverage=p.coverage or "",
                eligibility_status=p.eligibility_status or p.coverage or "",
                waiver=p.waive_reason or "",
                rule_applied="WaitingPeriodRefinement",
                notes=[f"Role: {p.role}, SubID: {p.subscriber_id}, Disposition: {p.disposition}"],
            )


def apply_dependent_links(census: Census, dependent_links: list[dict[str, str]]) -> int:
    """Apply Python-verified `(dependent_name -> subscriber_name)` links to a built Census.

    Can both re-link a mis-assigned dependent to its true subscriber AND rescue a dependent that was
    previously unassigned or wrongly excluded as non-medical due to an earlier wrong subscriber link.
    Returns the number of dependent links applied.
    """
    if not census or not dependent_links:
        return 0
    from utils import name_similarity, split_full_name

    # Gather all candidate dependent objects across active, excluded, and unassigned pools
    dep_pool: list[Person] = []
    seen_ids: set[int] = set()
    for p in list(census.people) + list(census.excluded_dependents) + list(census.unassigned_dependents):
        if p.role != "EE" and id(p) not in seen_ids:
            dep_pool.append(p)
            seen_ids.add(id(p))

    active_emps = [
        e for e in census.employees
        if not getattr(e, "invoice_only", False)
        and not getattr(e, "is_duplicate", False)
        and not str(getattr(e, "disposition", "") or "").startswith("EXCLUDE_")
    ]
    if not dep_pool or not active_emps:
        return 0

    applied = 0
    for item in dependent_links:
        if not isinstance(item, dict):
            continue
        dep_name = clean(item.get("dependent_name", ""))
        sub_name = clean(item.get("subscriber_name", ""))
        if not dep_name or not sub_name:
            continue
        df, dl = split_full_name(dep_name)
        sf, sl = split_full_name(sub_name)

        # Find best-matching dependent and subscriber
        best_emp = max(active_emps, key=lambda e: name_similarity((e.first, e.last), (sf, sl)), default=None)
        if best_emp is None or name_similarity((best_emp.first, best_emp.last), (sf, sl)) < 0.85:
            continue

        best_dep = max(dep_pool, key=lambda d: name_similarity((d.first, d.last), (df, dl)), default=None)
        if best_dep is None or name_similarity((best_dep.first, best_dep.last), (df, dl)) < 0.85:
            # Check if the named dependent is currently an active employee row (dual-role spouse + W-2 employee in same household)
            emp_as_dep = max(
                (e for e in active_emps if e is not best_emp),
                key=lambda e: name_similarity((e.first, e.last), (df, dl)),
                default=None,
            )
            if emp_as_dep is not None and name_similarity((emp_as_dep.first, emp_as_dep.last), (df, dl)) >= 0.88:
                already_dep = any(name_similarity((d.first, d.last), (df, dl)) >= 0.88 for d in best_emp.dependents)
                if not already_dep:
                    sp_clone = Person(
                        role="SP",
                        first=emp_as_dep.first,
                        last=emp_as_dep.last,
                        gender=emp_as_dep.gender,
                        dob=emp_as_dep.dob,
                        zip=emp_as_dep.zip or best_emp.zip,
                        coverage=best_emp.coverage,
                        cobra=best_emp.cobra or "N",
                        plan=best_emp.plan,
                        source=emp_as_dep.source,
                        rel_raw="SP",
                        record_id=f"{emp_as_dep.record_id}_sp",
                        subscriber_id=best_emp.record_id,
                        employee=best_emp,
                        eligibility_status="DEPENDENT",
                        disposition="INCLUDE_ACTIVE_MEDICAL",
                        gender_resolution_status=emp_as_dep.gender_resolution_status,
                    )
                    best_emp.dependents.insert(0, sp_clone)
                    dep_pool.append(sp_clone)
                    census.raw_dependent_rows += 1
                if emp_as_dep.coverage in ("FAM", "EF", "ES", "EC") and not emp_as_dep.dependents:
                    emp_as_dep.coverage = "WO"
                    emp_as_dep.plan = "NA"
                    emp_as_dep.disposition = "RETAIN_MEDICAL_STATUS"
                    emp_as_dep.eligibility_status = "WAIVED"
                applied += 1
            continue

        # Detach from previous subscriber if linked elsewhere
        old_emp = getattr(best_dep, "employee", None)
        if old_emp is not None and old_emp is not best_emp:
            if best_dep in getattr(old_emp, "dependents", []):
                old_emp.dependents.remove(best_dep)

        # Attach to target subscriber and restore active medical dependent status
        best_dep.employee = best_emp
        best_dep.subscriber_id = best_emp.record_id
        best_dep.coverage = best_emp.coverage
        if best_emp.plan:
            best_dep.plan = best_emp.plan
        best_dep.cobra = best_emp.cobra or best_dep.cobra or "N"
        if not best_dep.zip and best_emp.zip:
            best_dep.zip = best_emp.zip
        best_dep.disposition = "INCLUDE_ACTIVE_MEDICAL"
        best_dep.eligibility_status = "DEPENDENT"
        best_dep.notes = [n for n in best_dep.notes if "Unassigned Dependent" not in str(n[0])]

        if best_dep not in best_emp.dependents:
            best_emp.dependents.append(best_dep)
        if best_dep in census.excluded_dependents:
            census.excluded_dependents.remove(best_dep)
        if best_dep in census.unassigned_dependents:
            census.unassigned_dependents.remove(best_dep)
        applied += 1

    if applied:
        for emp_i in active_emps:
            _infer_generic_dependent_roles(emp_i, None)
        # Rebuild census.people in canonical employee-followed-by-dependents order
        new_people: list[Person] = []
        included_dep_ids: set[int] = set()
        for p in census.people:
            if p.role == "EE":
                new_people.append(p)
                if not str(getattr(p, "disposition", "") or "").startswith("EXCLUDE_"):
                    for d in p.dependents:
                        if id(d) not in included_dep_ids and not str(getattr(d, "disposition", "") or "").startswith("EXCLUDE_"):
                            new_people.append(d)
                            included_dep_ids.add(id(d))
        for d in census.unassigned_dependents:
            if id(d) not in included_dep_ids and not str(getattr(d, "disposition", "") or "").startswith("EXCLUDE_"):
                new_people.append(d)
                included_dep_ids.add(id(d))
        census.people = new_people
        recalculate_row_numbers(census)
        update_candidate_dispositions(census)
    return applied


def validate_census(census: Census) -> list[str]:
    """Validate individual identities and subscriber links, as well as employee and dependent totals."""
    warnings = []
    emp_ids = {e.record_id for e in census.employees}
    for dep in census.dependents:
        if not dep.subscriber_id:
            msg = f"Dependent {dep.display} (ID: {dep.record_id}) has no subscriber_id"
            warnings.append(msg)
            dep.note("Missing Subscriber ID", red=True)
        elif dep.subscriber_id not in emp_ids:
            msg = f"Dependent {dep.display} links to unknown subscriber_id {dep.subscriber_id}"
            warnings.append(msg)
            dep.note("Unresolved Subscriber Link", red=True)
        if not dep.employee:
            dep.note("Dependent missing employee reference", red=True)
    return warnings



def recalculate_row_numbers(census: Census) -> None:
    """Recalculate final sequential Data Row numbers and subscriber Sub Row links after all sorting/filtering."""
    data_row = 1
    for p in census.people:
        if getattr(p, "is_duplicate", False) or getattr(p, "invoice_only", False):
            p.row_no = 0
            continue
        p.row_no = data_row
        data_row += 1
    for p in census.people:
        if p.role != "EE":
            p.sub_row = p.employee.row_no if (p.employee and p.employee.row_no) else None
        else:
            p.sub_row = None


def update_candidate_dispositions(census: Census) -> None:
    """Populate census.candidate_dispositions with every person and dependent disposition."""
    dispositions: list[dict] = []
    seen_ids: set[int] = set()
    for p in list(census.people) + list(census.excluded_dependents) + list(census.unassigned_dependents):
        if id(p) in seen_ids or getattr(p, "is_duplicate", False):
            continue
        seen_ids.add(id(p))
        disp = p.disposition
        if not disp:
            if p.role == "EE":
                if p.coverage in ("EE", "ES", "EC", "FAM", "EF", "COUPLE") or (p.plan and p.plan.upper() not in ("", "NA", "N/A")):
                    disp = "INCLUDE_ACTIVE_MEDICAL"
                elif p.coverage in ("WP", "WO", "NE", "RC"):
                    disp = "RETAIN_MEDICAL_STATUS"
                else:
                    disp = "UNRESOLVED"
            else:
                disp = "INCLUDE_ACTIVE_MEDICAL" if p in census.people else "UNRESOLVED"
            p.disposition = disp
        dispositions.append({
            "record_id": p.record_id,
            "name": p.display,
            "role": p.role,
            "subscriber_id": p.subscriber_id,
            "row_no": p.row_no,
            "sub_row": p.sub_row,
            "gender": p.gender,
            "gender_resolution_status": p.gender_resolution_status or ("RESOLVED" if p.gender in ("M", "F") else "MISSING"),
            "gender_candidates": list(p.gender_candidates),
            "coverage": p.coverage,
            "plan": p.plan,
            "disposition": disp,
            "coverage_associations": list(p.coverage_associations),
        })
    census.candidate_dispositions = dispositions


def _is_same_person_as_subscriber(dep: Person, emp: Person) -> bool:
    """Hard invariant (P0.3): A person cannot be their own dependent.
    Distinguishes true Jr/Sr parent-child pairs (different DOBs) from cross-sheet/duplicate self-dependents (same DOB)."""
    if not dep or not emp:
        return False
    _suf = re.compile(r"\b(jr|sr|ii|iii|iv)\b", re.I)
    df = re.sub(r"[^a-z]", "", _suf.sub("", (dep.first or "")).strip().split()[0] if _suf.sub("", (dep.first or "")).strip() else "").lower()
    ef = re.sub(r"[^a-z]", "", _suf.sub("", (emp.first or "")).strip().split()[0] if _suf.sub("", (emp.first or "")).strip() else "").lower()
    dl = re.sub(r"[^a-z]", "", _suf.sub("", (dep.last or ""))).lower()
    el = re.sub(r"[^a-z]", "", _suf.sub("", (emp.last or ""))).lower()
    if not df or not dl or df != ef or dl != el:
        return False
    if dep.dob and emp.dob:
        return dep.dob == emp.dob
    # If one DOB is missing, treat as same person unless explicitly labeled Child/Spouse
    rel_explicit = std_relationship(dep.rel_raw) if dep.rel_raw else ""
    return rel_explicit not in ("CH", "SP", "DP")


def _tier_admits_dep(tier: str, dep_role: str, rel_raw: str = "") -> bool:
    """True when an employee's medical coverage tier permits a dependent of `dep_role` (SP/DP/CH).
    Generic dependents (rel_raw='Dependent') are compatible with any dependent-bearing tier until role inference runs."""
    t = (tier or "").strip().upper()
    if _is_generic_dependent_rel(rel_raw):
        return t in ("ES", "EC", "FAM", "EF", "COUPLE", "FAMILY")
    r = (dep_role or "").strip().upper()
    if r in ("SP", "DP"):
        return t in ("ES", "FAM", "EF", "COUPLE", "FAMILY")
    if r == "CH":
        return t in ("EC", "FAM", "EF", "FAMILY")
    return t in ("ES", "EC", "FAM", "EF", "COUPLE", "FAMILY")


def _positional_owner_plausible(dep: Person, emp: Person) -> bool:
    """Is the employee directly above a dependent row a plausible owner of it?
    Requires a dependent-bearing (or unknown) tier compatible with the dependent's role and a shared household signal (ZIP or surname token)."""
    tier = (emp.coverage or "").upper()
    if tier and not _tier_admits_dep(tier, dep.role, dep.rel_raw):
        return False
    d_zip, e_zip = (dep.zip or "")[:5], (emp.zip or "")[:5]
    if d_zip and e_zip:
        return d_zip == e_zip
    d_tok = set(re.findall(r"[a-z]+", (dep.last or "").lower()))
    e_tok = set(re.findall(r"[a-z]+", (emp.last or "").lower()))
    return bool(d_tok & e_tok) or not (d_tok and e_tok)


_GENERIC_DEP_WORDS = {"dependent", "dependant", "dep", "d"}


def _is_generic_dependent_rel(rel_raw: str) -> bool:
    """True when the source explicitly says 'dependent' without spouse/child detail."""
    s = clean(rel_raw).lower()
    if not s:
        return False
    if s in _GENERIC_DEP_WORDS or s == "0":
        return True
    first_tok = re.split(r"[\s\(\[\-:;,/]+", s)[0]
    if first_tok in _GENERIC_DEP_WORDS:
        return True
    return bool(re.search(r"\b(spouse|sp)\b", s) and re.search(r"\b(child|children|ch)\b", s))


def _infer_generic_dependent_roles(emp: Person, eff) -> None:
    """Assign SP vs CH to generic dependents from the employee's coverage tier and ages.
    ES -> the dependent is the spouse; EC -> all children; FAM -> the adult closest in age to the
    employee is the spouse, everyone else a child. Explicit relationships are never overridden."""
    import datetime as _d
    generic = [d for d in emp.dependents if _is_generic_dependent_rel(d.rel_raw)]
    if not generic:
        return
    tier = (emp.coverage or "").upper()
    if any(d.role in ("SP", "DP") and not _is_generic_dependent_rel(d.rel_raw) for d in emp.dependents):
        tier = "EC"  # spouse already explicit: remaining generic dependents are children
    ref = eff or _d.date.today()

    def _age(p):
        b = p.dob.date() if isinstance(p.dob, _d.datetime) else p.dob
        return None if not b else ref.year - b.year - ((ref.month, ref.day) < (b.month, b.day))

    spouse = None
    if tier in ("ES", "COUPLE") and len(generic) == 1:
        spouse = generic[0]
    elif tier in ("FAM", "EF", "ES", "COUPLE"):
        e_age = _age(emp)
        adults = [d for d in generic if (_age(d) or 0) >= 18]
        if adults:
            spouse = min(adults, key=lambda d: abs((_age(d) or 0) - (e_age or _age(d) or 0)))
    for d in generic:
        d.role = "SP" if d is spouse else "CH"
        d.notes = [n for n in d.notes if not str(n[0]).startswith(
            ("Missing Dependent Relationship", "Unrecognised Relationship"))]


def _link_dependents(st: _State, effective_date=None) -> None:
    cand_deps_by_emp: dict[int, list[Person]] = {}
    for ref in st.dep_refs:
        p = ref.person
        emp = None
        if ref.sub_id and ref.sub_id in st.by_id:
            emp = st.by_id[ref.sub_id]
        elif ref.emp_key:
            cands = _match_employee_by_name(st, emp_key=ref.emp_key)
            if cands:
                emp = cands[0]

        # Stacked-roster positional evidence (dependent rows directly beneath their employee) outranks
        # surname/address heuristics when the positional employee's tier admits dependents. Otherwise a
        # same-surname household member (e.g. a waived spouse also listed as an employee) steals the family.
        # Exception: if the positional employee has BOTH a conflicting surname AND a conflicting 5-digit ZIP,
        # and an exact same-surname + same-5-digit-ZIP employee exists (e.g. cross-entity dependent placed
        # on the other entity's census file), defer to the exact surname+ZIP household pass below.
        _pos_zip_surname_conflict = False
        if emp is None and ref.positional is not None and not (ref.sub_id or ref.emp_key) and p.last and p.zip:
            _d_last_a = re.sub(r"[^a-z0-9]", "", p.last.lower())
            _p_zip5 = p.zip[:5]
            _pos_last_a = re.sub(r"[^a-z0-9]", "", (ref.positional.last or "").lower())
            _pos_zip5 = (ref.positional.zip or "")[:5]
            if _d_last_a and _p_zip5 and _pos_last_a != _d_last_a and _pos_zip5 and _pos_zip5 != _p_zip5:
                _has_exact_hh_emp = any(
                    not str(getattr(c, "disposition", "") or "").startswith("EXCLUDE_")
                    and re.sub(r"[^a-z0-9]", "", (c.last or "").lower()) == _d_last_a
                    and (c.zip or "")[:5] == _p_zip5
                    for c in st.employees
                )
                if _has_exact_hh_emp:
                    _pos_zip_surname_conflict = True
        if (emp is None and ref.positional is not None and not (ref.sub_id or ref.emp_key)
                and not _pos_zip_surname_conflict
                and _positional_owner_plausible(p, ref.positional)):
            emp = ref.positional

        # Address & Household matching pass
        if emp is None and p.address:
            p_addr = p.address.strip().lower()
            p_zip = p.zip[:5] if p.zip else ""
            for candidate in st.employees:
                c_addr = getattr(candidate, "address", "").strip().lower()
                c_zip = candidate.zip[:5] if candidate.zip else ""
                if c_addr and c_addr == p_addr and (not p_zip or not c_zip or p_zip == c_zip):
                    emp = candidate
                    break

        # Compound / Shared Surname with Zip matching pass (preferring tier-compatible subscribers)
        if emp is None and p.last:
            d_last = re.sub(r"[^a-z0-9]", "", p.last).lower()
            p_zip = p.zip[:5] if p.zip else ""
            surname_zip_cands = []
            for candidate in st.employees:
                if str(getattr(candidate, "disposition", "") or "").startswith("EXCLUDE_"):
                    continue
                c_last = re.sub(r"[^a-z0-9]", "", candidate.last).lower()
                c_zip = candidate.zip[:5] if candidate.zip else ""
                if d_last and c_last and (d_last == c_last or d_last in c_last or c_last in d_last) and (p_zip and p_zip == c_zip):
                    surname_zip_cands.append(candidate)
            if surname_zip_cands:
                tier_ok = [c for c in surname_zip_cands if _tier_admits_dep(c.coverage, p.role, p.rel_raw)]
                emp = tier_ok[0] if tier_ok else surname_zip_cands[0]

        # Different-Surname Household matching pass (Exact 5-digit ZIP + Tier-Admitting Employee):
        # Handles separate Dependent tabs where a spouse/child has a different last name (e.g. maiden/blended surname)
        # and shares the exact 5-digit residential ZIP with the only employee whose medical tier admits that dependent role.
        if emp is None and p.zip and len(p.zip[:5]) == 5:
            p_zip = p.zip[:5]
            zip_tier_cands = [
                c for c in st.employees
                if not str(getattr(c, "disposition", "") or "").startswith("EXCLUDE_")
                and (c.zip or "")[:5] == p_zip
                and _tier_admits_dep(c.coverage, p.role, p.rel_raw)
            ]
            if len(zip_tier_cands) == 1:
                emp = zip_tier_cands[0]
            elif len(zip_tier_cands) > 1:
                # Narrow by matching plan if available
                if p.plan:
                    plan_ok = [c for c in zip_tier_cands if c.plan and c.plan.strip().lower() == p.plan.strip().lower()]
                    if len(plan_ok) == 1:
                        emp = plan_ok[0]
                # Narrow by positional subscriber if it is among the tier-compatible ZIP candidates
                if emp is None and ref.positional in zip_tier_cands:
                    emp = ref.positional
                # For SP/DP, prefer a tier-compatible candidate who does not already have a linked spouse
                if emp is None and (p.role or "").upper() in ("SP", "DP"):
                    no_sp = [
                        c for c in zip_tier_cands
                        if not any((d.role or "").upper() in ("SP", "DP") for d in cand_deps_by_emp.get(id(c), []))
                    ]
                    if len(no_sp) == 1:
                        emp = no_sp[0]

        if emp is None and ref.positional is not None and not (ref.sub_id or ref.emp_key):
            same_table_pos = (ref.file, ref.table) in st.tables_of.get(id(ref.positional), set())
            pos_zip = (ref.positional.zip or "")[:5]
            dep_zip = (p.zip or "")[:5]
            pos_tier = (ref.positional.coverage or "").strip().upper()
            zip_conflicts = bool(pos_zip and dep_zip and pos_zip != dep_zip)
            tier_conflicts = bool(pos_tier and not _tier_admits_dep(pos_tier, p.role, p.rel_raw))
            pos_last = re.sub(r"[^a-z0-9]", "", (ref.positional.last or "").lower())
            dep_last = re.sub(r"[^a-z0-9]", "", (p.last or "").lower())
            same_surname = bool(pos_last and dep_last and (pos_last == dep_last or pos_last in dep_last or dep_last in pos_last))
            if same_table_pos:
                # Attach stacked continuation row to the preceding employee ONLY when non-medical
                # OR at least household/tier signals don't all conflict simultaneously.
                # Prevents silently attaching a medical dependent to an unrelated EE-only stranger
                # (different surname + different ZIP + EE-only tier) and dropping them as EXCLUDE_NON_MEDICAL.
                if ref.is_non_med or not (zip_conflicts and tier_conflicts and not same_surname):
                    emp = ref.positional
            else:
                if not zip_conflicts and not tier_conflicts:
                    emp = ref.positional
        if emp is None:
            if ref.is_non_med:
                p.disposition = "EXCLUDE_NON_MEDICAL_ONLY"
                st.census.excluded_dependents.append(p)
            else:
                p.disposition = "UNRESOLVED"
                p.note("Unassigned Dependent - No Matching Subscriber", red=True)
                st.census.unassigned_dependents.append(p)
            continue

        # Enforce hard self-dependent invariant: never allow an employee to be linked as their own dependent
        if _is_same_person_as_subscriber(p, emp):
            _fill(emp, gender=p.gender, dob=p.dob, zip=p.zip)
            continue

        dk = name_key(p.first, p.last)
        emp_cand_list = cand_deps_by_emp.setdefault(id(emp), [])
        dup = None
        for d in emp_cand_list:
            p_valid_fn = bool(p.first and is_valid_person_name(p.first))
            d_valid_fn = bool(d.first and is_valid_person_name(d.first))
            same_role = (d.role == p.role)
            if not p_valid_fn or not d_valid_fn:
                # Unnamed / placeholder-first-name dependents (e.g. "(name not provided)") under the same
                # subscriber are distinct people unless they match on BOTH role and exact DOB.
                if same_role and d.dob and p.dob and d.dob == p.dob and d.last.lower() == p.last.lower():
                    dup = d
                    break
                continue
            p_first_primary = p.first.split()[0].lower() if p.first else ""
            d_first_primary = d.first.split()[0].lower() if d.first else ""
            same_name = (name_key(d.first, d.last) == dk or (
                p_first_primary and p_first_primary == d_first_primary and d.last.lower() == p.last.lower()))
            if same_name and (d.dob == p.dob or not d.dob or not p.dob or same_role):
                dup = d
                break
        if dup:                                           # same dependent across lines/files/tabs
            had_dob = bool(dup.dob)
            if dup.dob and p.dob and dup.dob != p.dob:
                # Same subscriber + same dependent name + same role with conflicting source DOBs
                # (e.g. child row erroneously given spouse's DOB in one benefit line):
                # merge into 1 record, prefer the younger (child) DOB for CH, and annotate the conflict.
                d1, d2 = dup.dob, p.dob
                chosen = max(d1, d2) if dup.role == "CH" else d1
                other = d2 if chosen == d1 else d1
                dup.dob = chosen
                dup.note(
                    f"Duplicate dependent entry with conflicting source DOBs ({other.strftime('%m/%d/%Y')} vs {chosen.strftime('%m/%d/%Y')}); "
                    f"retained {chosen.strftime('%m/%d/%Y')} - please confirm",
                    red=True,
                )
            if p.gender_candidates:
                dup.gender_candidates.extend(p.gender_candidates)
                _resolve_person_gender(dup)
            if p.coverage_associations:
                dup.coverage_associations.extend(p.coverage_associations)
            _fill(dup, first=p.first, last=p.last, gender=p.gender, dob=p.dob, zip=p.zip)
            # keep the fuller legal name (e.g. 'Jolan Ridwan' over 'Jolan')
            if p.first and len(p.first) > len(dup.first or ""):
                dup.first = p.first
            p_rel = std_relationship(p.rel_raw) if p.rel_raw else ""
            d_rel = std_relationship(dup.rel_raw) if dup.rel_raw else ""
            if p_rel in ("SP", "DP", "CH") and d_rel not in ("SP", "DP", "CH"):
                dup.role, dup.rel_raw = p_rel, p.rel_raw    # explicit relationship beats a defaulted one
                dup.notes = [n for n in dup.notes if not str(n[0]).startswith(
                    ("Missing Dependent Relationship", "Unrecognised Relationship"))]
            elif p.role in ("SP", "DP", "CH") and dup.role not in ("SP", "DP", "CH"):
                dup.role = p.role
            elif p.role in ("SP", "DP") and dup.role not in ("SP", "DP") and d_rel != "CH":
                dup.role = p.role
            if not had_dob and dup.dob:
                dup.notes = [n for n in dup.notes if n[0] != "Missing Date of Birth"]
            dup.subscriber_id = emp.record_id
            dup.employee = emp
            if getattr(dup, "_saw_med_obs", False) and not ref.is_non_med:
                st.census.dependent_merges += 1
            dup._saw_med_obs = getattr(dup, "_saw_med_obs", False) or (not ref.is_non_med)
            continue
        p._saw_med_obs = not ref.is_non_med
        p.employee = emp
        p.subscriber_id = emp.record_id
        emp_cand_list.append(p)

    # Partition candidate dependents into active medical vs excluded non-medical-only
    for emp in st.employees:
        emp_has_active_cov = bool(emp.coverage and emp.coverage.upper() in ("EE", "ES", "EC", "FAM", "EF", "COUPLE"))
        emp_is_waived = bool(
            (not emp_has_active_cov and is_effective_waive_reason(
                getattr(emp, "waive_reason", ""),
                coverage=emp.coverage,
                cov_raw=getattr(emp, "cov_raw", ""),
                plan=getattr(emp, "plan", ""),
            )) or
            (emp.cov_raw and clean(emp.cov_raw).lower() in ("waived", "wo", "waiver", "opt out", "opted out")) or
            (emp.coverage and emp.coverage.upper() in ("WO", "RC", "NE", "WP"))
        )
        for d in cand_deps_by_emp.get(id(emp), []):
            d_has_active_cov = bool(getattr(d, "coverage", "") and d.coverage.upper() in ("EE", "ES", "EC", "FAM", "EF", "COUPLE"))
            d_is_waived = bool(
                (not d_has_active_cov and is_effective_waive_reason(
                    getattr(d, "waive_reason", ""),
                    coverage=getattr(d, "coverage", ""),
                    cov_raw=getattr(d, "cov_raw", ""),
                    plan=getattr(d, "plan", ""),
                )) or
                (getattr(d, "cov_raw", "") and clean(d.cov_raw).lower() in ("waived", "wo", "waiver", "opt out", "opted out")) or
                (getattr(d, "coverage", "") and d.coverage.upper() in ("WO", "RC", "NE", "WP"))
            )
            has_med = (not emp_is_waived and not d_is_waived) and (
                getattr(d, "_saw_med_obs", False) or any(
                    a.get("is_medical", True) for a in d.coverage_associations
                )
            )
            if has_med:
                d.disposition = "INCLUDE_ACTIVE_MEDICAL"
                emp.dependents.append(d)
            else:
                d.disposition = "EXCLUDE_NON_MEDICAL_ONLY"
                d.eligibility_status = "EXCLUDED_NON_MEDICAL"
                st.census.excluded_dependents.append(d)

    import datetime
    from comparator import tier_from_deps

    eff = effective_date
    if isinstance(eff, datetime.datetime):
        eff = eff.date()

    has_medical_roster = st.has_cov_col or any(e.plan for e in st.employees)

    # Stacked Family-Block Dual-Employee Reconciliation:
    # When two consecutive employees in the same household (same surname + same 5-digit ZIP) both carry
    # FAM/EF coverage and only the second employee captured the stacked child rows directly beneath them
    # (leaving the primary FAM employee above with 0 dependents and the family with no SP row),
    # link the children + a spouse (SP) copy of the second employee under the primary FAM subscriber
    # and set the second employee's own subscriber row to WO (waived own policy as covered spouse).
    for idx_e in range(len(st.employees) - 1):
        emp_a = st.employees[idx_e]
        emp_b = st.employees[idx_e + 1]
        comb_deps = list(emp_a.dependents) + list(emp_b.dependents)
        if (
            (emp_a.coverage or "").upper() in ("FAM", "EF")
            and (emp_b.coverage or "").upper() in ("FAM", "EF")
            and emp_a.last and emp_b.last and emp_a.last.strip().lower() == emp_b.last.strip().lower()
            and emp_a.zip and emp_b.zip and emp_a.zip[:5] == emp_b.zip[:5]
            and (not emp_a.dependents or not emp_b.dependents)
            and comb_deps
            and not any(d.role in ("SP", "DP") and not _is_generic_dependent_rel(d.rel_raw) for d in comb_deps)
        ):
            sp_dep = Person(
                role="SP",
                first=emp_b.first,
                last=emp_b.last,
                gender=emp_b.gender,
                dob=emp_b.dob,
                zip=emp_b.zip,
                coverage=emp_a.coverage,
                cobra=emp_a.cobra or "N",
                plan=emp_a.plan,
                source=emp_b.source,
                rel_raw="SP",
                record_id=f"{emp_b.record_id}_sp",
                subscriber_id=emp_a.record_id,
                employee=emp_a,
                eligibility_status="DEPENDENT",
                disposition="INCLUDE_ACTIVE_MEDICAL",
                gender_resolution_status=emp_b.gender_resolution_status,
            )
            emp_a.dependents = [sp_dep]
            for ch_d in comb_deps:
                ch_d.employee = emp_a
                ch_d.subscriber_id = emp_a.record_id
                emp_a.dependents.append(ch_d)
            emp_b.dependents.clear()
            emp_b.coverage = "WO"
            emp_b.plan = "NA"
            emp_b.disposition = "RETAIN_MEDICAL_STATUS"
            emp_b.eligibility_status = "WAIVED"
            st.census.raw_dependent_rows += 1

    for emp in st.employees:
        # If employee has genuine waiver evidence without an explicit active medical tier, enforce WO immediately
        emp_has_active_tier = bool(emp.coverage and emp.coverage.upper() in ("EE", "ES", "EC", "FAM", "EF", "COUPLE"))
        if (
            (not emp_has_active_tier and is_effective_waive_reason(
                getattr(emp, "waive_reason", ""),
                coverage=emp.coverage,
                cov_raw=getattr(emp, "cov_raw", ""),
                plan=getattr(emp, "plan", ""),
            ))
            or (emp.cov_raw and clean(emp.cov_raw).lower() in ("waived", "wo", "waiver", "opt out", "opted out", "w"))
        ):
            emp.coverage = "WO"
            if not emp.plan:
                emp.plan = "NA"
            if not emp.cobra:
                emp.cobra = "N"
            continue

        # Determine employee coverage tier if unassigned or generic "enrolled"
        if not emp.coverage or emp.coverage.lower() in ("enrolled", "active", "yes", "y", "true"):
            notes_str = " ".join(str(n) for n in (emp.notes or [])).lower()
            if emp.cov_raw and (emp.cov_raw.upper() in ("WO", "WAIVED", "NE", "WP", "RC", "W", "P") or clean(emp.cov_raw).lower() in ("probation", "probationary")):
                if emp.cov_raw.upper() in ("WO", "WAIVED", "W"):
                    emp.coverage = "WO"
                elif emp.cov_raw.upper() in ("WP", "P") or clean(emp.cov_raw).lower() in ("probation", "probationary"):
                    emp.coverage = "WP"
                else:
                    emp.coverage = emp.cov_raw.upper()
            elif any(k in notes_str for k in ("probation", "probationary", "waiting period", "not yet eligible")):
                emp.coverage = "WP"
            elif any(k in notes_str for k in ("waived", "opt out", "declined")):
                emp.coverage = "WO"
            elif emp.cov_raw and emp.cov_raw.lower() in ("enrolled", "active", "yes", "y", "true"):
                emp.coverage = tier_from_deps(emp)
            elif not emp.plan and getattr(emp, "coverage_associations", None) and all(
                not a.get("is_medical", True) for a in emp.coverage_associations
            ):
                # Section 9.2 & 21: employee appears ONLY on non-medical/statutory benefit rows
                # (e.g. NY DBL/PFL, Dental, Vision) with zero medical election rows and no explicit
                # waiver statement -> leave medical coverage blank (status not provided; never fabricate WO).
                emp.coverage = ""
                if not emp.cobra:
                    emp.cobra = "N"
            elif has_medical_roster and not emp.plan:
                # Non-enrolled status (NE/WP/WO) is resolved structurally later by
                # refine_non_enrolled_statuses(), once the invoice period and declared waiting period
                # are known. Leave the status unset here rather than guess.
                emp.coverage = ""
            else:
                emp.coverage = tier_from_deps(emp)

        if emp.coverage in ("WO", "NE", "WP") and not emp.plan:
            emp.plan = "NA"
            if not emp.cobra:
                emp.cobra = "N"

        # Propagate coverage, cobra, zip, and plan to linked dependents
        _infer_generic_dependent_roles(emp, eff)
        sync_dependent_coverage_tiers(emp)
        for dep in emp.dependents:
            dep.employee = emp
            dep.subscriber_id = emp.record_id
            if not dep.cobra:
                dep.cobra = emp.cobra or "N"
            if not dep.zip and emp.zip:
                dep.zip = emp.zip
            if not dep.plan and emp.plan:
                dep.plan = emp.plan
            dep.eligibility_status = "DEPENDENT"

            # Check child turning 26 or older on proposed effective date
            if dep.role == "CH" and dep.dob and eff:
                d = dep.dob.date() if isinstance(dep.dob, datetime.datetime) else dep.dob
                age = eff.year - d.year - ((eff.month, eff.day) < (d.month, d.day))
                if age >= 26:
                    eff_str = eff.strftime("%m/%d/%Y")
                    dep.note(f"Child age {age} on {eff_str} effective date - verify dependent eligibility", red=False, orange=True)


def _order_output(st: _State) -> None:
    # Preserve original census employee order so reviewers can compare side-by-side
    out: list[Person] = []
    for emp in st.employees:
        if str(getattr(emp, "disposition", "") or "").startswith("EXCLUDE_"):
            continue
        out.append(emp)
        for dep in emp.dependents:
            if getattr(dep, "disposition", "").startswith("EXCLUDE_"):
                continue
            out.append(dep)
    for dep in st.census.unassigned_dependents:
        if getattr(dep, "disposition", "").startswith("EXCLUDE_"):
            continue
        out.append(dep)
    st.census.people = out
    st.census.raw_dependent_rows = len([p for p in out if p.role != "EE"]) + st.census.dependent_merges

    # Finalize sequential Data Row numbers and Sub Row links only after output order is finalized
    recalculate_row_numbers(st.census)
    update_candidate_dispositions(st.census)



def _doc_to_census_text(doc: RawDoc) -> str:
    """Prepare comprehensive structured text representation of doc for LLM semantic extraction."""
    parts = []
    if doc.tables:
        for t in doc.tables:
            parts.append(f"=== Sheet: {t.name} ===")
            df = t.df.dropna(how="all").reset_index(drop=True)
            for _, row in df.iterrows():
                row_str = " | ".join("" if pd.isna(c) else str(c).strip() for c in row)
                if row_str.replace("|", "").strip():
                    parts.append(row_str)
    elif doc.text:
        parts.append(doc.text)
    return "\n".join(parts)


NON_CENSUS_SHEET_NAMES = {
    "data", "generic conv", "generic_conv", "data validation", "data_validation",
    "validation", "lookup", "lookups", "codes", "code", "reference", "ref",
    "instructions", "instruction", "dropdowns", "dropdown", "config", "settings",
    "example", "examples", "sample", "samples", "metadata", "summary",
    "census summary", "rate sheet", "rates", "plans", "tier rates", "lists",
}

_TEMPLATE_EXAMPLE_PERSONAS = {
    ("john", "doe"), ("jane", "doe"), ("johnny", "doe"), ("baby", "doe"), ("junior", "doe"),
    ("bob", "smith"), ("dan", "smith"), ("danielle", "smith"),
    ("bruce", "wayne"), ("jack", "wayne"),
    ("peter", "parker"), ("cindy", "parker"), ("caden", "parker"),
    ("victoria", "parker"), ("bruna", "andrea"), ("joseph", "abel"),
    ("sabrina", "abel"), ("marco", "russo sr"), ("marco", "russo jr"),
}

_PLACEHOLDER_PLANS = {"plan abc", "plan def", "plan xyz", "sample plan", "example plan"}
_PLACEHOLDER_PLAN_RE = re.compile(r"^(?:plan\s+(?:abc|def|xyz|123)|(?:sample|example|test|dummy)\s+plan)\b", re.I)


def _is_non_census_or_example_sheet(tname: str, df: pd.DataFrame) -> bool:
    """Unified gate (P0.1 & P0.2): Return True if a sheet is a non-census lookup/reference tab
    or a template example/sample sheet (by sheet name or placeholder content)."""
    clean_name = str(tname or "").strip().lower()
    if clean_name in NON_CENSUS_SHEET_NAMES:
        return True
    if any(tok in clean_name for tok in (
        "example", "sample", "data validation", "generic conv", "generic_conv",
        "internal use", "definitions", "ichra", "disclosure", "medical costs",
        "medical alt", "cost analysis", "company info", "company information",
        "proposal", "benefit & cost",
    )):
        return True
    if not isinstance(df, pd.DataFrame) or df.empty:
        return False

    # Content-based check for template example/sample rosters (e.g. Plan ABC/DEF, Bruce Wayne, Peter Parker, Jane Doe)
    hdr = detect_header(df)
    if not hdr:
        return False
    b_df = body(df, hdr)
    if b_df.empty:
        return False
    persona_hits = 0
    placeholder_plan_hits = 0
    real_person_rows = 0
    for _, series in b_df.head(35).iterrows():
        r = _Row(hdr, series)
        fn, ln = _names(r)
        is_persona = bool(fn and ln and (fn.strip().lower(), ln.strip().lower()) in _TEMPLATE_EXAMPLE_PERSONAS)
        if is_persona:
            persona_hits += 1
        p_val = r.t("plan").strip().lower() if "plan" in hdr.columns else ""
        is_ph_plan = bool(p_val and (p_val in _PLACEHOLDER_PLANS or _PLACEHOLDER_PLAN_RE.search(p_val)))
        if is_ph_plan:
            placeholder_plan_hits += 1
        if fn and ln and not is_persona and not is_ph_plan:
            real_person_rows += 1
    # Only skip the ENTIRE sheet as an example tab if it is NOT a real census sheet with an inline
    # Example: header block above real employees (e.g. John/Jane/Johnny Doe followed by real rows).
    if real_person_rows == 0 and (
        persona_hits >= 2 or placeholder_plan_hits >= 2 or (persona_hits >= 1 and placeholder_plan_hits >= 1)
    ):
        log.info("Skipping template example/sample sheet '%s' (persona_hits=%d, placeholder_plans=%d)",
                 tname, persona_hits, placeholder_plan_hits)
        return True
    return False


def _is_candidate_census_table(tname: str, df: pd.DataFrame) -> bool:
    """Return True if this sheet/table plausibly contains employee census rows."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return False
    if _is_non_census_or_example_sheet(tname, df):
        return False
    # Safety cap: Fallback LLM extraction is designed for small/unstructured rosters.
    # Large sheets with >500 rows are database tables or internal reference data, never individual prospect rosters.
    if len(df) > 500:
        return False
    # Check headers and top sample rows for at least 2 distinct census markers
    census_markers = ("first", "last", "name", "dob", "birth", "ssn", "tier", "plan", "cov", "relation", "gender", "ee", "subscriber")
    found_markers = set()
    all_check_vals = [norm_key(clean(c)) for c in df.columns]
    sample_rows = min(10, len(df))
    for idx in range(sample_rows):
        all_check_vals.extend(norm_key(clean(c)) for c in df.iloc[idx].tolist())
    for val in all_check_vals:
        for m in census_markers:
            if m in val:
                found_markers.add(m)
    return len(found_markers) >= 2


def _extract_census_rows_smart(doc: RawDoc) -> list[dict]:
    """Extract census rows using Claude Anthropic, with smart chunking for large rosters."""
    from llm_client import extract_census_rows

    all_rows: list[dict] = []
    if doc.tables:
        for t in doc.tables:
            if not _is_candidate_census_table(t.name, t.df):
                log.debug("Skipping non-census/reference sheet %s in %s", t.name, doc.name)
                continue
            df = t.df.dropna(how="all").reset_index(drop=True)
            if df.empty:
                continue

            # Identify the header row index (first row containing typical census column markers)
            header_idx = 0
            for idx in range(min(15, len(df))):
                row_vals = [clean(c) for c in df.iloc[idx].tolist()]
                if any(k in norm_key(c) for c in row_vals for k in ("first", "last", "name", "dob", "ssn", "tier", "plan", "cov")):
                    header_idx = idx
                    break

            header_row = " | ".join("" if pd.isna(c) else str(c).strip() for c in df.iloc[header_idx])
            data_start = header_idx + 1
            data_rows = df.iloc[data_start:].reset_index(drop=True)

            if len(data_rows) <= 25:
                table_lines = [f"=== Sheet: {t.name} ===", header_row]
                for _, row in data_rows.iterrows():
                    r_str = " | ".join("" if pd.isna(c) else str(c).strip() for c in row)
                    if r_str.replace("|", "").strip():
                        table_lines.append(r_str)
                batch = extract_census_rows("\n".join(table_lines), file_name=f"{doc.name} [{t.name}]", max_chunks=5)
                if batch:
                    all_rows.extend(batch)
            else:
                batch_size = 25
                max_chunks = 10
                chunks_done = 0
                for s_i in range(0, len(data_rows), batch_size):
                    if chunks_done >= max_chunks:
                        log.warning("Reached safety limit of %d batch chunks for %s/%s", max_chunks, doc.name, t.name)
                        break
                    e_i = min(s_i + batch_size, len(data_rows))
                    chunk_df = data_rows.iloc[s_i:e_i]
                    chunk_lines = [f"=== Sheet: {t.name} (Rows {s_i + 1} to {e_i}) ===", header_row]
                    for _, row in chunk_df.iterrows():
                        r_str = " | ".join("" if pd.isna(c) else str(c).strip() for c in row)
                        if r_str.replace("|", "").strip():
                            chunk_lines.append(r_str)
                    batch_txt = "\n".join(chunk_lines)
                    batch = extract_census_rows(batch_txt, file_name=f"{doc.name} [{t.name}]", max_chunks=2)
                    if batch:
                        all_rows.extend(batch)
                    chunks_done += 1
    elif doc.text:
        lines = [l for l in doc.text.splitlines() if l.strip()]
        if len(lines) <= 25:
            batch = extract_census_rows(doc.text, file_name=doc.name, max_chunks=5)
            if batch:
                all_rows.extend(batch)
        else:
            header_line = lines[0]
            batch_size = 25
            max_chunks = 10
            chunks_done = 0
            for s_i in range(1, len(lines), batch_size):
                if chunks_done >= max_chunks:
                    log.warning("Reached safety limit of %d batch chunks for %s", max_chunks, doc.name)
                    break
                e_i = min(s_i + batch_size, len(lines))
                chunk_lines = [header_line] + lines[s_i:e_i]
                batch = extract_census_rows("\n".join(chunk_lines), file_name=doc.name, max_chunks=2)
                if batch:
                    all_rows.extend(batch)
                chunks_done += 1
    return all_rows



def _parse_llm_census_rows(doc: RawDoc, rows: list[dict], st: _State) -> bool:
    count = 0
    for r in rows:
        flags = r.get("flags") or r.get("validation_flags") or []
        flag_text = " ".join(str(f) for f in flags) if isinstance(flags, list) else str(flags or "")

        raw_fn = clean(r.get("first_name"))
        raw_ln = clean(r.get("last_name"))
        fn = raw_fn
        ln = raw_ln

        # Validate first name: if non-name OCR noise / symbols / digits (e.g. 'P6T&L'), check if it starts with enrollment code
        cov_from_fn = ""
        if fn and not is_valid_person_name(fn):
            low_f = fn.strip().lower()
            if low_f.startswith(('p', 'probation')):
                cov_from_fn = "WP"
            elif low_f.startswith(('w', 'waiv')):
                cov_from_fn = "WO"
            # Section 10.3: Leave blank, do not guess
            fn = ""

        if ln and not is_valid_person_name(ln):
            if "," in ln or " " in ln:
                parts = split_full_name(ln)
                if parts and is_valid_person_name(parts[0]) and is_valid_person_name(parts[1]):
                    fn, ln = parts[0], parts[1]

        # Recover missing first name if compound last name or valid OCR token reported in validation flags
        if not fn:
            if ln and ("," in ln or " " in ln):
                parts = split_full_name(ln)
                if parts and is_valid_person_name(parts[0]) and is_valid_person_name(parts[1]):
                    fn, ln = parts[0], parts[1]
            elif flag_text:
                m_raw_fn = re.search(r"first name\b[^\'\"]*[\'\"`:=]+\s*([A-Za-z0-9&@\$\+\!\-]+)", flag_text, re.I)
                if m_raw_fn:
                    cand_fn = recover_ocr_name(m_raw_fn.group(1))
                    if cand_fn and len(cand_fn) >= 2 and is_valid_person_name(cand_fn):
                        fn = cand_fn

        cov_val = clean(r.get("coverage", "")) or cov_from_fn
        # Recover waiting period (WP) or waived (WO) if indicated in validation flags, raw text, or single-letter code
        if not cov_val or cov_val.lower() in ("enrolled", "active", "yes", "y", "true", ""):
            low_flags = (flag_text + " " + raw_fn).lower()
            if any(k in low_flags for k in ("probation", "probationary", "waiting period", "not yet eligible")) or re.search(r"\b(enroll\s*(?:code)?\s*[\'\"`:=]*\s*p)\b", low_flags) or re.search(r"\b([pP][0-9&@\$%\*\+=\<\>_\#/\\\|\?]+)\b", flag_text):
                cov_val = "WP"
            elif any(k in low_flags for k in ("waived", "waiving", "opt out", "declined")):
                cov_val = "WO"
        if not (fn or ln or raw_fn):
            continue
        rel = std_relationship(r.get("relationship", "EE")) or "EE"
        p = Person(rel, fn if is_valid_person_name(fn) else None, ln if is_valid_person_name(ln) else (ln or None), source=doc.name)
        p.record_id = _next_record_id(st)
        p.sub_id = clean(r.get("sub_id", ""))
        if flags:
            for f in flags:
                p.note(str(f))
        if raw_fn and not is_valid_person_name(raw_fn):
            p.note(f"Raw first name OCR token: '{raw_fn}'")

        if cov_val:
            st.has_cov_col = True
        hire_val = clean(r.get("hire_date", ""))
        if hire_val:
            st.has_hire_col = True

        _standardise(p, {
            "gender": r.get("gender"),
            "dob": r.get("dob"),
            "zip": r.get("zip"),
            "coverage": cov_val,
            "cobra": "N" if cov_val in ("WO", "WP") else r.get("cobra"),
            "plan": "NA" if cov_val in ("WO", "WP") else r.get("plan"),
            "premium": None if cov_val in ("WO", "WP") else r.get("premium"),
            "hire": hire_val,
            "effective_date": r.get("effective_date"),
            "eligibility_class": r.get("eligibility_class", ""),
            "worker_category": r.get("worker_category", ""),
            "position_status": r.get("position_status", ""),
            "waive_reason": r.get("waive_reason", ""),
            "job_title": r.get("job_title", ""),
            "salary": r.get("salary", ""),
        }, is_employee=(rel == "EE"), st=st)

        if cov_val == "WP":
            p.coverage = "WP"
            p.plan = "NA"
            p.cobra = "N"
            p.eligibility_status = "WAITING_PERIOD"

        if rel == "EE":
            _register_employee(p, doc.name, st, tname="__llm__")
        else:
            st.census.raw_dependent_rows += 1
            st.saw_dependent_source = True
            sub_name = clean(r.get("subscriber_name"))
            st.dep_refs.append(_DepRef(person=p, emp_key=name_key(*split_full_name(sub_name)) if sub_name else "", file=doc.name))
        count += 1
    return count > 0



def _sheet_person_names_and_info(tname: str, df: pd.DataFrame) -> tuple[set[tuple[str, str]], bool, bool, bool]:
    """Return (valid_person_names, is_dep_sheet, has_cov_and_dob, has_plan_values) for primary-sheet selection."""
    hdr = detect_header(df)
    if not hdr:
        return set(), False, False, False
    cols = hdr.columns
    is_dep_sheet = bool(
        any(k in cols for k in ("dep_first", "dep_last", "dep_full"))
        or "dependent" in str(tname or "").lower()
    )
    has_cov_and_dob = ("coverage" in cols and "dob" in cols and "relationship" in cols)
    b_df = body(df, hdr)
    names: set[tuple[str, str]] = set()
    has_plan_vals = False
    for _, series in b_df.iterrows():
        r = _Row(hdr, series)
        non_empty = [clean(v) for v in series.tolist() if clean(v)]
        if not non_empty:
            continue
        first_ne = non_empty[0].lower()
        if first_ne in ("ex", "example", "sample", "eg", "e.g.", "ex.", "example:"):
            continue
        fn, ln = _names(r)
        if fn and ln and (is_valid_person_name(fn) or is_valid_person_name(ln)):
            names.add((fn.strip().lower().split()[0], ln.strip().lower()))
            if "plan" in cols and clean(r.g("plan")) and clean(r.g("plan")).lower() not in ("na", "n/a", "none", "*plan name"):
                has_plan_vals = True
    return names, is_dep_sheet, has_cov_and_dob, has_plan_vals


def _prepare_doc_tables(doc: RawDoc) -> list[tuple[str, pd.DataFrame]]:
    raw_tables = [(t.name, t.df) for t in doc.tables if not _is_non_census_or_example_sheet(t.name, t.df)]
    if len(raw_tables) <= 1:
        return raw_tables

    combined = []
    skip_indices = set()
    for i in range(len(raw_tables)):
        if i in skip_indices:
            continue
        name_i, df_i = raw_tables[i]
        h_i = detect_header(df_i)
        if not h_i or not any(k in h_i.columns for k in ("first_name", "last_name", "full_name")):
            combined.append((name_i, df_i))
            continue

        b_i = body(df_i, h_i)
        matched_j = None
        for j in range(i + 1, len(raw_tables)):
            if j in skip_indices:
                continue
            name_j, df_j = raw_tables[j]
            h_j = detect_header(df_j)
            if not h_j or not any(k in h_j.columns for k in ("first_name", "last_name", "full_name")):
                continue
            b_j = body(df_j, h_j)
            if len(b_i) != len(b_j) or len(b_i) == 0:
                continue
            aligned = True
            for r_idx in range(len(b_i)):
                fn_i = clean(b_i.iloc[r_idx, h_i.columns.get("first_name", 0)]) if "first_name" in h_i.columns else ""
                ln_i = clean(b_i.iloc[r_idx, h_i.columns.get("last_name", 0)]) if "last_name" in h_i.columns else ""
                fn_j = clean(b_j.iloc[r_idx, h_j.columns.get("first_name", 0)]) if "first_name" in h_j.columns else ""
                ln_j = clean(b_j.iloc[r_idx, h_j.columns.get("last_name", 0)]) if "last_name" in h_j.columns else ""
                if name_key(fn_i, ln_i) != name_key(fn_j, ln_j):
                    aligned = False
                    break
            if aligned:
                matched_j = j
                break

        if matched_j is not None:
            skip_indices.add(matched_j)
            name_j, df_j = raw_tables[matched_j]
            h_j = detect_header(df_j)
            b_j = body(df_j, h_j)
            hdr_combined = h_i.labels + h_j.labels
            rows_combined = [hdr_combined]
            for r_idx in range(len(b_i)):
                r1 = [clean(v) for v in b_i.iloc[r_idx].tolist()]
                r2 = [clean(v) for v in b_j.iloc[r_idx].tolist()]
                rows_combined.append(r1 + r2)
            df_merged = pd.DataFrame(rows_combined)
            combined.append((f"{name_i}+{name_j}", df_merged))
        else:
            combined.append((name_i, df_i))

    # P0.1 Primary vs. Secondary Sheet Selection for multi-sheet Excel census workbooks:
    # When one sheet is a comprehensive primary census roster (has relationship + coverage + dob and >= 5 people),
    # exclude secondary conversion/template/macro tabs (e.g. 'SAIL', 'CRQS Census', 'Census Template', 'BCBS MI', 'UHC')
    # whose valid person names are empty or a subset (>= 80% overlap) of the primary sheet and carry no distinct plans.
    is_excel = getattr(doc, "ext", "").lower() in (".xlsx", ".xls", ".xlsm", ".ods") or (
        getattr(doc, "path", None) and getattr(doc.path, "suffix", "").lower() in (".xlsx", ".xls", ".xlsm", ".ods")
    )
    if is_excel and len(combined) > 1:
        sheet_infos = [
            (idx, tname, tdf, *_sheet_person_names_and_info(tname, tdf))
            for idx, (tname, tdf) in enumerate(combined)
        ]
        primary_candidates = [info for info in sheet_infos if info[5] and len(info[3]) >= 5]
        if primary_candidates:
            primary_candidates.sort(key=lambda x: len(x[3]), reverse=True)
            pri_idx, pri_name, _, pri_names, _, _, pri_has_plans = primary_candidates[0]
            filtered = []
            for idx, tname, tdf, names_j, is_dep_j, _, has_plans_j in sheet_infos:
                if idx == pri_idx or is_dep_j:
                    filtered.append((tname, tdf))
                    continue
                if any(w in tname.lower() for w in ("note", "company", "info", "summary", "population")):
                    filtered.append((tname, tdf))
                    continue
                if not names_j:
                    log.info("Skipping empty/template sheet '%s' in %s (primary sheet is '%s')", tname, doc.name, pri_name)
                    continue
                overlap = len(names_j & pri_names) / len(names_j)
                if overlap >= 0.80 and len(names_j) <= len(pri_names) and (not has_plans_j or pri_has_plans):
                    log.info("Skipping redundant conversion/template sheet '%s' in %s (%d/%d names in primary sheet '%s')",
                             tname, doc.name, len(names_j & pri_names), len(names_j), pri_name)
                    continue
                filtered.append((tname, tdf))
            return filtered

    return combined


# ----------------------------------------------------------------- public ---
def build_census(
    census_docs: list[RawDoc],
    effective_date=None,
    tracer=None,
    anchored_medical_plans: Optional[set[str]] = None,
    force_llm_remap: bool = False,
    blueprint: Any = None,
) -> tuple[Census, dict]:
    st = _State()
    if anchored_medical_plans:
        st.anchored_medical_plans.update(clean(p).lower().strip() for p in anchored_medical_plans if clean(p))
    # Prioritize FINAL / Revised dedicated census spreadsheets ahead of drafts and auxiliary files (Section 6 / 8.1)
    _FINAL_NAME_RE = re.compile(r"(?:^|[^a-z0-9])(final|revised|updated)(?:$|[^a-z0-9])", re.I)
    _COMPILED_NAME_RE = re.compile(r"(?:^|[^a-z0-9])(compiled|enrollment)(?:$|[^a-z0-9])", re.I)

    def _census_doc_sort_key(d: RawDoc) -> tuple[int, int]:
        is_sheet = bool(getattr(d, "path", None) and getattr(d.path, "suffix", "").lower() in (".xlsx", ".xlsm", ".xls", ".ods", ".csv"))
        nm_low = (d.name or "").lower()
        is_final = bool(_FINAL_NAME_RE.search(nm_low))
        is_compiled = bool(_COMPILED_NAME_RE.search(nm_low))
        is_dep_only_name = bool("dependent" in nm_low and "employee" not in nm_low)
        tier_primary = (
            2 if is_sheet and is_dep_only_name
            else (0 if is_sheet and "census" in nm_low
                  else (1 if is_sheet else (3 if "census" in nm_low else 4)))
        )
        version_rank = 0 if is_final else (1 if is_compiled else 2)
        return (tier_primary, version_rank)

    ordered_docs = sorted(census_docs, key=_census_doc_sort_key)
    final_census_emp_keys: set[tuple[str, str]] = set()
    for doc in ordered_docs:
        used_any = False
        st.current_doc_ext = (
            getattr(doc, "ext", "")
            or (getattr(doc.path, "suffix", "") if getattr(doc, "path", None) else "")
        ).lower()
        from census_config import LLM_FIRST, USE_LLM_FALLBACK
        from llm_client import set_current_tracking
        set_current_tracking(file_name=doc.name, step_name="census_rows_extraction")

        # 1. High-Fidelity Tabular Parsing (for structured Excel/CSV censuses with recognized headers)
        # Direct column alignment is used for tabular sheets to guarantee zero dropped records and zero token truncation on large enterprise rosters
        tables = _prepare_doc_tables(doc)
        _doc_is_final = bool(_FINAL_NAME_RE.search(doc.name or ""))
        _doc_is_superseded_draft = False
        if (
            not _doc_is_final
            and final_census_emp_keys
            and not _COMPILED_NAME_RE.search(doc.name or "")
            and st.current_doc_ext in (".xlsx", ".xlsm", ".xls", ".ods", ".csv")
        ):
            # Measure employee overlap against already-parsed FINAL census to detect earlier drafts
            # of the same roster (multi-entity censuses have ~0% overlap and stay untouched).
            _cand_keys: set[tuple[str, str]] = set()
            for _, _tdf in tables:
                _thdr = detect_header(_tdf)
                if not _thdr:
                    continue
                for _, _tser in body(_tdf, _thdr).iterrows():
                    _tf, _tl = _names(_Row(_thdr, _tser))
                    if _tf and _tl:
                        _cand_keys.add(name_key(_tf, _tl))
            if _cand_keys and (len(_cand_keys & final_census_emp_keys) / max(1, len(_cand_keys))) >= 0.50:
                _doc_is_superseded_draft = True
                log.info(
                    "Detected earlier draft census '%s' (%.0f%% overlap with FINAL census); blank-demographic draft-only rows will not override FINAL.",
                    doc.name, 100.0 * len(_cand_keys & final_census_emp_keys) / max(1, len(_cand_keys)),
                )
        doc_has_explicit_bp_census_sheet = bool(
            blueprint is not None
            and any(
                clean(sc.file_name).lower() == clean(doc.name).lower()
                and sc.is_census_table
                and clean(sc.sheet_name)
                for sc in (getattr(blueprint, "census_schemas", None) or [])
            )
        )
        _is_quote_options_doc = bool(re.search(
            r"(?:insurance[\s_\-]*options|quote|proposal|renewal[\s_\-]*options)",
            doc.name or "",
            re.I,
        ))
        for tname, tdf in tables:
            parsed_ok = False
            try:
                bp_sc = blueprint.census_schema_for(doc.name, tname) if blueprint is not None else None
                if bp_sc is not None and not bp_sc.is_census_table:
                    log.info("Skipping non-census sheet '%s' in %s (Blueprint is_census_table=False)", tname, doc.name)
                    continue
                if (
                    doc_has_explicit_bp_census_sheet
                    and bp_sc is None
                    and not re.search(r"\b(census|roster|emp|dep|member|enrol)", tname, re.I)
                ):
                    # Harvest any explicit 1099 / contractor / part-time annotations for already-parsed employees before skipping auxiliary tab
                    for _, aux_row in tdf.iterrows():
                        r_txt = " ".join(clean(v) for v in aux_row.tolist() if clean(v))
                        if re.search(r"\b(1099|independent\s+contractor)\b", r_txt, re.I):
                            r_low = r_txt.lower()
                            for emp_existing in st.employees:
                                full_e = f"{emp_existing.first} {emp_existing.last}".strip().lower()
                                rev_e = f"{emp_existing.last}, {emp_existing.first}".strip().lower()
                                if full_e and (full_e in r_low or rev_e in r_low):
                                    emp_existing.worker_category = "1099"
                    log.info("Skipping auxiliary non-census sheet '%s' in %s (primary census sheet already mapped by Blueprint)", tname, doc.name)
                    continue
                parsed_ok = _parse_table(
                    doc, tname, tdf, st, force_llm_remap=force_llm_remap, blueprint_schema=bp_sc,
                    superseded_draft=_doc_is_superseded_draft,
                )
                if parsed_ok:
                    used_any = True
            except Exception as exc:
                log.error("Census table %s/%s skipped: %s", doc.name, tname, exc)
                st.census.census_notes.append(f"Census table {tname} in {doc.name} failed parsing: {exc}")

            # Table-level fallback if this specific table failed but document had other tables
            if not parsed_ok and USE_LLM_FALLBACK and _is_candidate_census_table(tname, tdf):
                if _is_quote_options_doc and st.employees:
                    log.info("Skipping table-level LLM fallback on quote/options file %s/%s (employees already parsed)", doc.name, tname)
                else:
                    try:
                        from llm_client import extract_census_rows
                        csv_text = f"=== Sheet: {tname} ===\n" + tdf.to_csv(index=False)
                        t_rows = extract_census_rows(csv_text, file_name=f"{doc.name} [{tname}]", max_chunks=5)
                        if t_rows and _parse_llm_census_rows(doc, t_rows, st):
                            used_any = True
                            log.info("Table-level fallback extracted %d records from %s/%s", len(t_rows), doc.name, tname)
                    except Exception as _fb_exc:
                        log.debug("Table-level fallback skipped for %s/%s: %s", doc.name, tname, _fb_exc)
            elif not parsed_ok and not tdf.empty and not _is_candidate_census_table(tname, tdf):
                log.info("Skipping table-level LLM fallback for %s/%s (not a candidate census roster)", doc.name, tname)

        # 2. LLM-First Semantic Extraction (for unstructured documents, PDF rosters, emails, or tables without recognized headers)
        if not used_any and (LLM_FIRST or USE_LLM_FALLBACK) and not (_is_quote_options_doc and st.employees):
            try:
                log.info("Applying LLM-First semantic extraction for census: %s", doc.name)
                rows = _extract_census_rows_smart(doc)
                if rows:
                    used_any = _parse_llm_census_rows(doc, rows, st)
                    if used_any:
                        log.info("LLM-First successfully extracted %d records from %s", len(rows), doc.name)
            except Exception as exc:
                log.warning("LLM-First census extraction failed for %s: %s", doc.name, exc)

        # 3. Last fallback if still not used
        if not used_any and (doc.text or "").strip() and USE_LLM_FALLBACK and not (_is_quote_options_doc and st.employees):
            try:
                from llm_client import extract_census_rows
                rows = extract_census_rows(doc.text, file_name=doc.name, max_chunks=5)
                if rows:
                    used_any = _parse_llm_census_rows(doc, rows, st)
            except Exception as exc:
                log.warning("LLM census extraction fallback failed for %s: %s", doc.name, exc)

        if used_any:
            st.census.files_used.append(doc.name)
            if st.current_doc_ext in (".xlsx", ".xlsm", ".xls", ".ods", ".csv") and st.employees:
                st.has_spreadsheet_employees = True
                if _doc_is_final:
                    for _fe in st.employees:
                        if _fe.first and _fe.last:
                            final_census_emp_keys.add(name_key(_fe.first, _fe.last))
        else:
            log.warning("No census table recognised in %s", doc.name)

    # Dynamic table-wide LAST FIRST [MIDDLE] name-order correction:
    # If cross-file merges against explicit First Name / Last Name sheets prove a single-column
    # 'Employee Name' table is ordered 'LAST FIRST [MIDDLE]' (>=70% reversed across >=3 matches),
    # flip the remaining unmatched rows from that same table automatically.
    for _tkey, _votes in (st.table_name_order_votes or {}).items():
        _rev = _votes.get("reversed", 0)
        _tot_v = _rev + _votes.get("normal", 0)
        if _rev >= 3 and _rev / max(1, _tot_v) >= 0.70:
            _flipped = 0
            for _emp in st.employees:
                if getattr(_emp, "_from_combined_name", False) and getattr(_emp, "_source_table_key", None) == _tkey:
                    _orig = clean(getattr(_emp, "_orig_full_name", "") or "")
                    _toks = _orig.split()
                    if len(_toks) >= 2 and "," not in _orig:
                        _emp.last = _toks[0].title() if _toks[0].isupper() else _toks[0]
                        _rest = " ".join(_toks[1:])
                        _emp.first = _rest.title() if _rest.isupper() else _rest
                        _emp._from_combined_name = False
                        _nk_new = name_key(_emp.first, _emp.last)
                        if _nk_new:
                            st.by_name.setdefault(_nk_new, [])
                            if _emp not in st.by_name[_nk_new]:
                                st.by_name[_nk_new].append(_emp)
                            if _emp.dob:
                                st.by_nd[(_nk_new, _emp.dob)] = _emp
                        _flipped += 1
            if _flipped:
                log.info("Auto-corrected %d comma-less 'LAST FIRST' name(s) in %s/%s using cross-file schema consensus (%d/%d reversed)", _flipped, _tkey[0], _tkey[1], _rev, _tot_v)

    from rules.s09_s21_status_precedence import deduplicate_employees_by_name_dob
    _merged_dups = deduplicate_employees_by_name_dob(st.employees, st.census.people)
    if _merged_dups:
        log.info("Cross-file employee deduplication merged %d duplicate employee record(s)", _merged_dups)
    _link_dependents(st, effective_date=effective_date)
    _order_output(st)
    for p in st.census.people:
        setattr(p, "source_files", set(st.files_of.get(id(p), {p.source} if p.source else set())))
    setattr(st.census, "pt_defining_files", set(st.pt_defining_files))

    # Diagnostic Tracing for Stage 1, 2, 3
    if tracer:
        for p in st.census.people:
            tracer.record_source(p.record_id, p.display, p.source, "", p.row_no, p.raw_data)
            tracer.record_normalization(p.record_id, p.display, p.role, p.rel_raw, p.gender, p.dob, p.zip, p.plan, p.coverage)
            if p.role != "EE" and p.employee:
                tracer.record_linkage(p.record_id, p.display, p.role, p.subscriber_id, p.employee.display, True)
            elif p.role != "EE":
                tracer.record_linkage(p.record_id, p.display, p.role, "", "", False)

    validation_warnings = validate_census(st.census)
    if validation_warnings:
        st.census.census_notes.extend(validation_warnings)

    meta = {
        "has_coverage_column": st.has_cov_col,
        "saw_dependent_source": st.saw_dependent_source,
    }
    return st.census, meta

