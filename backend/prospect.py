"""Populate the prospect block from GHQ (primary) and RFP (supplement)."""
from __future__ import annotations

import logging
import re
from typing import Optional

import pandas as pd

from models import Prospect
from readers import RawDoc
from utils import clean, clean_company_name, norm_key, parse_date

log = logging.getLogger("census.prospect")

LABELS = {
    "effective_date": ["proposedeffectivedate", "requestedeffectivedate", "effectivedate",
                       "coverageeffectivedate", "proposedeffective", "desiredeffectivedate", "ed",
                       "healthcarrierrenewaldate", "whenwillyouneedyourcoveragetobegin"],
    "sic": ["siccode", "sicnaicscode", "sicnaics", "naicscode", "sic", "naics", "siccodenaics"],
    "company": ["companyname", "companynamedba", "companynameanddba", "companylegalname", "companylegalentityname", "legalentityname", "legalentity",
                "clientlegalname", "legalname", "prospectname", "employername", "nameofcompany", "businessname",
                "groupname", "organizationname", "legalbusinessname", "nameofemployer", "company", "employer"],
    "address": ["address", "streetaddress", "businessaddress", "mailingaddress", "addressline1", "address1",
                "physicaladdress", "hqaddress", "hqlegaladdress", "headquarteredaddress", "headquartersaddress",
                "companyheadquarters", "whatisthefulladdressofyourcompanyheadquarters",
                "locationaddress", "locationaddresses", "pleaseattachalistwithalllocationaddresses"],
    "city": ["city"],
    "state": ["state", "states", "primarystate"],
    "zip": ["zip", "zipcode", "postalcode"],
    "csz": ["citystatezip", "citystatezipcode", "citystateandzipcode", "citystateandzip", "citystzip", "hqcitystatezip", "locations"],
    "referral": ["onedigitalreferral", "onedigitalreferal", "referral", "referredby", "referralsource",
                 "brokerandcommission", "broker", "brokeragency", "prospectbroker", "prospectreferral"],
    "sales_person": ["reisalesperson", "reisalesrep", "salesperson", "salesrep", "salesrepresentative",
                     "accountexecutive", "salesexecutive", "peosalesperson"],
    "current_carrier": ["currentmedicalcarrier", "currentcarrier", "medicalcarrier", "carrier", "priorcarrier"],
    "peo": ["currentpeo", "peo", "peoname", "payrollpeo"],
    "funding": ["fundingtype", "fundingarrangement", "planfunding", "funding"],
    "dba": ["dba", "dbadba", "doingbusinessas", "dbaname", "dbafictitiousname"],
    "ein": ["ein", "eintaxid", "taxid", "fein", "federaltaxid", "employeridentificationnumber"],
    "contact_name": ["contactname", "primarycontact", "primarycontactname", "contact",
                     "clientcompanycontact", "clientcontact", "companycontact", "clientcontactname",
                     "primarycompanycontact", "hrcontact", "contactperson"],
    "contact_email": ["contactemail", "email", "emailaddress", "primarycontactemail", "clientemail"],
    "contact_phone": ["contactphone", "companyphone", "phone", "phonenumber", "primarycontactphone", "telephone"],
}


def _parse_multi_colon_line(line: str) -> dict[str, str]:
    colon_indices = [m.start() for m in re.finditer(r'(?<=[A-Za-z0-9\)])\s*:', line)]
    if not colon_indices:
        return {}
    if len(colon_indices) == 1:
        k, _, v = line.partition(":")
        return {norm_key(k): clean(v)} if 0 < len(k.strip()) <= 45 and clean(v) else {}

    pairs = {}
    segments = [line[:colon_indices[0]].strip()]
    for i in range(len(colon_indices) - 1):
        segments.append(line[colon_indices[i] + 1: colon_indices[i + 1]].strip())
    segments.append(line[colon_indices[-1] + 1:].strip())

    curr_label = segments[0]
    for i in range(1, len(segments)):
        seg = segments[i]
        if i == len(segments) - 1:
            val = seg
            if curr_label and val:
                pairs[norm_key(curr_label)] = clean(val)
        else:
            words = seg.split()
            if len(words) > 1:
                next_label = words[-1]
                val = " ".join(words[:-1])
                if len(words) >= 3 and words[-2].lower() in ("contact", "phone", "cell", "fax", "job", "work", "alt"):
                    next_label = words[-2] + " " + words[-1]
                    val = " ".join(words[:-2])
            else:
                next_label = words[0] if words else ""
                val = ""
            if curr_label and val:
                pairs[norm_key(curr_label)] = clean(val)
            curr_label = next_label
    return pairs


def _strip_pipe_val(val: str) -> str:
    """Clean spreadsheet pipe-delimited text values and reject blank-form placeholder lines (e.g. '_____')."""
    s = clean(val)
    if "|" in s:
        parts = [clean(p) for p in s.split("|") if clean(p)]
        s = parts[0] if parts else ""
    if s and re.fullmatch(r"[_\-\.\s]+", s):
        return ""
    return s


def _kv_pairs(doc: RawDoc) -> dict[str, str]:
    """label -> value from 'Label: value' text lines and from label/value table cells."""
    pairs: dict[str, str] = {}
    for line in (doc.text or "").splitlines():
        if ":" in line:
            # Skip pure stacked-header rows that end with ':' (no values on that line)
            if line.rstrip().endswith(":"):
                continue
            if line.count(":") > 1 and "|" not in line:
                m_pairs = _parse_multi_colon_line(line)
                for mk, mv in m_pairs.items():
                    pairs.setdefault(mk, mv)
                continue
            k, _, v = line.partition(":")
            cleaned_v = _strip_pipe_val(v)
            if 0 < len(k.strip()) <= 55 and cleaned_v:
                nk = norm_key(k)
                if nk in LABELS["company"]:
                    cleaned_v = clean_company_name(cleaned_v)
                pairs.setdefault(nk, cleaned_v)
    for t in doc.tables:
        grid = t.df.values.tolist()
        for r_idx, row in enumerate(grid):
            cells = [clean(c) for c in row]
            row_keys = {norm_key(c) for c in cells if c}
            if len(row_keys & {"firstname", "lastname", "dateofbirth", "dob", "membernumber", "relationship", "relationshipdesc"}) >= 2:
                continue
            # Detect stacked label-above-value rows (multiple cells ending with ':')
            colon_labels = sum(1 for c in cells if c.endswith(":"))
            if colon_labels >= 2 and r_idx + 1 < len(grid):
                next_cells = [clean(c) for c in grid[r_idx + 1]]
                for i, c in enumerate(cells):
                    if not (c and c.endswith(":") and len(c) <= 45):
                        continue
                    below = next_cells[i] if i < len(next_cells) else ""
                    if not below or below.endswith(":") or below in ("?", "N/A", "NA", "-"):
                        continue
                    k = norm_key(c.rstrip(":"))
                    if k and k not in pairs:
                        cleaned_below = clean_company_name(below) if k in LABELS["company"] else below
                        pairs[k] = cleaned_below
                continue
            for i, c in enumerate(cells[:-1]):
                if c and len(c) <= 45:
                    nxt = next((x for x in cells[i + 1:] if x), "")
                    if nxt.endswith(":") or nxt in ("?",):
                        continue
                    k = norm_key(c.rstrip(":"))
                    if nxt and k and k not in pairs:
                        cleaned_nxt = clean(nxt)
                        if k in LABELS["company"]:
                            cleaned_nxt = clean_company_name(cleaned_nxt)
                        pairs[k] = cleaned_nxt
    return pairs


def _pick(pairs: dict[str, str], field: str) -> str:
    for lab in LABELS[field]:
        if lab in pairs and pairs[lab]:
            return pairs[lab]
    return ""


def _from_doc(doc: RawDoc) -> dict:
    p = _kv_pairs(doc)
    out = {f: _pick(p, f) for f in LABELS}
    return out


def _llm_fill(doc: RawDoc, missing: list[str]) -> dict:
    from census_config import USE_LLM_FALLBACK
    if not USE_LLM_FALLBACK or not doc.text.strip():
        return {}
    try:
        from llm_client import extract_prospect_fields
        return extract_prospect_fields(doc.text, missing)
    except Exception as exc:  # pragma: no cover
        log.warning("LLM prospect fallback failed: %s", exc)
        return {}



def _is_invalid_sic(val: str) -> bool:
    if not val:
        return True
    low = val.lower()
    if any(bad in low for bad in ["#", "ft", "pt", "employee", "code:", "tax", "owner", "corp"]):
        return True
    clean_num = re.sub(r"\D", "", val)
    return len(clean_num) not in (3, 4, 5, 6)


def _is_garbage_val(val: str) -> bool:
    if not val:
        return True
    s = val.strip()
    if s in ("?", "-", "--") or ":" in s:
        return True
    low = s.lower()
    if any(k in low for k in (
        "carrier:", "phone:", "years in", "owner name", "plan:",
        "dental / vision", "dental/vision", "company website", "workers comp",
    )):
        return True
    return False


def _apply_llm_prospect(merged: dict, llm_res: dict) -> None:
    if llm_res.get("company_name") and (_is_garbage_val(merged.get("company", "")) or not merged.get("company")):
        merged["company"] = clean_company_name(llm_res["company_name"])
    if llm_res.get("proposed_effective_date") and (not merged.get("effective_date") or len(str(llm_res["proposed_effective_date"])) > 2):
        merged["effective_date"] = str(llm_res["proposed_effective_date"])
    if llm_res.get("sic_naics_code") and not _is_invalid_sic(llm_res["sic_naics_code"]):
        merged["sic"] = llm_res["sic_naics_code"]
    elif _is_invalid_sic(merged.get("sic", "")):
        merged["sic"] = ""
    if llm_res.get("address") and not merged.get("address"):
        merged["address"] = llm_res["address"]
    if llm_res.get("city_state_zip") and not merged.get("csz"):
        merged["csz"] = llm_res["city_state_zip"]
    if llm_res.get("city") and not merged.get("city"):
        merged["city"] = llm_res["city"]
    if llm_res.get("state") and not merged.get("state"):
        merged["state"] = llm_res["state"]
    if llm_res.get("zip") and not merged.get("zip"):
        merged["zip"] = str(llm_res["zip"])
    ref = llm_res.get("referral") or llm_res.get("onedigital_referral")
    if ref and (_is_garbage_val(merged.get("referral", "")) or not merged.get("referral")):
        merged["referral"] = ref
    sp = llm_res.get("sales_person") or llm_res.get("rei_sales_person")
    if sp and (_is_garbage_val(merged.get("sales_person", "")) or not merged.get("sales_person")):
        merged["sales_person"] = sp
    cc = llm_res.get("current_carrier")
    if cc and (_is_garbage_val(merged.get("current_carrier", "")) or not merged.get("current_carrier")):
        merged["current_carrier"] = cc
    peo = llm_res.get("current_peo") or llm_res.get("peo_name")
    if peo and (_is_garbage_val(merged.get("peo", "")) or not merged.get("peo")):
        merged["peo"] = peo
    sf_id = llm_res.get("salesforce_id")
    if sf_id and not merged.get("salesforce_id"):
        merged["salesforce_id"] = sf_id
    dba = llm_res.get("dba") or llm_res.get("dba_name")
    if dba and not merged.get("dba"):
        merged["dba"] = dba
    ein = llm_res.get("ein") or llm_res.get("ein_tax_id")
    if ein and not merged.get("ein"):
        merged["ein"] = ein
    cn = llm_res.get("contact_name")
    if cn and not merged.get("contact_name"):
        merged["contact_name"] = cn
    ce = llm_res.get("contact_email")
    if ce and not merged.get("contact_email"):
        merged["contact_email"] = ce
    cp = llm_res.get("contact_phone")
    if cp and not merged.get("contact_phone"):
        merged["contact_phone"] = cp


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_EIN_RE = re.compile(r"\b(\d{2}-\d{7})\b")
_FT_RE = re.compile(r"#?\s*FT\s*Employees?\s*[:\-]?\s*(\d{1,5})", re.I)
_FULLTIME_RE = re.compile(r"full[\s\-]?time\s+employees?\s*[:\-]?\s*(\d{1,5})", re.I)
_PT_RE = re.compile(r"#?\s*PT\s*Employees?\s*[:\-]?\s*(\d{1,5})", re.I)
_PARTTIME_RE = re.compile(r"part[\s\-]?time\s+employees?\s*[:\-]?\s*(\d{1,5})", re.I)
# Broker / agency / vendor domains that must never be captured as the *client's* contact email.
_AGENCY_DOMAINS = ("adp.com", "archonpeo.com", "archon", "benefitfocus", "bswift", "peo", "decisionhr", "cognethro", "onedigital")
_NON_MEDICAL_CASUALTY_DOC_RE = re.compile(
    r"\b(workers'?\s*comp(?:ensation)?\s*policy|loss\s*runs?|loss\s*affidavit|employers'?\s*liability\s*policy)\b",
    re.I,
)


def _harvest(regex: "re.Pattern[str]", docs: list[RawDoc]) -> str:
    for d in docs:
        m = regex.search(d.text or "")
        if m:
            return m.group(0).strip()
    return ""


def _contact_name_from_text(docs: list[RawDoc]) -> str:
    """Harvest a client contact person from GHQ/RFP-style text such as
    'Client Company Contact: Bonni Mauro Title: HR Manager'. Label-driven, so it generalises."""
    lab = re.compile(
        r"(?:client\s+(?:company\s+)?contact|company\s+contact|primary\s+contact|contact\s+(?:name|person))"
        r"\s*[:\-]?\s*([A-Z][A-Za-z'.\-]+(?:\s+[A-Z][A-Za-z'.\-]+){0,3})", re.I)
    for d in docs:
        for m in lab.finditer(d.text or ""):
            name = m.group(1).strip()
            name = re.split(r"\s+(?:Title|Phone|Fax|Email|E-?mail)\b", name, flags=re.I)[0].strip()
            if 1 <= len(name.split()) <= 4 and not re.search(r"\d|@", name):
                return name
    return ""


def _client_domain(company: str, docs: list[RawDoc]) -> str:
    """Best-effort client domain from the company name tokens (e.g. 'SLM Waste ...' -> 'slm')."""
    toks = [t for t in re.findall(r"[A-Za-z]{3,}", company or "") if t.lower() not in
            {"inc", "llc", "corp", "company", "services", "service", "group", "the", "and"}]
    if not toks:
        return ""
    return toks[0].lower()


def _pick_client_email(docs: list[RawDoc], company: str) -> str:
    """Return the first email whose domain plausibly belongs to the client (not a broker/agency)."""
    domain_hint = _client_domain(company, docs)
    candidates: list[str] = []
    for d in docs:
        candidates.extend(_EMAIL_RE.findall(d.text or ""))
    for em in candidates:
        low = em.lower()
        if any(a in low for a in _AGENCY_DOMAINS):
            continue
        if domain_hint and domain_hint in low:
            return em
    for em in candidates:
        low = em.lower()
        if not any(a in low for a in _AGENCY_DOMAINS):
            return em
    return ""


def _sales_person_from_text(docs: list[RawDoc]) -> str:
    for d in docs:
        text = d.text or ""
        m = re.search(r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})\s*\n\s*(?:Senior\s+)?(?:Sales\s+(?:Manager|Rep|Representative|Executive|Director)|Account\s+Executive|PEO\s+Consultant)", text)
        if m:
            return m.group(1).strip()
        m2 = re.search(r"From\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})\s*<[^>]+@(?:decisionhr|cognethro|onedigital)[^>]*>", text, re.I)
        if m2:
            return m2.group(1).strip()
    return ""


def _sic_from_text(docs: list[RawDoc]) -> str:
    for d in docs:
        for t in getattr(d, "tables", []):
            grid = t.df.values.tolist()
            for row in grid:
                for idx, cell in enumerate(row[:-1]):
                    c_clean = clean(cell)
                    if c_clean and re.search(r"\bSIC\b|\bSIC\s*CODE\b", c_clean, re.I):
                        val = clean(row[idx + 1])
                        if val and not _is_invalid_sic(val):
                            return val
        text = d.text or ""
        m = re.search(r"\bSIC(?:\s*CODE)?\s*[:\-]?\s*([0-9]{4}(?:-[0-9]{1,4})?|[0-9]{3,6})\b", text, re.I)
        if m:
            sic_cand = m.group(1).strip()
            if not _is_invalid_sic(sic_cand):
                return sic_cand
    return ""


def _text_fill(merged: dict, primary_docs: list[RawDoc], fallback_docs: list[RawDoc]) -> None:
    """Harvest contact name, email, phone, and EIN from the company-info-bearing sources.

    Prefer the authoritative GHQ/RFP documents; only fall back to other submission
    documents (invoices, census tabs) for EIN, which is a stable company identifier.
    Contact name/email/phone are never taken from invoices to avoid capturing a
    broker's or carrier rep's details on broker-handled or multi-entity submissions.
    """
    if not merged.get("contact_name"):
        nm = _contact_name_from_text(primary_docs) or _contact_name_from_text(fallback_docs)
        if nm:
            merged["contact_name"] = nm
    client_em = _pick_client_email(primary_docs, merged.get("company", ""))
    cur_em = (merged.get("contact_email") or "").lower()
    cur_is_agency = any(a in cur_em for a in _AGENCY_DOMAINS) or "adp.com" in cur_em
    if client_em and (not cur_em or cur_is_agency) and client_em.lower() != cur_em:
        merged["contact_email"] = client_em
    if merged.get("contact_phone") and len(re.sub(r"\D", "", str(merged.get("contact_phone")))) < 7:
        merged["contact_phone"] = ""
    if merged.get("current_carrier") and _is_garbage_val(str(merged.get("current_carrier"))):
        merged["current_carrier"] = ""
    if not merged.get("contact_phone"):
        merged["contact_phone"] = _harvest(_PHONE_RE, primary_docs) or _harvest(_PHONE_RE, fallback_docs)
    if not merged.get("sales_person"):
        sp = _sales_person_from_text(primary_docs) or _sales_person_from_text(fallback_docs)
        if sp:
            merged["sales_person"] = sp
    if not merged.get("ein"):
        val = _harvest(_EIN_RE, primary_docs) or _harvest(_EIN_RE, fallback_docs)
        merged["ein"] = val
    if not merged.get("ft_employees"):
        _ACRO_TOTAL_EE_RE = re.compile(
            r"(?:^|\n)\s*(?:total\s*(?:#\s*)?(?:ee|ees|employees?)|#?\s*full[\s\-]*time\s*(?:ee|ees|employees?))\s*:\s*(\d{1,5})\b",
            re.I,
        )
        for d in primary_docs:
            txt_d = d.text or ""
            m = _FT_RE.search(txt_d) or _FULLTIME_RE.search(txt_d) or _ACRO_TOTAL_EE_RE.search(txt_d)
            if m:
                merged["ft_employees"] = int(m.group(1))
                merged["ft_employees_source"] = d.name
                m_pt = _PT_RE.search(txt_d) or _PARTTIME_RE.search(txt_d)
                if m_pt:
                    merged["pt_employees"] = int(m_pt.group(1))
                break
    if not merged.get("ft_employees"):
        # Grid / spreadsheet layouts: label cell in one row, value in the same column below.
        # Exclude census/roster spreadsheets from fallback_docs so unrefreshed PivotTable / Summary
        # tabs left over from recycled PEO templates (e.g. 45 vs 4 real rows) never override headcount.
        non_census_fallback = [
            d for d in fallback_docs
            if not (
                str(getattr(d, "ext", "") or "").lower() in (".xlsx", ".xlsm", ".xls", ".ods", ".csv")
                and re.search(r"(census|roster|enroll|benefit)", getattr(d, "name", "") or "", re.I)
            )
        ]
        hit = _grid_label_value(_FT_LABEL_CELL_RE, primary_docs) or _grid_label_value(_FT_LABEL_CELL_RE, non_census_fallback)
        if hit:
            merged["ft_employees"], merged["ft_employees_source"] = hit
            pt_hit = _grid_label_value(_PT_LABEL_CELL_RE, primary_docs) or _grid_label_value(_PT_LABEL_CELL_RE, non_census_fallback)
            if pt_hit:
                merged["pt_employees"] = pt_hit[0]
    if merged.get("ft_employees") and not merged.get("ft_employees_source"):
        merged["ft_employees_source"] = ", ".join(d.name for d in primary_docs[:2])
    if not merged.get("stated_total_employees"):
        hit = _stated_total_employees(primary_docs)
        if hit:
            merged["stated_total_employees"], merged["stated_total_source"] = hit
    if not merged.get("renewal_date"):
        rd_val = _extract_renewal_date(primary_docs) or _extract_renewal_date(fallback_docs)
        if rd_val:
            merged["renewal_date"] = rd_val


_REN_DATE_RE = re.compile(
    r"(?:insurance\s+renewal\s+date|peo\s+renewal\s+date|current\s+renewal(?:\s+date)?|medical\s+renewal\s+date|renewal\s+date|\bRD)\s*[:\-|\s]+\s*"
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})",
    re.I,
)


def _extract_renewal_date(docs: list[RawDoc]):
    """Dynamically extract declared carrier renewal date (e.g. 'Insurance Renewal Date: 2027-04-01' or 'RD: 4/1/27')."""
    for d in docs or []:
        # Check key-value spreadsheet tables first (e.g. Company Info banner on census/RFP)
        for t in getattr(d, "tables", []) or []:
            df = getattr(t, "df", None)
            if df is None or df.empty:
                continue
            for r_i in range(min(25, len(df))):
                vals = [clean(v) for v in df.iloc[r_i].tolist()]
                for c_i, cell in enumerate(vals):
                    if re.search(r"^(?:insurance\s+|medical\s+|current\s+)?renewal\s+date$", cell, re.I):
                        for nxt in vals[c_i + 1: c_i + 4]:
                            dt = parse_date(nxt)
                            if dt:
                                return dt
        # Check narrative text (emails / RFPs / GHQs, including appended PDF AcroForm fields)
        m = _REN_DATE_RE.search(getattr(d, "text", "") or "")
        if m:
            dt = parse_date(m.group(1))
            if dt:
                return dt
    return None


_EMP_COUNT_HDR_RE = re.compile(r"^\s*(?:#|no\.?|number|count|total)?\s*(?:of\s+)?(?:employees?|ees?|head\s*count|lives)\s*$", re.I)
_TOTAL_ROW_RE = re.compile(r"^\s*(?:grand\s+)?totals?\b", re.I)


def _stated_total_employees(docs: list[RawDoc]) -> Optional[tuple[int, str]]:
    """Read a headcount the employer states in a table: a column headed like '# of Employees' and a
    'Total(s)' row (e.g. a state-by-state employee breakdown). Layout-driven, no fixed cell positions."""
    for d in docs:
        for t in (d.tables or []):
            df = t.df
            if df is None or df.empty:
                continue
            for hr in range(min(len(df), 40)):
                hdr = ["" if pd.isna(v) else str(v) for v in df.iloc[hr].tolist()]
                cols = [i for i, h in enumerate(hdr) if _EMP_COUNT_HDR_RE.match(h)]
                if not cols:
                    continue
                for rr in range(hr + 1, min(len(df), hr + 200)):
                    row = ["" if pd.isna(v) else str(v) for v in df.iloc[rr].tolist()]
                    if any(_TOTAL_ROW_RE.match(c) for c in row[:max(1, cols[0])]):
                        try:
                            val = int(float(row[cols[0]].replace(",", "")))
                        except (ValueError, IndexError):
                            break
                        if val > 0:
                            return val, d.name
                        break
    return None


# A cell that is (only) a full-time-employee-count label, e.g. "# of FT employees:".
_FT_LABEL_CELL_RE = re.compile(
    r"^\s*(?:#|no\.?|number|total)?\s*(?:of\s+)?(?:FT|full[\s\-]?time)\s+(?:benefit[\s\-]?eligible\s+)?"
    r"(?:employees?|ees?|staff)\s*[:\-]?\s*$", re.I)
_PT_LABEL_CELL_RE = re.compile(
    r"^\s*(?:#|no\.?|number|total)?\s*(?:of\s+)?(?:PT|part[\s\-]?time)\s+(?:benefit[\s\-]?eligible\s+)?"
    r"(?:employees?|ees?|staff)\s*[:\-]?\s*$", re.I)


def _grid_label_value(label_re: "re.Pattern[str]", docs: list[RawDoc]) -> Optional[tuple[int, str]]:
    """Resolve a numeric value (and its source document name) for a label cell in pipe-delimited grid text.

    Looks to the right of the label on the same row first, then in the same column on the
    next few non-empty rows (header row above a value row is common in RFP/GHQ workbooks).
    """
    def _num(s: str) -> Optional[int]:
        s = (s or "").strip().replace(",", "")
        if re.fullmatch(r"\d{1,6}(?:\.0+)?", s):
            v = int(float(s))
            return v if 0 < v < 1_000_000 else None
        return None

    for d in docs or []:
        lines = (d.text or "").splitlines()
        for i, line in enumerate(lines):
            if "|" not in line:
                continue
            cells = [c.strip() for c in line.split("|")]
            for j, c in enumerate(cells):
                if not label_re.match(c):
                    continue
                for k in range(j + 1, len(cells)):
                    if cells[k]:
                        v = _num(cells[k])
                        if v is not None:
                            return v, d.name
                        break
                seen = 0
                for nxt in lines[i + 1:i + 6]:
                    if "|" not in nxt:
                        continue
                    seen += 1
                    ncells = [c.strip() for c in nxt.split("|")]
                    if j < len(ncells):
                        v = _num(ncells[j])
                        if v is not None:
                            return v, d.name
                    if seen >= 2:
                        break
    return None


def build_prospect(
    ghq_docs: list[RawDoc],
    rfp_docs: list[RawDoc],
    all_docs: list[RawDoc] | None = None,
    blueprint: object | None = None,
) -> tuple[Prospect, bool, bool]:
    """Returns (prospect, any_source_found, any_field_missing) strictly following official instructions."""
    import pandas as pd
    all_docs_filtered = [
        d for d in (all_docs or [])
        if not _NON_MEDICAL_CASUALTY_DOC_RE.search(f"{getattr(d, 'name', '')} {(getattr(d, 'text', '') or '')[:1500]}")
    ]
    sources = list(ghq_docs) + list(rfp_docs)
    merged = {f: "" for f in LABELS}

    ghq_text = "\n\n".join(d.text for d in ghq_docs if d.text)
    rfp_text = "\n\n".join(d.text for d in rfp_docs if d.text)

    from census_config import LLM_FIRST, USE_LLM_FALLBACK

    # 0. Pre-seed from Whole-Submission Blueprint when already extracted by the Intake Agent
    bp_prospect = getattr(blueprint, "prospect", None) if blueprint is not None else None
    if isinstance(bp_prospect, dict) and bp_prospect:
        _apply_llm_prospect(merged, {
            "company_name": bp_prospect.get("company", ""),
            "proposed_effective_date": bp_prospect.get("effective_date", ""),
            "sic_naics_code": bp_prospect.get("sic", ""),
            "address": bp_prospect.get("address", ""),
            "city": bp_prospect.get("city", ""),
            "state": bp_prospect.get("state", ""),
            "zip": bp_prospect.get("zip", ""),
            "referral": bp_prospect.get("referral", ""),
            "sales_person": bp_prospect.get("sales_person", ""),
            "current_carrier": bp_prospect.get("current_carrier", ""),
            "current_peo": bp_prospect.get("peo_name", "") if bp_prospect.get("is_peo") else "",
            "dba": bp_prospect.get("dba", ""),
            "ein": bp_prospect.get("ein", ""),
            "contact_name": bp_prospect.get("contact_name", ""),
            "contact_email": bp_prospect.get("contact_email", ""),
            "contact_phone": bp_prospect.get("contact_phone", ""),
        })

    # 1. LLM-First semantic extraction from GHQ / RFP (skipped when Blueprint already extracted prospect metadata)
    if LLM_FIRST and USE_LLM_FALLBACK and (ghq_text.strip() or rfp_text.strip()) and not bp_prospect:
        try:
            log.info("      [PROSPECT] Calling Claude Anthropic (LLM-First) for prospect fields extraction...")
            from llm_client import extract_prospect_fields
            llm_res = extract_prospect_fields(ghq_text, rfp_text)
            if llm_res:
                _apply_llm_prospect(merged, llm_res)
        except Exception as exc:
            log.warning("LLM-First prospect extraction error on GHQ/RFP: %s", exc)

    # 2. Rule-based extraction pass for any remaining unfilled fields
    # Deterministic labelled SIC code always takes precedence over an unlabelled LLM guess (P1.8)
    det_sic = ""
    for doc in sources:
        vals = _from_doc(doc)
        if vals.get("sic") and not _is_invalid_sic(vals["sic"]) and not det_sic:
            det_sic = vals["sic"]
        for k, v in vals.items():
            if v and (not merged[k] or (k == "sic" and not _is_invalid_sic(v))):
                merged[k] = v

    if _is_invalid_sic(merged.get("sic", "")):
        merged["sic"] = ""

    # 3. Fallback LLM pass if not run earlier and fields missing
    if not LLM_FIRST and USE_LLM_FALLBACK and (ghq_text.strip() or rfp_text.strip()):
        try:
            log.info("      [PROSPECT] Calling Claude Anthropic for prospect fields extraction from GHQ/RFP...")
            from llm_client import extract_prospect_fields
            llm_res = extract_prospect_fields(ghq_text, rfp_text)
            if llm_res:
                _apply_llm_prospect(merged, llm_res)
        except Exception as exc:
            log.warning("LLM prospect extraction error on GHQ/RFP: %s", exc)


    # 3. If core prospect fields are still missing, review all uploaded documents (census notes tabs, invoices, reports)
    # as mandated by the official instructions ("Source Document Review: All files must be reviewed and combined")
    core_missing = not merged.get("company") or not merged.get("effective_date") or not merged.get("address")
    found_in_other = False
    if core_missing and all_docs_filtered:
        other_texts = []
        for d in all_docs_filtered:
            if d in sources:
                continue
            vals = _from_doc(d)
            for k, v in vals.items():
                if v and not merged.get(k):
                    merged[k] = v
                    found_in_other = True
            # Deterministic invoice/statement header address/CSZ extraction when missing from GHQ/RFP
            if d.text and (not merged.get("address") or not merged.get("csz") or not re.search(r"\b\d{5}\b", merged.get("csz", ""))):
                m_inv_addr = re.search(
                    r"Address\s+Contact\s+Information[\s\S]{0,160}?\n\s*(\d+\s+[A-Za-z0-9\s.\-]+?)(?:\s{2,}|\n)[\s\S]{0,160}?\n\s*([A-Za-z .\-]+,\s*[A-Z]{2},?\s*\d{5}(?:-\d{4})?)",
                    d.text,
                    re.I,
                )
                if m_inv_addr:
                    if not merged.get("address"):
                        merged["address"] = clean(m_inv_addr.group(1))
                    if not merged.get("csz") or not re.search(r"\b\d{5}\b", merged.get("csz", "")):
                        merged["csz"] = clean(m_inv_addr.group(2))
                    found_in_other = True
                elif not merged.get("address") or not merged.get("state"):
                    m_addr_block = re.search(
                        r"(?m)^\s*(\d+[\s\w.,#-]+(?:DR|DRIVE|ST|STREET|RD|ROAD|AVE|AVENUE|BLVD|BOULEVARD|WAY|LANE|LN|PKWY|PARKWAY|SUITE|STE|PL|CT|CIR|CIRCLE|COURT|HWY|HIGHWAY|TRAIL|TRL|TERRACE|TER)[^\n]*)\s*\n\s*([A-Za-z\s.\-]+?)[,\s]+([A-Z]{2})\s+(\d{5}(?:-\d{4})?)\b",
                        d.text[:3500],
                        re.I,
                    )
                    if m_addr_block:
                        st_code = m_addr_block.group(3).upper()
                        from router import US_STATES
                        if st_code in US_STATES:
                            if not merged.get("address"):
                                merged["address"] = clean(m_addr_block.group(1))
                            if not merged.get("city"):
                                merged["city"] = clean(m_addr_block.group(2))
                            if not merged.get("state"):
                                merged["state"] = st_code
                            if not merged.get("zip"):
                                merged["zip"] = m_addr_block.group(4)
                            if not merged.get("csz") or not re.search(r"\b\d{5}\b", merged.get("csz", "")):
                                merged["csz"] = f"{clean(m_addr_block.group(2))}, {st_code} {m_addr_block.group(4)}"
                            # Check if company name is directly preceding the address block
                            if not merged.get("company"):
                                pre_text = d.text[:m_addr_block.start()]
                                pre_lines = [l.strip() for l in pre_text.splitlines() if l.strip()]
                                for pl in reversed(pre_lines[-4:]):
                                    if any(w in pl.upper() for w in ["INC", "LLC", "CORP", "COMPANY", "GROUP", "BROKERAGE", "SERVICES", "PARTNERS", "HOLDINGS", "LTD"]):
                                        merged["company"] = clean_company_name(pl)
                                        break
                            found_in_other = True
            # Collect census notes/company tabs and headers
            for t in getattr(d, "tables", []):
                t_lower = t.name.lower()
                if any(w in t_lower for w in ["company", "note", "summary", "census", "client"]):
                    sample = "\n".join(" | ".join(str(c) for c in r if pd.notna(c)) for r in t.df.values.tolist()[:40])
                    other_texts.append(f"--- {d.name} [{t.name}] ---\n{sample}")
            # Header text (first 2500 chars of invoices / reports)
            if d.text:
                other_texts.append(f"--- {d.name} ---\n{d.text[:2500]}")

        combined_other = "\n\n".join(other_texts)
        if combined_other.strip() and USE_LLM_FALLBACK and not bp_prospect:
            try:
                log.info("      [PROSPECT] Reviewing all uploaded documents (census notes & invoices) per official instructions...")
                from llm_client import extract_prospect_fields
                llm_res = extract_prospect_fields(combined_other)
                if llm_res:
                    _apply_llm_prospect(merged, llm_res)
                    if llm_res.get("company_name") or llm_res.get("proposed_effective_date"):
                        found_in_other = True
            except Exception as exc:
                log.warning("LLM prospect extraction from other documents failed: %s", exc)

    if _is_invalid_sic(merged.get("sic", "")):
        merged["sic"] = ""

    # 3b. Harvest supported contact details (email, phone, EIN) from all current-submission documents
    _text_fill(merged, sources, all_docs_filtered)

    # P1.8: Explicit labelled SIC code in source documents beats LLM guess when GHQ/RFP SIC was blank
    # Never harvest SIC from casualty/WC policies or when Blueprint explicitly left SIC blank because GHQ stated 'Unknown'
    ghq_sic_unknown = bool(re.search(r"sic(?:\s*code)?[^\n]{0,40}\b(unknown|not\s+provided|n/?a|tbd)\b", f"{ghq_text}\n{rfp_text}", re.I))
    sic_from_text = "" if ghq_sic_unknown else _sic_from_text(sources + all_docs_filtered)
    if sic_from_text and ("-" in sic_from_text or not merged.get("sic") or not det_sic):
        merged["sic"] = sic_from_text
    elif ghq_sic_unknown:
        merged["sic"] = ""

    pr = Prospect()
    d = parse_date(merged.get("effective_date"))
    pr.effective_date = d
    pr.sic = merged.get("sic", "")
    pr.company = clean_company_name(merged.get("company", ""))
    pr.address = _strip_pipe_val(merged.get("address", ""))
    pr.city = _strip_pipe_val(merged.get("city", ""))
    pr.state = _strip_pipe_val(merged.get("state", ""))
    pr.current_carrier = _strip_pipe_val(merged.get("current_carrier", ""))
    if _is_garbage_val(pr.current_carrier):
        pr.current_carrier = ""
    if not pr.current_carrier:
        _carrier_blob = "\n".join((getattr(d, "text", "") or "")[:6000] for d in (all_docs_filtered + sources))
        for _pat, _cname in (
            (r"\bUnited\s*Healthcare\b|\bUHC\b", "UnitedHealthcare"),
            (r"\bFlorida\s+Blue\b|\bBCBSFL\b", "Florida Blue"),
            (r"\bBlue\s*Cross\s*Blue\s*Shield\b", "BlueCross BlueShield"),
            (r"\bAetna\b", "Aetna"),
            (r"\bCigna\b", "Cigna"),
            (r"\bHumana\b", "Humana"),
            (r"\bKaiser\s+Permanente\b", "Kaiser Permanente"),
        ):
            if re.search(_pat, _carrier_blob, re.I):
                pr.current_carrier = _cname
                break
    _raw_peo = _strip_pipe_val(merged.get("peo", ""))
    if _raw_peo.lower() in ("none", "n/a", "na", "no", "false", "direct", "not applicable", "0", "-"):
        pr.peo_name = ""
        pr.is_peo = False
    else:
        pr.peo_name = _raw_peo
        if _raw_peo:
            pr.is_peo = True
    pr.funding_type = merged.get("funding", "")
    pr.salesforce_id = merged.get("salesforce_id", "")
    pr.dba = merged.get("dba", "")
    pr.ein = merged.get("ein", "")
    pr.contact_name = merged.get("contact_name", "")
    pr.contact_email = merged.get("contact_email", "")
    pr.contact_phone = merged.get("contact_phone", "")
    if pr.contact_phone and len(re.sub(r"\D", "", pr.contact_phone)) < 7:
        pr.contact_phone = ""
    # Split combined single-line address ('6200 S McClintock Dr #111 Tempe, AZ 85283') when city_state_zip is blank
    if pr.address and not merged.get("csz"):
        _m_addr_csz = re.match(
            r"^(.*?)\s+([A-Z][A-Za-z.\-]+(?:\s+[A-Z][A-Za-z.\-]+){0,2},\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?)\s*$",
            pr.address.strip(),
        )
        if _m_addr_csz and _m_addr_csz.group(1).strip():
            pr.address = _m_addr_csz.group(1).strip().rstrip(",")
            merged["csz"] = _m_addr_csz.group(2).strip()
    if merged.get("ft_employees"):
        pr.ft_employees_source = str(merged.get("ft_employees_source") or "")
        try:
            pr.ft_employees = int(merged["ft_employees"])
        except (TypeError, ValueError):
            pr.ft_employees = None
    if merged.get("stated_total_employees"):
        pr.stated_total_employees = int(merged["stated_total_employees"])
        pr.stated_total_source = str(merged.get("stated_total_source") or "")
    if merged.get("renewal_date"):
        pr.renewal_date = parse_date(merged["renewal_date"])
    if merged.get("pt_employees") is not None:
        try:
            pr.pt_employees = int(merged["pt_employees"])
        except (TypeError, ValueError):
            pr.pt_employees = None

    if merged.get("csz"):
        csz_clean = _strip_pipe_val(re.sub(r"\([^)]*\)", "", merged["csz"]).strip())
        pr.city_state_zip = csz_clean
    elif merged.get("city") and merged.get("state") and merged.get("zip"):
        z = re.sub(r"\.0$", "", merged["zip"])
        pr.city_state_zip = f"{merged['city']}, {merged['state']} {z}"

    if pr.state and "," in pr.state:
        pr.state = pr.state.split(",")[0].strip()

    # Extract or normalize state if needed (Section 4 deterministic AcroForm + RFP/GHQ state fallback)
    if not pr.state and pr.city_state_zip:
        from router import normalize_state
        st = normalize_state(pr.city_state_zip)
        if st:
            pr.state = st
    if not pr.state and all_docs:
        from rules.s04_routing import extract_state_from_acroform_and_text
        _acro_st, _acro_csz = extract_state_from_acroform_and_text(all_docs)
        if _acro_st:
            pr.state = _acro_st
            if not pr.city_state_zip and _acro_csz:
                pr.city_state_zip = _acro_csz

    m_zip = re.search(r"\b(\d{5})$", pr.city_state_zip or "")
    if m_zip and all_docs:
        z5 = m_zip.group(1)
        for d in all_docs:
            m4 = re.search(rf"\b{z5}-(\d{{4}})\b", d.text or "")
            if m4:
                pr.city_state_zip = f"{pr.city_state_zip}-{m4.group(1)}"
                break
    pr.referral = merged.get("referral", "")
    pr.sales_person = merged.get("sales_person", "")
    if pr.sales_person and pr.sales_person == pr.referral:
        pr.sales_person = ""

    # Section 22 deterministic sanitization: reject toll-free carrier phones, form labels, and ZIP+4 artifacts
    from rules.s22_prospect_info import sanitize_prospect_info
    sanitize_prospect_info(pr)

    required = [pr.effective_date, pr.sic, pr.company, pr.address, pr.city_state_zip, pr.referral, pr.sales_person]
    has_source = bool(sources) or found_in_other
    return pr, has_source, any(not v for v in required)
