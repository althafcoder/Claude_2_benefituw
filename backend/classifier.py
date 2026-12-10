"""Header detection / field mapping and document-role classification."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd

from readers import RawDoc, RawTable
from utils import clean, norm_key

log = logging.getLogger("census.classifier")


# canonical field -> normalised header aliases
FIELD_ALIASES: dict[str, list[str]] = {
    "first_name": ["firstname", "first", "fname", "givenname", "employeefirstname", "eefirstname",
                   "subscriberfirstname", "memberfirstname", "firstnamemi", "legalfirstname",
                   "preferredorchosenfirst", "primaryfirstname", "eefirst", "employeefirst",
                   "payrollnamefirstname", "payrollfirstname", "employeelegalfirstname", "payrollnamefirst",
                   "employeedependentfirstname", "employeeanddependentfirstname", "eeanddepfirstname",
                   "employeelegalnamefirst", "employeeslegalnamefirst", "employeelegalnamefirstname",
                   "employeeslegalnamefirstname", "legalnamefirst", "legalnamefirstname"],
    "preferred_first": ["preferredfirstname", "preferredfirst", "preferredname", "chosenfirst",
                        "chosenfirstname", "nickname", "aliasfirstname", "preferredfname",
                        "preferredorchosenfirst", "preferredchosenfirstname", "preferredchosenfirst",
                        "preferrednamefirstname", "preferredfirstnamemi"],
    "middle_name": ["middlename", "middle", "mname", "mi", "middleinitial", "employeemiddlename"],
    "last_name": ["lastname", "last", "lname", "surname", "familyname", "employeelastname",
                  "eelastname", "subscriberlastname", "memberlastname", "legallastname",
                  "preferredorchosenlast", "primarylastname", "eelast", "employeelast",
                  "payrollnamelastname", "payrolllastname", "employeelegallastname", "payrollnamelast",
                  "employeedependentlastname", "employeeanddependentlastname", "eeanddeplastname",
                  "employeelegalnamelast", "employeeslegalnamelast", "employeelegalnamelastname",
                  "employeeslegalnamelastname", "legalnamelast", "legalnamelastname"],
    "full_name": ["name", "fullname", "employeename", "employeefullname", "membername", "subscribername", "subscriberfullname", "employee",
                  "eename", "eefullname", "empfullname", "primaryfullname", "insuredname", "member", "subscriber", "participant", "enrolleename",
                  "lastfirst", "lastnamefirstname", "namelastfirst"],
    "gender": ["gender", "sex", "mf", "gendermf", "gendercode", "genderdescription", "gendermorf",
               "genderselfid", "employeegender", "employeesex", "eegender", "eesex",
               "subscribergender", "subscribersex", "membergender", "membersex",
               "legalgender", "legalsex", "birthsex", "assignedsex", "biologicalsex"],
    "dob": ["dob", "dateofbirth", "birthdate", "birthday", "bdate", "birthdt", "memberdob", "dateofbirthmmddyyyy",
            "employeedateofbirth", "employeedob"],
    "zip": ["zip", "zipcode", "homezipcode", "postalcode", "homezip", "zip5", "residentzip",
            "residentialzipcode", "residentialzip", "reszip", "employeezipcode", "employeezip",
            "employeehomeaddresszip", "employeehomezip", "homeaddresszip",
            "primaryaddresszipcode", "primaryaddresszip", "residentzipcode", "residentpostalcode",
            "homepostalcode", "homezipcode", "residentpostal", "legalpreferredaddresszippostalcode",
            "zippostalcode", "zippostal", "legalpreferredaddresszip", "workzipcode", "workzip"],
    "relationship": ["relationship", "relationshiptoemployee", "rel", "relation", "relationshiptosubscriber",
                     "membertype", "relcode", "relationshipcode", "depcode", "relationshiptoee",
                     "dependentrelationship", "deprelationship", "reltoemployee", "relationshiptosubscriber", "deprel",
                     "dependentbeneficiaryrelationship", "dependentbeneficiaryrel", "depbeneficiaryrel",
                     "statusrelationship", "statusrelation", "typeemployeespousechild", "typeeespch",
                     "type", "eetype", "memberrole", "role", "dependenttype", "relationshiptype",
                     "typeemployeespousechildren", "relationshipemployeespouseorchild", "relationshiptoinsured",
                     "employeedependent", "employeeordependent", "employeedep", "employeeanddependent", "eeordep", "eeanddep",
                     "enrollee", "enrolleetype", "enrolleerelationship",
                     "relationshipdesc", "relationshipdescription", "dependentrelationshipdesc", "dependentrelationshipdescription"],
    "coverage": ["coverage", "coveragetier", "tier", "tiers", "coveragelevel", "enrollmenttier", "plantier",
                 "election", "coveragecode", "enrollmentlevel", "benefittier", "ratetier",
                 "householdtier", "medicaltier", "coveragestatus", "coveragelevelvalue", "coveragelevelamount",
                 "medicalcoverage", "healthcoveragelevel", "healthcoverage", "healthcoveragetier",
                 "medicalelection", "medicalelectioneees", "medicalelectioneeesec",
                 "coveragedetails", "coverageelection", "electedcoverage", "coveragedescription",
                 "tierdescription", "medicalcoveragedetails", "benefitcoverage", "benefitcoveragedescr", "benefitcoveragetier", "coveragename",
                 "medical1coveragelevel", "medicalcoveragetier", "medical1coveragetier", "medical1tier", "medical1election",
                 "medicalcoveragelevel", "currentanticipatedhealthcoveragelevel", "anticipatedhealthcoveragelevel",
                 "currenthealthcoveragelevel", "currentanticipatedcoveragelevel", "currentenrollmenttier",
                 "tierratebasis", "enrollmenttiercurrent", "medical"],
    "status": ["status", "employeestatus", "memberstatus", "billingstatus", "policystatus",
               "enrollmentstatus", "enrolled", "coveragestatus", "medicalstatus", "medicalenrollment",
               "employeesstatus", "employeesstatusftfulltimeptparttime", "employeestatusftfulltimeptparttime",
               "activeemployeedependentorcobra", "activeemployeedependentcobra", "activeorcobra", "employeestatusorcobra"],
    "cobra": ["cobra", "cobraparticipant", "cobrastatus", "cobraindicator", "cobrayn", "oncobra", "oncobra1yes0no",
              "cobraorstatecontinuation"],
    "plan": ["plan", "planname", "medicalplan", "plancode", "planelected", "medicalplanname", "product",
             "productname", "planenrolled", "currentplan", "planoption", "medicalplancode", "plandescription",
             "plandescrlong", "plandescr", "plandesc", "planlongdescr", "planlongdescription",
             "currentmedicalplan", "enrolledplan", "medicalplanoption", "healthplan", "healthcare", "healthcareplan",
             "planadminname", "adminplanname", "planadministrator", "medicalplandescription", "medicalplandesc",
             "carrierplandescription", "carrierplandesc", "carrierplanname", "carrierplan", "carrierandplan",
             "plantypedescription", "plantypedesc",
             "medicalexternalmarketingname", "medicalplanid", "electedplan",
             "planenrolledname", "enrolledplanname", "benefitplan", "planadmin", "plannameadmin",
             "medical1planname", "medical1plan", "medical1plancode",
             "medicalplanselected", "planselected", "selectedplan", "selectedmedicalplan",
             "coverageoption", "coveragegroupoption", "coveragegroup",
             "currentplanname", "aetnaplan", "cignaplan", "uhcplan", "bcbsplan", "medicalplanenrolled"],
    "plan_type": ["plantype", "benefittype", "benefit", "benefitline", "benefitcategory",
                  "lineofcoverage", "coverageline", "producttype", "productline",
                  "benefitplantype", "benefitdescription", "lob", "lineofbusiness",
                  "electedbenefit", "coveragecategory", "coveragetype"],
    "plan_category": ["plancategory", "benefitcategory", "productcategory", "benefitplancategory"],
    "carrier": ["carrier", "provider", "carriercode", "carriername", "insurancecarrier", "vendor",
                "medical1provider", "medical1carrier"],
    "ee_cost": ["employeecost", "eecost", "employeededuction", "eededuction",
                "employeecontribution", "eecontribution", "employeedeductions", "eedeductions", "eecontrib",
                "employeerate", "eerate", "employeecontributionamount",
                "medical1employeecost", "medical1eecost", "ghpeemonthlycontribution",
                "eemonthlycontribution", "employeemonthlycontribution", "monthlyemployeecontribution", "monthlyeecontribution"],
    "er_cost": ["employercost", "ercost", "employercostamount", "companycost", "employercontribution",
                "ercontribution", "companycontribution", "ercontrib", "employercontributionamount",
                "medical1employercost", "medical1ercost"],
    "premium": ["premium", "monthlypremium", "totalpremium", "amount", "charge", "billedamount", "amountbilled",
                "currentpremium", "rate", "monthlytotalpremium", "totalcharge", "billedpremium",
                "currentcharge", "totalamount", "currentamountdue", "monthlycost", "premiumamount",
                "totalrate", "monthlyrate", "totalmonthlyrate", "premiumrate", "totalpremiumrate", "fullrate",
                "ratetotal", "rateamount", "totalmonthlypremium",
                "currentrate", "billedrate", "totalbilled", "totalcost", "cost", "totalamountbilled", "billedcost",
                "planrate", "medicalrate",
                "totalmedical", "medicaltotal", "medicalpremium", "totalmedicalpremium", "employeemedical"],
    "sub_id": ["subscriberid", "memberid", "employeeid", "eeid", "empid", "id", "ssn", "ssnlast4",
               "certificate", "certno", "certificatenumber", "memberno", "membernumber", "subscriberno",
               "subscriberssn", "employeessn",
               "eessn", "subscribernumber", "employeenumber", "empno", "idnumber", "ssn4", "last4ssn",
               "householdid", "hhid", "familyid", "taxid", "employeetaxid", "positionid"],
    "hire_date": ["hiredate", "dateofhire", "doh", "startdate", "originalhiredate", "orighiredate",
                  "insperityhiredate", "clienthiredate", "companyhiredate", "employmenthiredate", "peohiredate"],
    "eligibility_class": ["benefiteligibilityclass", "eligibilityclass", "benefiteligibility",
                          "eligibilitygroup", "benefiteligroup", "medicaleligibilitygroup",
                          "medical1eligibilitygroup", "medicaleligibilityclass", "class", "benefitclass"],
    "worker_category": ["workercategory", "employeecategory", "employmentcategory", "employeetype",
                        "employmenttype", "employeetypes", "employeetypesfullorparttime", "employeetypefullorparttime",
                        "fullorparttime", "employeestatuscategory", "workerstatus", "workertype", "ftpt",
                        "fulltimeparttime", "fulltimeorparttime", "fulltimeparttimedependentorcobra",
                        "ftorpt", "ftorptstatus", "employeeclassification", "classification"],
    "position_status": ["positionstatus", "employmentstatus", "positionstate"],
    "waive_reason": ["medicalwaivereason", "waivereason", "waiverreason", "medicalwaiver",
                     "waivedreason", "enrollmentwaivereason", "waiver", "waivereasontext", "reasonforwaiving",
                     "waivedcoveragefor", "declinedreason", "declinereason", "reasonfordeclining",
                     "medicaldeclinereason", "medicaldeclinedreason"],
    "job_title": ["jobtitle", "positiontitle", "jobdescription", "positiondescription", "jobname", "title",
                  "employeesjobtitle", "employeejobtitle"],
    "salary": ["annualsalary", "salary", "annualwages", "wages", "grosssalary", "annualcomp",
               "compensation", "annualcompensation", "basepay", "baseannualsalary",
               "employeesannualpayrate", "employeeannualpayrate", "annualpayrate", "payrate", "annualrate",
               "annualpay"],
    "effective_date": ["effective_date", "effectivedate", "effdate", "enrollmenteffectivedate", "enrollmenteffdate",
                       "coverageeffectivedate", "coverageeffdate", "benefiteffectivedate", "benefiteffdate",
                       "enrollmentstartdate", "coveragestartdate", "medicalcoverageeffectivedate", "medicaleffectivedate"],
    "coverage_end_date": ["coverageterminationdate", "coverageenddate", "benefitterminationdate",
                          "benefitenddate", "enrollmentenddate", "enrollmentterminationdate",
                          "medicalterminationdate", "medicalenddate", "planterminationdate",
                          "planenddate", "covtermdate", "covenddate"],
    "txn_type": ["transactiontype", "chargetype", "adjustmenttype", "billingtype", "linetype", "activity"],
    "dep_premium": ["dependentpremium", "deppremium", "dependentspremium"],
    "dep_relationship": ["relationdescription", "dependentrelation", "dependentrelationshipdesc"],
    # explicit dependent columns (dependent listing files)
    "dep_first": ["dependentfirstname", "depfirstname", "dependentfirst", "depfirst", "dependentfname", "depfname",
                  "dependentlegalnamefirst", "dependentslegalnamefirst", "dependentlegalnamefirstname",
                  "dependentslegalnamefirstname", "dependentlegalfirstname", "dependentslegalfirstname"],
    "dep_last": ["dependentlastname", "deplastname", "dependentlast", "deplast", "dependentlname", "deplname",
                 "dependentlegalnamelast", "dependentslegalnamelast", "dependentlegalnamelastname",
                 "dependentslegalnamelastname", "dependentlegallastname", "dependentslegallastname"],
    "dep_full": ["dependentname", "depname", "dependent", "dependents", "dependentfullname", "dependentbeneficiaryname", "dependentbeneficiary", "depbeneficiaryname"],
    "dep_dob": ["dependentdob", "depdob", "dependentdateofbirth", "depdateofbirth", "dependentbirthdate", "dependentbeneficiarydateofbirth", "dependentbeneficiarydob", "depbeneficiarydob"],
    "dep_gender": ["dependentgender", "depgender", "dependentsex", "depsex", "dependentbeneficiarygender",
                   "depbeneficiarygender", "dependentbeneficiarysex", "depbeneficiarysex",
                   "dependentgenderselfid", "depgenderselfid"],
    # employee reference columns inside dependent files
    "emp_first": ["employeefirstname", "subscriberfirstname", "eefirst", "empfirstname", "primaryfirstname"],
    "emp_last": ["employeelastname", "subscriberlastname", "eelast", "emplastname", "primarylastname"],
    "emp_full": ["employeename", "employeefullname", "subscribername", "subscriberfullname", "eename", "eefullname", "empfullname", "primaryname", "primaryfullname", "policyholder", "primarymember",
                 "subscriber", "employee", "ifadependentlinkedemployeename", "linkedemployeename", "dependentsemployeename", "dependentemployeename"],
    "address": ["address", "homeaddress1", "homeaddress", "streetaddress", "address1", "street", "primaryaddressline1", "primaryaddress"],
    "city": ["city", "town", "primaryaddresscity", "residentcity"],
    "state": ["state", "st", "primaryaddressstateterritory", "primaryaddressstate", "livedinstate", "residentstate", "workstate", "workst"],
}

# Premium vs amount wording that must NOT be treated as a total premium
_RETRO_WORDS = re.compile(r"(retro|adjust|credit|refund|prior\s*period|reinstat)", re.I)

# wide-format dependents: spouse_first / child1dob / dependent1relationship ...
_WIDE_DEP = re.compile(r"^(spouse|sp|child|ch|dependent|dep)(\d*)(firstname|first|lastname|last|name|dob|"
                       r"dateofbirth|birthdate|gender|sex|relationship|rel)$")
_WIDE_DEP_REV = re.compile(r"^(firstname|first|lastname|last|name|dob|dateofbirth|birthdate|gender|sex|relationship|rel)"
                           r"(spouse|sp|child|ch|dependent|dep)(\d*)$")


@dataclass
class Header:
    row_idx: int
    columns: dict[str, int]                        # canonical field -> column index
    wide_deps: dict[tuple[str, str], dict[str, int]]   # (kind, n) -> {field: col}
    labels: list[str]
    candidate_columns: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    wide_candidate_columns: dict[tuple[str, str], dict[str, list[tuple[int, str]]]] = field(default_factory=dict)
    # canonical field -> {raw_code_lower: meaning} resolved dynamically from header legends / LLM
    value_maps: dict[str, dict[str, str]] = field(default_factory=dict)


def _header_variants(val: str) -> tuple[str, ...]:
    """Return normalized key variants for a header label, stripping parentheticals,
    possessives, and multi-line template instructions (e.g. 'Coverage *\\nEnter EE...')."""
    s = str(val or "")
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    bases = [s]
    if lines and lines[0] != s.strip():
        bases.append(lines[0])
    variants: list[str] = []
    seen: set[str] = set()
    for base in bases:
        for cand in (
            norm_key(base),
            norm_key(re.sub(r"\(.*?\)", "", base)),
            norm_key(re.sub(r"[\(\[\{].*", "", base)),
            norm_key(re.sub(r"^[\)\]\}]+", "", base)),
            norm_key(re.sub(r"['\u2019]s\b", "", base)),
            norm_key(re.sub(r"['\u2019]s\b", "", re.sub(r"\(.*?\)", "", base))),
        ):
            if cand and cand not in seen:
                seen.add(cand)
                variants.append(cand)
    return tuple(variants)


def _score_row(vals: list[str]) -> int:
    flat = {a for al in FIELD_ALIASES.values() for a in al}
    count = 0
    for v in vals:
        if any(x in flat for x in _header_variants(v)):
            count += 1
    return count


def detect_header(
    df: pd.DataFrame,
    max_scan: int = 40,
    force_llm_remap: bool = False,
    file_name: str | None = None,
    blueprint_schema: Any = None,
) -> Optional[Header]:
    # When a validated Whole-Submission LLM Blueprint supplies the exact header_row & column map
    # for this sheet, honor it directly — enabling 100% dynamic parsing of unseen column names
    # without needing FIELD_ALIASES matches.
    bp_valid = (
        blueprint_schema is not None
        and getattr(blueprint_schema, "is_census_table", False)
        and isinstance(getattr(blueprint_schema, "columns", None), dict)
        and len(blueprint_schema.columns) >= 2
        and 0 <= getattr(blueprint_schema, "header_row", -1) < len(df)
    )
    best_i, best_s = None, 0
    if bp_valid:
        best_i = int(blueprint_schema.header_row)
        best_s = len(blueprint_schema.columns)
    else:
        for i in range(min(max_scan, len(df))):
            s = _score_row(["" if pd.isna(v) else str(v) for v in df.iloc[i].tolist()])
            if s > best_s:
                best_i, best_s = i, s
        if best_i is None or best_s < 2:
            return None
    raw_labels = ["" if pd.isna(v) else str(v) for v in df.iloc[best_i].tolist()]
    labels = [clean(v) for v in df.iloc[best_i].tolist()]
    cols: dict[str, int] = {}
    wide: dict[tuple[str, str], dict[str, int]] = {}
    cand_cols: dict[str, list[tuple[int, str]]] = {}
    wide_cands: dict[tuple[str, str], dict[str, list[tuple[int, str]]]] = {}
    for idx, (lab, raw_lab) in enumerate(zip(labels, raw_labels)):
        variants = _header_variants(raw_lab or lab)
        if not variants:
            continue
        k = variants[0]
        k_no_paren = variants[1] if len(variants) > 1 else ""
        m = _WIDE_DEP.match(k) or (_WIDE_DEP.match(k_no_paren) if k_no_paren else None)
        if m and m.group(1) in {"dependent", "dep"} and not m.group(2):
            m = None                      # 'Dependent First Name' is a dependent-listing column, not wide
        r = (_WIDE_DEP_REV.match(k) or (_WIDE_DEP_REV.match(k_no_paren) if k_no_paren else None)) if not m else None
        if r and r.group(2) in {"dependent", "dep"} and not r.group(3):
            r = None
        if m or r:
            kind, n, fld = (m.group(1), m.group(2), m.group(3)) if m else (r.group(2), r.group(3), r.group(1))
            kind = "SP" if kind in {"spouse", "sp"} else "CH"
            fld = {"firstname": "first", "lastname": "last", "dateofbirth": "dob", "birthdate": "dob",
                   "sex": "gender", "relationship": "rel"}.get(fld, fld)
            slot_key = (kind, n or "1")
            slot_dict = wide.setdefault(slot_key, {})
            if fld not in slot_dict or (fld == "gender" and "(" in str(labels[slot_dict[fld]]) and "(" not in str(lab)):
                slot_dict[fld] = idx
            wide_cands.setdefault(slot_key, {}).setdefault(fld, []).append((idx, str(lab)))
            continue
        # specific (dep_/emp_) aliases win over generic ones
        for canon in ("dep_first", "dep_last", "dep_dob", "dep_gender", "dep_full", "dep_relationship", "dep_premium",
                      "first_name", "last_name", "preferred_first", "middle_name",
                      "gender", "dob", "zip", "relationship", "coverage", "status",
                      "cobra", "plan_type", "plan", "carrier", "premium", "ee_cost", "er_cost",
                      "hire_date", "effective_date", "coverage_end_date", "txn_type", "sub_id", "full_name",
                      "eligibility_class", "worker_category", "position_status",
                      "waive_reason", "job_title", "salary",
                      "emp_first", "emp_last", "emp_full", "address", "city", "state"):
            if any(x in FIELD_ALIASES[canon] for x in variants):
                if canon in ("gender", "dep_gender") and canon in cols:
                    # Dynamic structural guard: if a second 'Gender' column to the right contains non-gender
                    # values (e.g. a side-by-side lookup table or coverage legend), ignore it as a gender column.
                    from utils import is_unavailable_gender, std_gender
                    sample_col_vals = [
                        clean(df.iloc[r_i, idx])
                        for r_i in range(best_i + 1, min(len(df), best_i + 20))
                        if idx < df.shape[1] and not pd.isna(df.iloc[r_i, idx]) and clean(df.iloc[r_i, idx])
                    ]
                    non_gender_vals = [
                        v for v in sample_col_vals
                        if not std_gender(v) and not is_unavailable_gender(v)
                    ]
                    if sample_col_vals and len(non_gender_vals) >= 1:
                        break
                cand_cols.setdefault(canon, []).append((idx, str(lab)))
                if canon not in cols:
                    cols[canon] = idx
                elif canon in ("gender", "dep_gender"):
                    prev_lab = str(labels[cols[canon]])
                    if "(" in prev_lab and "(" not in str(lab):
                        cols[canon] = idx
                elif canon == "plan":
                    prev_k = norm_key(str(labels[cols["plan"]]))
                    curr_k = norm_key(str(lab))
                    if prev_k in ("medicalplanid", "plancode", "medicalplancode") and curr_k in (
                        "medicalplandesc", "medicalplandescription", "medicalplanname", "planname", "plandescription"
                    ):
                        cols["plan"] = idx
                elif canon == "premium":
                    # Section 19 deterministic guard: never map a salary/compensation column
                    # (e.g. 'Monthly Rate' beside 'Hourly Rate'/'Annual Rate') as medical premium.
                    from rules.s19_premiums import is_salary_rate_column
                    _prem_samples = [
                        df.iloc[r_i, idx]
                        for r_i in range(best_i + 1, min(len(df), best_i + 25))
                        if idx < df.shape[1] and not pd.isna(df.iloc[r_i, idx])
                    ]
                    if is_salary_rate_column(idx, labels, _prem_samples):
                        cols.setdefault("salary", idx)
                        break
                    # On multi-benefit invoices with separate Employee Medical / Total Medical / Dental / Vision / Total Premium
                    # columns, ALWAYS prefer an explicit Medical-total column over combined all-benefits Total Premium or EE-only Medical.
                    prev_k = norm_key(str(labels[cols["premium"]]))
                    curr_k = norm_key(str(lab))
                    _MED_TOTAL_KEYS = ("totalmedical", "medicaltotal", "medicalpremium", "totalmedicalpremium")
                    if curr_k in _MED_TOTAL_KEYS and prev_k not in _MED_TOTAL_KEYS:
                        cols["premium"] = idx
                break

    # Value-verified fallback for generic 'Level' column holding medical coverage tiers
    # (e.g. 'Employee Only', 'Employee + Spouse', 'Decline') without colliding with job levels.
    if "coverage" not in cols and best_i + 1 < len(df):
        from utils import std_coverage as _std_cov
        for idx, lab in enumerate(labels):
            if norm_key(lab) == "level" and idx not in cols.values():
                _lvl_vals = [
                    clean(df.iloc[r_i, idx])
                    for r_i in range(best_i + 1, min(len(df), best_i + 40))
                    if idx < df.shape[1] and not pd.isna(df.iloc[r_i, idx]) and clean(df.iloc[r_i, idx])
                ]
                _tier_hits = sum(
                    1 for v in _lvl_vals
                    if _std_cov(v) in ("EE", "ES", "EC", "FAM", "EF", "WO", "WP", "NE", "RC")
                )
                if _lvl_vals and _tier_hits >= max(2, int(len(_lvl_vals) * 0.5)):
                    cols["coverage"] = idx
                    break

    # Handle repeated unnumbered dependent column blocks (e.g., Benefits Enrollment report with 5 wide dependent slots)
    dep_anchors = [idx for idx, _ in (cand_cols.get("dep_last") or cand_cols.get("dep_first") or [])]
    if len(dep_anchors) > 1 and ("full_name" in cols or "first_name" in cols):
        dep_anchors = sorted(dep_anchors)
        for slot_i, start_col in enumerate(dep_anchors):
            end_col = dep_anchors[slot_i + 1] if slot_i + 1 < len(dep_anchors) else len(labels)
            slot_key = ("CH", str(slot_i + 1))
            slot_dict = wide.setdefault(slot_key, {})
            for canon_dep, target_fld in (
                ("dep_last", "last"), ("dep_first", "first"), ("dep_full", "name"),
                ("dep_dob", "dob"), ("dep_gender", "gender"), ("relationship", "rel"),
            ):
                for col_idx, col_lab in cand_cols.get(canon_dep, []):
                    if start_col <= col_idx < end_col:
                        slot_dict[target_fld] = col_idx
                        wide_cands.setdefault(slot_key, {}).setdefault(target_fld, []).append((col_idx, col_lab))
                        break
        for k_rm in ("dep_last", "dep_first", "dep_full", "dep_dob", "dep_gender"):
            cols.pop(k_rm, None)
        if "relationship" in cols and cols["relationship"] >= dep_anchors[0]:
            # Check if there was an earlier relationship column before dep_anchors[0]
            earlier_rel = [idx for idx, _ in cand_cols.get("relationship", []) if idx < dep_anchors[0]]
            if earlier_rel:
                cols["relationship"] = earlier_rel[0]
            else:
                cols.pop("relationship", None)

    # Handle swapped/misaligned 'Employee Name' (holding Last Name) + 'Last' (holding First Name)
    if "full_name" in cols and "last_name" in cols and "first_name" not in cols:
        c_full, c_last = cols["full_name"], cols["last_name"]
        if c_last == c_full + 1 and best_i + 1 < len(df):
            sample_rows = df.iloc[best_i + 1: min(best_i + 25, len(df))]
            v0_list = [clean(v) for v in sample_rows.iloc[:, c_full].tolist() if clean(v)]
            v1_list = [clean(v) for v in sample_rows.iloc[:, c_last].tolist() if clean(v)]
            if v0_list and v1_list and not any("," in v for v in v0_list[:10]):
                cols["last_name"] = c_full
                cols["first_name"] = c_last
                cols.pop("full_name", None)

    # Fallback: if 'Coverage Type' mapped to plan_type and 'coverage' is unmapped, check if values are tier codes
    if "coverage" not in cols and "plan_type" in cols and best_i + 1 < len(df):
        from utils import std_coverage
        c_pt = cols["plan_type"]
        sample_vals = [clean(v) for v in df.iloc[best_i + 1: min(best_i + 30, len(df)), c_pt].tolist() if clean(v)]
        tier_hits = sum(1 for v in sample_vals if std_coverage(v) in ("EE", "ES", "EC", "FAM", "WO", "WP", "NE", "RC"))
        if sample_vals and tier_hits >= max(1, len(sample_vals) // 2):
            cols["coverage"] = c_pt
            cols.pop("plan_type", None)

    # Value-verified semantic guard: if a column mapped to 'relationship' (e.g. 'Member Type')
    # actually contains FT/PT employment-category terms ('Full Time', 'Part Time', 'FT', 'PT', etc.)
    # with NO relationship terms ('Spouse', 'Child', 'Dependent', 'EE', 'SP', 'CH'), remap it to
    # 'worker_category' so FT employees are never misclassified as unassigned dependents.
    if "relationship" in cols and best_i + 1 < len(df):
        from utils import std_relationship
        c_rel = cols["relationship"]
        rel_samples = [
            clean(v)
            for v in df.iloc[best_i + 1: min(best_i + 40, len(df)), c_rel].tolist()
            if clean(v)
        ]
        _emp_cat_re = re.compile(
            r"^(?:full[\s\-]*time|part[\s\-]*time|ft|pt|hourly|salaried|salary|"
            r"seasonal|temporary|temp|contractor|1099|intern|active|terminated|inactive|"
            r"exempt|non[\s\-]*exempt|w[\-\s]*2)(?:\s*\(.*\))?$",
            re.I,
        )
        rel_hits = sum(1 for v in rel_samples if std_relationship(v) in ("EE", "SP", "CH", "DP"))
        emp_cat_hits = sum(1 for v in rel_samples if _emp_cat_re.match(v))
        if rel_samples and rel_hits == 0 and emp_cat_hits >= max(1, int(len(rel_samples) * 0.5)):
            cols.pop("relationship", None)
            if "worker_category" not in cols:
                cols["worker_category"] = c_rel
            log.info(
                "Remapped '%s' from relationship -> worker_category (values are employment categories, e.g. %s)",
                labels[c_rel], rel_samples[:3],
            )

    # Section 19 guard: also reject salary rate columns if it was the first 'premium' column mapped.
    if "premium" in cols:
        from rules.s19_premiums import is_salary_rate_column
        _pidx = cols["premium"]
        _psamples = [
            df.iloc[r_i, _pidx]
            for r_i in range(best_i + 1, min(len(df), best_i + 25))
            if _pidx < df.shape[1] and not pd.isna(df.iloc[r_i, _pidx])
        ]
        if is_salary_rate_column(_pidx, labels, _psamples):
            cols.setdefault("salary", _pidx)
            cols.pop("premium", None)

    # Section 20 guard: when both a coded plan column (e.g. 'Plan Name'='0033LC') and a descriptive
    # plan column ('Plan Descr Long'='BS-CA PPO 1000 S NTL') exist, ALWAYS prefer the descriptive column.
    if best_i + 1 < len(df):
        from rules.s20_plan_resolution import pick_descriptive_plan_column
        _sample_rows_plan = df.iloc[best_i + 1 : min(len(df), best_i + 50)].values.tolist()
        _desc_plan_idx = pick_descriptive_plan_column(labels, _sample_rows_plan)
        if _desc_plan_idx is not None:
            cols["plan"] = _desc_plan_idx

    if bp_valid:
        n_cols = df.shape[1]
        for fld, ci in blueprint_schema.columns.items():
            if 0 <= ci < n_cols:
                cols[fld] = ci
                cand_cols.setdefault(fld, []).append((ci, str(labels[ci]) if ci < len(labels) else fld))

    value_maps: dict[str, dict[str, str]] = {}
    if bp_valid and getattr(blueprint_schema, "value_maps", None):
        for fld, vm in blueprint_schema.value_maps.items():
            value_maps.setdefault(fld, {}).update(vm)
    resolved_vmaps = _resolve_value_codes(
        df, best_i, cols, raw_labels, force_llm=force_llm_remap, skip_llm=bool(bp_valid and value_maps),
    )
    for fld, vm in resolved_vmaps.items():
        for k_v, v_v in vm.items():
            value_maps.setdefault(fld, {}).setdefault(k_v, v_v)
    if force_llm_remap:
        from column_semantics import infer_table_schema
        llm_cols, llm_vmaps = infer_table_schema(
            df, best_i, raw_labels, list(FIELD_ALIASES.keys()), file_name=file_name,
        )
        if llm_cols:
            cols.update(llm_cols)
        for fld, vm in llm_vmaps.items():
            value_maps.setdefault(fld, {}).update(vm)
    return Header(best_i, cols, wide, labels, cand_cols, wide_cands, value_maps)


def _resolve_value_codes(
    df: pd.DataFrame,
    hdr_row: int,
    cols: dict[str, int],
    raw_labels: list[str],
    force_llm: bool = False,
    skip_llm: bool = False,
) -> dict[str, dict[str, str]]:
    """Dynamically translate coded column values (e.g. Employee (1) / Dependent (0)) into words
    the deterministic normalizers understand. Driven by the source header legend, with an
    LLM fallback for codes the legend does not explain. No column names or codes are hardcoded."""
    from column_semantics import build_value_map
    from utils import std_coverage, std_gender, std_relationship
    normalizers = {"relationship": std_relationship, "gender": std_gender, "coverage": std_coverage}
    maps: dict[str, dict[str, str]] = {}
    for fld, norm in normalizers.items():
        idx = cols.get(fld)
        if idx is None or idx >= df.shape[1]:
            continue
        vals = df.iloc[hdr_row + 1:, idx].tolist()
        try:
            vm = build_value_map(
                fld,
                raw_labels[idx] if idx < len(raw_labels) else "",
                vals,
                norm,
                allow_llm=(not skip_llm) and (fld == "relationship" or force_llm),
                min_unresolved_share=(0.0 if force_llm else 0.2),
            )
        except Exception as exc:
            log.warning("Value-code resolution failed for %s: %s", fld, exc)
            vm = {}
        if vm:
            maps[fld] = vm
    return maps


def body(df: pd.DataFrame, hdr: Header) -> pd.DataFrame:
    return df.iloc[hdr.row_idx + 1:].reset_index(drop=True)


# ------------------------------------------------------- document roles -----
ROLE_FILENAME = [
    ("deliverable", r"(- marsh census|- sbu census|marsh_census_|sbu_census_|rapt_census_)"),
    ("claims", r"(claims?|large[_\-\s]*claim)"),
    ("payroll", r"(payroll|wage|earnings|(?:^|[_\-\s])schedule[_\-\s]*a\b)"),
    ("invoice", r"(invoice|inv[_\-\s]|billing|bill[_\-\s]|statement|premium\s*bill|deduction[_\-\s]*register)"),
    ("renewal", r"(renewal|renew|rate\s*(sheet|pass|card)|proposal|\bmar[_\-\s]*report|medical[_\-\s]*allocation|financial[_\-\s]*stewardship|schedule[_\-\s]*b\b)"),
    ("ghq", r"(ghq|group\s*health\s*questionn?aire|questionn?aire)"),
    ("rfp", r"(rfp|request\s*for\s*proposal|mail|email|submission|inbox|application)"),
    ("census", r"(census|roster|enroll|eligib|employee|dependent|demographic)"),
    ("plan_design", r"(plan[_\-\s]*design|group[_\-\s]*identification[_\-\s]*key|summary[_\-\s]*of[_\-\s]*benefits?|sbc\b|benefit[_\-\s]*summary|\bplan\b.*(buy\s*up|base)|(buy\s*up|base)\s*plan)"),
]
ROLE_CONTENT = {
    "claims": [r"aggregate claims?", r"specific claims?", r"paid claims?", r"large claims?", r"stop loss"],
    "payroll": [r"payroll register", r"gross wages?", r"gross pay", r"service fee", r"\bfuta\b", r"\bsui\b",
                r"social security", r"medicare", r"wc code", r"workers'? comp", r"associate id", r"paid-in department",
                r"earnings", r"\bcheck ?#", r"file ?#"],
    "invoice": [r"amount due", r"billing period", r"total (premium|due)", r"statement date",
                r"medical insurance", r"premium", r"benefits?\s+billing\s+report",
                r"benefit\s+plan\s+description", r"amount\s+billed",
                r"deduction\s+register", r"monthly\s+prem\s+ee"],
    "renewal": [r"renewal", r"renewing", r"new rates?", r"rate (sheet|schedule)", r"proposed rates?",
                r"medical allocation report", r"financial stewardship report", r"new monthly.*alloc",
                r"renewal\s+at\s+a\s+glance", r"health\s+renewal", r"health\s+employee\s+roster",
                r"benefit\s+renewal", r"renewal\s+health\s+rate"],
    "ghq": [r"group health questionnaire", r"ghq", r"prior carrier", r"sic code"],
    "rfp": [r"request for proposal", r"\brfp\b", r"new submission", r"submission", r"key details", r"peo consultant"],
    "census": [r"date of birth|\bdob\b", r"gender|\bsex\b", r"relationship", r"coverage tier|\btier\b"],
    "plan_design": [r"summary of benefits", r"schedule of benefits", r"benefit summary", r"coverage period", r"deductible", r"out-of-pocket", r"coinsurance", r"copayment"],
}


# Wage / payroll content signals used to dynamically disqualify a document from benefit-invoice use.
# Only register-specific tokens are used. Generic terms like "earnings" or "social security" are
# intentionally excluded: they occur incidentally in census and enrollment files (plan names,
# deduction categories) and would cause false payroll classification.
_WAGE_CONTENT = re.compile(
    r"(gross\s*wages?|gross\s*pay|\bservice\s*fee\b|\bfuta\b|\bsui\b|"
    r"\bwc\s*code\b|workers'?\s*comp|paid-?in\s*department|"
    r"\bcheck\s*#|\bfile\s*#)", re.I)
# Genuine benefit-invoice signals: medical plan premium lines.
_BENEFIT_CONTENT = re.compile(
    r"(medical\s*insurance|total\s*premium|premium\s*amount|monthly\s*premium|"
    r"employee\s+details|provider\s+plan|coverage\s+type|plan\s+premium|"
    r"deduction\s+register\s+detail|monthly\s+prem\s+ee|prem\s+ee\s+prem\s+er)", re.I)


def is_wage_document(doc: RawDoc) -> bool:
    """True when the document is dominated by payroll-register content and carries no genuine
    medical premium detail. Purely content-driven - no file-name or hardcoded values.

    Uses both an absolute floor and a density ratio so that large census/enrollment files that
    merely mention a few wage-related words are never misclassified as payroll."""
    name_low = (getattr(doc, "name", "") or "").lower()
    text = doc.text or ""
    if not text.strip():
        return False
    # Workers' Compensation policies, Loss Runs, and Loss Affidavits are casualty insurance documents, never payroll registers
    if re.search(r"\b(workers'?\s*comp(?:ensation)?\s*policy|loss\s*runs?|loss\s*affidavit|employers'?\s*liability\s*policy)\b", f"{name_low} {text[:3000]}", re.I):
        return False
    # PEO Consolidated Benefits Billing Reports (Section 11.4): page 1 carries member-level
    # medical plan + Amount Billed detail even when payroll register pages follow.
    if re.search(r"\bbenefits?\s+billing\s+(?:report|detail|summary)\b", text[:3000], re.I):
        return False
    wage_hits = len(_WAGE_CONTENT.findall(text))
    benefit_hits = len(_BENEFIT_CONTENT.findall(text))
    words = max(len(text.split()), 1)
    wage_density = wage_hits / words * 1000.0        # hits per 1,000 words
    # A genuine payroll register repeats register-specific tokens dozens of times per page:
    # require many hits, a high density, and a clear margin over benefit-premium signals.
    return wage_hits >= 15 and wage_density >= 15.0 and wage_hits > benefit_hits * 2


def _looks_like_roster(doc: RawDoc) -> bool:
    """True when a spreadsheet table has a per-person roster header (first/full name + DOB) with
    at least one populated data row, and the document is not a payroll register or a premium bill."""
    if is_wage_document(doc) or not doc.tables:
        return False
    for t in doc.tables:
        h = detect_header(t.df)
        if not h or "dob" not in h.columns or not ({"first_name", "full_name"} & set(h.columns)):
            continue
        from rules.s19_premiums import find_contribution_deduction_columns
        if "premium" in h.columns or find_contribution_deduction_columns(h.labels):
            continue
        try:
            rows = body(t.df, h)
            name_col = h.columns.get("first_name", h.columns.get("full_name"))
            if rows.iloc[:, name_col].astype(str).str.strip().replace({"nan": "", "None": ""}).ne("").any():
                return True
        except Exception:
            return True
    return False


_COMPARISON_OUTPUT_HEADERS = {
    "comparisonresult", "invoiceemployeename", "match", "matchpct",
    "invoiceplan", "invoicetier", "invoicestatus", "invoicepremium", "renewalpremium",
}


def is_comparison_output_doc(doc: RawDoc) -> bool:
    """Dynamically detect completed census-comparison output workbooks (e.g. RAPT / Marsh PEO
    deliverables or reference outputs) so they are never ingested as raw census/invoice inputs."""
    for tbl in getattr(doc, "tables", []) or []:
        df = getattr(tbl, "df", None)
        if df is None or df.empty:
            continue
        for i in range(min(40, len(df))):
            row_keys = {
                v
                for cell in df.iloc[i].tolist()
                for v in _header_variants(clean(cell))
            }
            if len(row_keys & _COMPARISON_OUTPUT_HEADERS) >= 3 and (
                "comparisonresult" in row_keys or "invoiceemployeename" in row_keys
            ):
                return True
    text_low = (getattr(doc, "text", "") or "").lower()
    if "comparison result" in text_low and (
        "invoice employee name" in text_low or "findings summary" in text_low
    ) and ("match %" in text_low or "census vs. invoice summary" in text_low):
        return True
    return False


def is_sbc_document(doc: RawDoc) -> bool:
    """Content-driven detection of Summary of Benefits and Coverage (SBC) documents.

    Works regardless of filename (e.g. plan-ID-named files like ``P621CHC.pdf`` or ``S9N3ADT.pdf``)
    by checking for the federal CMS SBC heading / standard deductible questions in the document text.
    """
    name = getattr(doc, "name", "") or ""
    if re.search(r"(group[_\-\s]*identification[_\-\s]*key|option[_\-\s]*key|plan[_\-\s]*key|(?:^|[_\-\s\.])sbc(?:$|[_\-\s\.])|summary[_\-\s]*of[_\-\s]*benefits)", name, re.I):
        return True
    if (
        re.search(r"(?:^|[^a-z0-9])summary(?:$|[^a-z0-9])", name, re.I)
        and re.search(r"(?:^|[^a-z0-9])(platinum|gold|silver|bronze|ppo|hmo|epo|pos|hdhp|hsa|benefit|plan|medical|coverage)(?:$|[^a-z0-9])", name, re.I)
        and not re.search(r"(?:^|[^a-z0-9])(invoice|bill|billing|renewal|census|claims?|quote|proposal|ghq|rfp)(?:$|[^a-z0-9])", name, re.I)
    ):
        return True
    raw_txt = getattr(doc, "text", "") or ""
    if not raw_txt:
        return False
    from utils import normalize_reversed_text
    # Collapse excessive vertical padding before slicing so rotated/sparse PDF pages fit in the header window
    compact_head = re.sub(r"\s+", " ", raw_txt[:25000])
    head = normalize_reversed_text(compact_head)[:4000]
    if not head:
        return False
    # Require the federal CMS SBC structural heading (never trigger on an email merely mentioning "SBC")
    if re.search(r"summary\s+of\s+benefits\s+and\s+coverage\s*:", head, re.I):
        return True
    if re.search(r"what\s+this\s+plan\s+covers\s*&\s*what\s+you\s+pay", head, re.I):
        return True
    if re.search(r"what\s+is\s+the\s+overall\s+deductible\?", head, re.I) and re.search(r"why\s+this\s+matters", head, re.I):
        return True
    if re.search(r"the\s+summary\s+of\s+benefits\s+and\s+coverage\s*\(sbc\)\s+document\s+will\s+help", head, re.I):
        return True
    return False


def classify(doc: RawDoc) -> str:
    """Return one of: invoice, renewal, ghq, rfp, census, payroll, deliverable, unknown."""
    from census_config import LLM_FIRST, USE_LLM_FALLBACK

    if is_comparison_output_doc(doc):
        log.info("Document '%s' has completed comparison-output structure -> classified as deliverable (excluded from source ingestion)", doc.name)
        return "deliverable"

    # Content-driven SBC detection wins even for plan-ID-named PDFs (e.g. P621CHC.pdf, S9N3ADT.pdf)
    if is_sbc_document(doc):
        log.info("Document '%s' identified as an SBC / plan design summary -> classified as plan_design", doc.name)
        return "plan_design"

    # 1. LLM-First semantic classification (Copilot Studio approach)
    if LLM_FIRST and USE_LLM_FALLBACK and (doc.text or "").strip():
        try:
            from llm_client import classify_document
            llm_role = classify_document(doc.text, doc.name)
            if llm_role and llm_role != "unknown":
                if llm_role == "census" and re.search(r"\b(claims?|large[_\-\s]*claim)\b", doc.name, re.I):
                    log.info("LLM classified '%s' as census; overridden to claims based on claim document signature", doc.name)
                    return "claims"
                if llm_role == "census" and (
                    re.search(r"(\bmar[_\-\s]*report|medical[_\-\s]*allocation|financial[_\-\s]*stewardship|schedule[_\-\s]*b\b)", doc.name, re.I)
                    or re.search(r"(medical allocation report|financial stewardship report)", doc.text or "", re.I)
                ):
                    log.info("LLM classified '%s' as census; overridden to renewal based on MAR/Stewardship/Schedule B signature", doc.name)
                    return "renewal"
                if re.search(r"(group[_\-\s]*identification[_\-\s]*key|option[_\-\s]*key|plan[_\-\s]*key|\bsbc\b|summary[_\-\s]*of[_\-\s]*benefits)", doc.name, re.I) or re.search(r"summary\s+of\s+benefits\s+and\s+coverage\s*:", (doc.text or "")[:800], re.I):
                    log.info("Document '%s' is an SBC or option/plan legend -> overridden to plan_design", doc.name)
                    return "plan_design"
                if re.search(r"(?:^|[_\-\s])schedule[_\-\s]*a\b", doc.name, re.I):
                    log.info("Document '%s' is Schedule A fee/payroll exhibit -> overridden to payroll", doc.name)
                    return "payroll"
                # Structural guard: a tabular employee roster (names + DOB header) that is not a
                # payroll register must stay a census, even when it carries salary / WC-class /
                # payroll-name columns that can mislead semantic classification.
                if llm_role in {"payroll", "invoice", "rfp", "plan_design"} and _looks_like_roster(doc) and not re.search(r"\b(rfp|request\s*for\s*proposal|schedule[_\-\s]*a|group[_\-\s]*identification)\b", doc.name, re.I):
                    log.info("LLM-First classified '%s' as %s; overridden to census (employee roster "
                             "header detected, not a payroll register)", doc.name, llm_role)
                    return "census"
                log.info("LLM-First classified '%s' as %s", doc.name, llm_role)
                return llm_role
        except Exception as exc:
            log.warning("LLM classification failed for %s: %s (falling back to rules)", doc.name, exc)

    # 2. Rule-based / pattern fallback
    # PEO Consolidated Benefits Billing Reports (Section 11.4): page 1 carries member-level
    # medical plan + Amount Billed detail even when payroll register pages follow.
    if re.search(r"\bbenefits?\s+billing\s+(?:report|detail|summary)\b", (doc.text or "")[:3000], re.I):
        return "invoice"

    # Content-driven wage/payroll detection wins over filename: a document dominated by wage, tax,
    # service-fee, or WC lines is a payroll document and must never be treated as a benefit invoice.
    if is_wage_document(doc):
        return "payroll"

    name = doc.path.stem.lower()
    for role, pat in ROLE_FILENAME:
        if re.search(pat, name):
            # a census file named "...enrollment..." could still be an invoice - trust the filename
            return role
    text = (doc.text or "").lower()
    scores = {r: sum(1 for p in pats if re.search(p, text)) for r, pats in ROLE_CONTENT.items()}
    # header-based evidence for census
    for t in doc.tables:
        h = detect_header(t.df)
        if h and {"dob"} & set(h.columns) and ({"first_name", "full_name"} & set(h.columns)):
            scores["census"] += 3
            if "premium" in h.columns and "plan" in h.columns and re.search(r"invoice|bill", text):
                scores["invoice"] += 3
    role, sc = max(scores.items(), key=lambda kv: kv[1])
    if sc >= 2:
        return role

    from census_config import USE_LLM_FALLBACK
    if USE_LLM_FALLBACK and (doc.text or "").strip():
        try:
            from llm_client import classify_document
            llm_role = classify_document(doc.text, doc.name)
            if llm_role and llm_role != "unknown":
                if llm_role == "census" and re.search(r"\b(claims?|large[_\-\s]*claim)\b", doc.name, re.I):
                    log.info("LLM classified '%s' as census; overridden to claims based on claim document signature", doc.name)
                    return "claims"
                return llm_role
        except Exception:
            pass

    return "unknown"

