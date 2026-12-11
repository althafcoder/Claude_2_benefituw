"""Carrier and Underwriting Routing Decision Engine.

Operating strictly according to the Master Unified Medical Submission Agent Instruction:
1. Determine prospect's primary business state from company address (GHQ, RFP, census, invoice, renewal).
2. Florida (FL) -> Florida Blue:
   - Primary template: RAPT Census - Template
   - GHQ: Required
   - Additional SBU census: Not required
3. Non-Florida -> Cigna:
   - Primary template: Marsh PEO Practice - Census Template - DHR
   - SBU Census: Required after completing Marsh census
   - GHQ: Not required (do not request or report as missing)
4. State missing / conflicting:
   - Identify conflict/missing state in Missing Information Email (Submission Routing).
   - Do not assume carrier or template.
5. Renewal rule:
   - Required ONLY when prospect is with a PEO AND renewal date is within next 90 days.
6. Claims rule:
   - Required ONLY when plan is Self-Funded or Level-Funded AND enrolled employee count > 50.
7. Ready-to-send Missing Information Email generator.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
import re
from typing import Optional

import census_config as C
from models import Census, Findings, InvoiceDoc, InvoiceRecord, Person, Prospect, RowResult
from readers import RawDoc
from utils import clean, is_valid_person_name

log = logging.getLogger("census.router")

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "DC": "District of Columbia", "PR": "Puerto Rico",
}

PEO_PROVIDERS = [
    "adp", "totalsource", "trinet", "insperity", "justworks", "paychex", "oasis",
    "vensure", "bbsi", "coadvantage", "engage", "acadia", "alcott", "amplified",
    "peo", "professional employer", "co-employment"
]


@dataclass
class RoutingDecision:
    state: str = ""                         # 2-letter state code, e.g. "FL", "NY"
    state_name: str = ""                    # Full name, e.g. "Florida"
    carrier: str = ""                       # "Florida Blue" or "Cigna"
    primary_template: Path = C.RAPT_TEMPLATE_PATH
    requires_sbu: bool = False
    sbu_template: Path = C.SBU_TEMPLATE_PATH
    ghq_required: bool = False
    state_missing: bool = False
    state_conflicting: bool = False
    conflict_detail: str = ""
    is_florida: bool = False
    notes: list[str] = field(default_factory=list)


_USPS_STREET_SUFFIX_RE = re.compile(
    r"^\s*\.?\s*(?:ave(?:nue)?|st(?:reet)?|rd|road|blvd|boulevard|dr(?:ive)?|ln|lane|"
    r"way|ct|court|pl(?:ace)?|cir(?:cle)?|pkwy|parkway|hwy|highway|trl|trail|"
    r"ter(?:race)?|loop|sq(?:uare)?|expy|expressway|pike|run|pass|path|row|walk|"
    r"xing|crossing|plz|plaza|mall|aly|alley|cres(?:cent)?|pt|point|tpke|turnpike|"
    r"cswy|causeway)\b",
    re.IGNORECASE,
)

_CITY_QUALIFIER_RE = re.compile(
    r"^\s+(?:city|beach|springs|falls|park|heights|grove|mills|harbor|town|"
    r"village|island|hills|burg|port|view|ridge|lake|valley|creek|point)\b",
    re.IGNORECASE,
)

_STREET_NUM_PREFIX_RE = re.compile(
    r"(?:^|[\n;])\s*\d+[A-Za-z]?\s+(?:(?:N|S|E|W|NE|NW|SE|SW|North|South|East|West)\.?\s+)?$",
    re.IGNORECASE,
)

# 2-letter tokens that also appear as street suffixes, directionals, or business abbreviations;
# require an explicit comma or ZIP context before treating them as a US state code.
_AMBIGUOUS_TRAILING_STATE_CODES = frozenset({
    "AL", "CO", "CT", "DE", "HI", "ID", "IN", "KY", "LA", "MD", "ME", "MT", "NE", "OH", "OK", "OR", "PA",
})

_PRECEDING_STREET_SUFFIX_RE = re.compile(
    r"\b(?:ave(?:nue)?|st(?:reet)?|rd|road|blvd|boulevard|dr(?:ive)?|ln|lane|"
    r"way|ct|court|pl(?:ace)?|cir(?:cle)?|pkwy|parkway|hwy|highway|trl|trail|"
    r"ter(?:race)?|ste|suite|apt|unit|bldg|flr|floor)\.?\s*$",
    re.IGNORECASE,
)


def normalize_state(text: str, *, allow_unqualified_full_name: bool = True) -> Optional[str]:
    """Identify a 2-letter US state code from a text snippet using postal-address grammar.

    Precedence:
    1. Exact 2-letter US state code (e.g. 'FL').
    2. Explicit 'ST ZIP' postal pattern (e.g. 'Largo, FL 33770', 'ISLANDIA NY 11749-1401').
    3. Explicit comma-delimited 2-letter state code (e.g. 'Largo, FL', 'Indiana, PA').
    4. Unambiguous trailing uppercase 2-letter state code (e.g. '1111 Missouri Ave N.Largo FL').
    5. Full US state name, excluding street names (e.g. '1111 Missouri Ave N') and city names
       (e.g. 'Kansas City', 'Virginia Beach'). When allow_unqualified_full_name is False
       (street-address fields), a full state name must appear in a postal state position
       (preceded by a comma or followed by a 5-digit ZIP).
    """
    if not text:
        return None
    text_clean = text.strip()
    if not text_clean:
        return None

    # 1. Direct 2-letter match
    upper = text_clean.upper()
    if upper in US_STATES:
        return upper

    # 2. Explicit 'ST 12345' (or 'ST 12345-6789') postal pattern — highest structural confidence
    m_zip = re.search(r"\b([A-Za-z]{2})\s+\d{5}(?:-\d{4})?\b", text_clean)
    if m_zip and m_zip.group(1).upper() in US_STATES:
        return m_zip.group(1).upper()

    # 3. Standard 'City, ST' or ', ST 12345' (also tolerates 4-digit typo ZIP like 'Port Clinton, OH 4352')
    for m_comma in re.finditer(r",\s*([A-Za-z]{2})(?=\s+\d{4,5}\b|\s*$|\s*,|\s*\))", text_clean):
        cand = m_comma.group(1).upper()
        if cand in US_STATES:
            return cand

    # 4. Unambiguous trailing uppercase 2-letter state code (e.g. '1111 Missouri Ave N.Largo FL')
    m_trail = re.search(r"(?<=[\s.,])([A-Z]{2})\s*$", text_clean)
    if m_trail:
        cand = m_trail.group(1)
        prefix = text_clean[:m_trail.start()]
        if (
            cand in US_STATES
            and cand not in _AMBIGUOUS_TRAILING_STATE_CODES
            and not _PRECEDING_STREET_SUFFIX_RE.search(prefix)
        ):
            return cand

    # 5. Full state names with street-name and city-name structural guards
    for code, name in US_STATES.items():
        for m_name in re.finditer(rf"\b{re.escape(name)}\b", text_clean, re.IGNORECASE):
            before = text_clean[:m_name.start()]
            after = text_clean[m_name.end():]
            # Reject street names (e.g. 'Missouri Ave', 'Virginia St', '1111 Missouri')
            if _USPS_STREET_SUFFIX_RE.search(after):
                continue
            if _STREET_NUM_PREFIX_RE.search(before):
                continue
            # Reject city names containing a state name (e.g. 'Kansas City', 'Virginia Beach')
            if _CITY_QUALIFIER_RE.search(after):
                continue
            if not allow_unqualified_full_name:
                # In street/full-address fields, require a postal state position:
                # preceded by a comma (', Florida') or followed by a 5-digit ZIP ('Florida 33770')
                in_postal_pos = bool(
                    re.search(r",\s*$", before) or re.match(r"^\s+\d{5}(?:-\d{4})?\b", after)
                )
                if not in_postal_pos:
                    continue
            return code

    return None


def extract_prospect_state(prospect: Prospect, docs: list[RawDoc] | None = None) -> tuple[str, bool, str]:
    """Extract and validate the prospect's primary business state.
    
    Returns:
        (state_code, is_conflicting, conflict_detail)
    """
    detected_states: dict[str, list[str]] = {}

    def _record(code: str, source: str):
        if code and code in US_STATES:
            detected_states.setdefault(code, []).append(source)

    # 1. From prospect object
    if prospect.state:
        st = normalize_state(prospect.state, allow_unqualified_full_name=True)
        if st:
            _record(st, "Prospect State field")

    if prospect.city_state_zip:
        st = normalize_state(prospect.city_state_zip, allow_unqualified_full_name=True)
        if st:
            _record(st, "Prospect City/State/Zip")

    if prospect.address:
        st = normalize_state(prospect.address, allow_unqualified_full_name=False)
        if st:
            _record(st, "Prospect Address")

    # 2. Check GHQ / RFP headers for prospect company address
    if docs:
        for d in docs:
            role = getattr(d, "role", "")
            d_name = d.name.lower()
            is_prospect_doc = any(k in d_name for k in ["ghq", "rfp", "questionnaire", "company", "group", "application"])
            if is_prospect_doc or role in ("ghq", "rfp"):
                # Review first 2000 chars of text for company address
                text_sample = (d.text or "")[:2500]
                lines = text_sample.splitlines()
                for line in lines:
                    low = line.lower()
                    if any(k in low for k in [
                        "company address", "business address", "hq address", "physical address",
                        "headquarters", "location address", "locations:",
                        "city, state", "city/state", "city state",
                    ]):
                        rhs = line.split(":", 1)[-1] if ":" in line else line
                        st = normalize_state(rhs, allow_unqualified_full_name=False) or normalize_state(line, allow_unqualified_full_name=False)
                        if st:
                            _record(st, f"{d.name} company address line")
                    elif "state:" in low or "state :" in low or "st:" in low:
                        st = normalize_state(line.split(":")[-1], allow_unqualified_full_name=True)
                        if st:
                            _record(st, f"{d.name} State field")

    # 2b. Check census workbook header blocks for explicit headquarters address before falling back to carrier bills
    if not detected_states and docs:
        for d in docs:
            if getattr(d, "role", "") == "census":
                for line in (d.text or "")[:3000].splitlines():
                    if "headquarters" in line.lower() or "hq address" in line.lower():
                        st = normalize_state(line, allow_unqualified_full_name=False)
                        if st:
                            _record(st, f"{d.name} headquarters line")

    # 3. Check invoice / renewal headers for prospect company billing/business address per Section 4.1
    if not detected_states and docs:
        for d in docs:
            role = getattr(d, "role", "")
            if role in ("invoice", "renewal", "census") or not role:
                text_sample = (d.text or "")[:3500]
                m_addr = re.search(
                    r"(?m)^\s*(\d+[\s\w.,#-]+(?:DR|DRIVE|ST|STREET|RD|ROAD|AVE|AVENUE|BLVD|BOULEVARD|WAY|LANE|LN|PKWY|PARKWAY|SUITE|STE|PL|CT|CIR|CIRCLE|COURT|HWY|HIGHWAY|TRAIL|TRL|TERRACE|TER)[^\n]*)\s*\n\s*([A-Za-z\s.\-]+?)[,\s]+([A-Z]{2})\s+(\d{5}(?:-\d{4})?)\b",
                    text_sample,
                    re.I,
                )
                if m_addr:
                    st = normalize_state(m_addr.group(3))
                    if st:
                        _record(st, f"{d.name} company billing/business address")

    if not detected_states:
        return "", False, "Prospect primary business state could not be identified."

    # If multiple different states found for the prospect company
    if len(detected_states) > 1:
        sources_str = "; ".join(f"{st} found in {', '.join(srcs)}" for st, srcs in detected_states.items())
        log.warning("Conflicting prospect states found: %s", sources_str)
        return "", True, f"Conflicting prospect states identified: {sources_str}"

    primary_state = list(detected_states.keys())[0]
    return primary_state, False, ""


def determine_routing(prospect: Prospect, docs: list[RawDoc] | None = None) -> RoutingDecision:
    """Apply the Mandatory Routing Matrix from the Master Unified Medical Submission Agent Instruction."""
    state_code, is_conflicting, conflict_detail = extract_prospect_state(prospect, docs)
    r = RoutingDecision()

    if is_conflicting:
        r.state_conflicting = True
        r.conflict_detail = conflict_detail
        r.notes.append(f"Routing Warning: {conflict_detail}. Awaiting state confirmation.")
        log.warning("Submission Routing conflict: %s", conflict_detail)
        return r

    if not state_code:
        r.state_missing = True
        r.conflict_detail = "Prospect primary business state is missing from current submission."
        r.notes.append("Routing Warning: Prospect state is missing. Awaiting state confirmation.")
        log.warning("Submission Routing state missing: %s", r.conflict_detail)
        return r

    r.state = state_code
    r.state_name = US_STATES.get(state_code, state_code)
    prospect.state = state_code

    if state_code == "FL":
        # Florida Routing -> Florida Blue
        r.is_florida = True
        r.carrier = C.CARRIER_FLORIDA_BLUE
        r.primary_template = C.RAPT_TEMPLATE_PATH
        r.requires_sbu = False
        r.ghq_required = True
        r.notes.append(f"Carrier assigned to Florida Blue based on Florida business address ({state_code}).")
        r.notes.append("Census template: RAPT Census - Template.")
        r.notes.append("GHQ is required for Florida Blue submission.")
    else:
        # Non-Florida Routing -> Cigna
        r.is_florida = False
        r.carrier = C.CARRIER_CIGNA
        r.primary_template = C.MARSH_TEMPLATE_PATH
        r.requires_sbu = True
        r.sbu_template = C.SBU_TEMPLATE_PATH
        r.ghq_required = False
        r.notes.append(f"Carrier assigned to Cigna based on non-Florida business address ({state_code}).")
        r.notes.append("Primary comparison template: Marsh PEO Practice - Census Template - DHR.")
        r.notes.append("Additional deliverable: SBU Census Template (populated from finalized Marsh census).")
        r.notes.append("GHQ is not required for Cigna submission.")

    return r


def check_peo_status(prospect: Prospect, docs: list[RawDoc] | None = None) -> tuple[bool, str]:
    """Determine if the prospect is currently with a PEO."""
    # Check explicit fields
    if prospect.is_peo:
        return True, prospect.peo_name or "PEO"

    if prospect.peo_name:
        low = prospect.peo_name.lower().strip()
        if low and low not in ("none", "n/a", "na", "no", "false", "0", "direct", "not applicable"):
            return True, prospect.peo_name

    # Check prospect carrier or notes
    combined = f"{prospect.company} {prospect.current_carrier} {prospect.referral}".lower()
    for p in PEO_PROVIDERS:
        if p in combined:
            return True, p.title()

    # Check doc texts for PEO declaration (scan full text so appended PDF AcroForm fields are included)
    if docs:
        from utils import clean as _clean_txt
        _NON_PEO_VALS = ("none", "n/a", "na", "no", "false", "direct", "not applicable", "")
        _FORM_PROMPT_RE = re.compile(
            r"(?:if\s+yes|\bwhich\b|\bplease\b|\bspecify\b|\bselect\b|\benter\b|\bcheck\b|\?|___|class\s*:)",
            re.I,
        )
        _explicit_no_peo = False
        for d in docs:
            full_txt = d.text or ""
            t = full_txt.lower()
            if re.search(r"are\s+you\s+currently\s+utilizing\s+a\s+peo\?\s*(?:no\b|off|unchecked)", t) or re.search(
                r"\bwith\s+peo\s*:\s*checked\s*\(/no", t
            ):
                _explicit_no_peo = True
            # Fillable RFP AcroForm fields (e.g. "With PEO: Checked (/Yes_2)" + "If yes which PEO...: Insperity 15+ years")
            m_which = re.search(r"(?:^|\n)\s*if\s+yes[^\n:]{0,40}which\s+peo[^\n:]{0,40}:\s*([^\n]+)", full_txt, re.I)
            if m_which:
                raw_peo_val = _clean_txt(m_which.group(1))
                if raw_peo_val and raw_peo_val.lower() not in _NON_PEO_VALS and not _FORM_PROMPT_RE.search(raw_peo_val):
                    for p in PEO_PROVIDERS:
                        if p in raw_peo_val.lower():
                            return True, p.title()
                    return True, raw_peo_val
            if "current peo:" in t or "peo:" in t:
                for line in full_txt.splitlines():
                    ll = line.lower()
                    if "current peo:" in ll or re.search(r"(?:^|\s)peo:\s*", ll):
                        val = line.split(":", 1)[-1].strip()
                        if val and val.lower() not in _NON_PEO_VALS and not _FORM_PROMPT_RE.search(val) and ":" not in val:
                            if re.match(r"^checked\s*\(/no", val, re.I):
                                continue
                            if re.match(r"^checked\s*\(/yes", val, re.I):
                                # Checked Yes on "With PEO:" -> look up provider across docs below
                                for _d2 in docs:
                                    _t2 = (_d2.text or "").lower()
                                    for p in PEO_PROVIDERS:
                                        if p in _t2:
                                            return True, p.title()
                                return True, "PEO"
                            return True, val
            for p in PEO_PROVIDERS:
                if f"peo: {p}" in t or f"peo - {p}" in t or f"payroll: {p}" in t:
                    return True, p.title()
        # Secondary check: explicit PEO report stamp or "were you recently in a PEO relationship: Checked (/Yes)"
        # unless the GHQ/RFP explicitly declared No current PEO.
        if not _explicit_no_peo:
            _has_peo_yes_chk = any(
                re.search(r"\bwith\s+peo\s*:\s*checked\s*\(/yes", (d.text or ""), re.I)
                or re.search(r"were\s+you\s+recently\s+in\s+a\s+peo\s+relationship\s*:\s*checked\s*\(/yes", (d.text or ""), re.I)
                for d in docs
            )
            for d in docs:
                t = (d.text or "").lower()
                for p in PEO_PROVIDERS:
                    if re.search(rf"\breported\s+by\s+{re.escape(p)}\b", t) or (_has_peo_yes_chk and re.search(rf"\b{re.escape(p)}\b", t)):
                        return True, p.title()
            if _has_peo_yes_chk:
                return True, "PEO"

    return False, ""


def check_renewal_required(
    prospect: Prospect,
    renewal_doc=None,
    docs: list[RawDoc] | None = None,
    proposed_effective: date | None = None,
    known_renewal_date: date | None = None,
) -> tuple[bool, str]:
    """Renewal is required ONLY when prospect is currently with a PEO AND renewal date is within 90 days."""
    is_peo, peo_name = check_peo_status(prospect, docs)
    if not is_peo:
        return False, "Prospect is not currently with a PEO; renewal documentation is not required."

    ref_date = proposed_effective or prospect.effective_date or date.today()
    ren_date = None
    if renewal_doc and getattr(renewal_doc, "effective", None):
        ren_date = renewal_doc.effective
    elif known_renewal_date:
        ren_date = known_renewal_date          # current PEO plan-year renewal stated in the uploaded documents
    elif docs:
        from datetime import timedelta
        from utils import parse_date
        for d in docs:
            txt = d.text or ""
            # 1) Explicit "4/1 renewal" or "renewal date: MM/DD/YYYY" in submission/email/GHQ text
            m_ren = (re.search(r"\b(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s*renewal\b", txt, re.I)
                     or re.search(r"\brenewal\s*(?:date)?\s*[:\-]?\s*(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\b", txt, re.I))
            if m_ren:
                raw_d = m_ren.group(1)
                if raw_d.count("/") == 1:
                    yr = ref_date.year
                    cand = parse_date(f"{raw_d}/{yr}")
                    if cand and cand < date.today():
                        cand = parse_date(f"{raw_d}/{yr + 1}")
                    ren_date = cand
                else:
                    ren_date = parse_date(raw_d)
                if ren_date:
                    break
            # 2) Medical Plan Period range in Benefits Enrollment Report (e.g. "Apr 01, 2026 - Mar 31, 2027")
            m_per = re.search(r"\b([A-Za-z]{3,9}\s+\d{1,2},\s+20\d{2})\s*[-–]\s*([A-Za-z]{3,9}\s+\d{1,2},\s+20\d{2})\b", txt)
            if m_per:
                end_dt = parse_date(m_per.group(2))
                if end_dt:
                    ren_date = end_dt + timedelta(days=1)
                    break
    if not ren_date and prospect.effective_date:
        ren_date = prospect.effective_date

    if ren_date:
        diff_today = (ren_date - date.today()).days
        # Satisfied when renewal falls within the next 90 days from today/review date,
        # or when a valid future renewal document with rates is provided in the submission.
        if (0 <= diff_today <= 90) or (renewal_doc and getattr(renewal_doc, "rates", None)):
            return True, f"Prospect is with PEO ({peo_name}) and renewal ({ren_date:%m/%d/%Y}) is applicable."
        elif diff_today > 90:
            return False, f"Prospect is with PEO ({peo_name}) but renewal date ({ren_date:%m/%d/%Y}) is more than 90 days away ({diff_today} days)."

    return False, "Renewal date or PEO status does not satisfy the 90-day PEO requirement."


def check_claims_required(prospect: Prospect, enrolled_medical_count: int, docs: list[RawDoc] | None = None) -> tuple[bool, str]:
    """Claims documents are required ONLY when funding is Self-Funded or Level-Funded AND enrolled EEs > 50."""
    funding = (prospect.funding_type or "").strip().lower()
    if funding in ("unknown", "not specified", "n/a", "na", "none"):
        funding = ""
    if not funding and docs:
        for d in docs:
            t = (d.text or "").lower()
            if not t:
                continue
            if re.search(r"\blevel[\-\s]+funded\b", t):
                funding = "level-funded"
                break
            if re.search(r"\bself[\-\s]+funded\b|\baso\b", t):
                funding = "self-funded"
                break
            if "stop loss" in t and ("claims funding" in t or "claim funding" in t or "administrative services agreement" in t):
                funding = "level-funded"
                break

    is_self_or_level = any(f in funding for f in ["self", "level", "aso"])
    if not is_self_or_level:
        return False, "Fully insured group; claims documents are not required."

    if enrolled_medical_count > 50:
        return True, f"Funding is {funding.title()} and enrolled employees ({enrolled_medical_count}) exceed 50."

    return False, f"Enrolled medical count ({enrolled_medical_count}) does not exceed 50."


_MONTH_NAME_TO_NUM = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_NUM_TO_MONTH_NAME = {
    1: "January", 2: "February", 3: "March", 4: "April", 5: "May", 6: "June",
    7: "July", 8: "August", 9: "September", 10: "October", 11: "November", 12: "December",
}


def _summarize_submitted_claims(docs: list[RawDoc] | None, roles: dict | None = None) -> tuple[int, str, str, bool]:
    """Count distinct monthly claims periods and detect large-claimant reports across submitted claims files.

    Returns ``(distinct_month_count, earliest_label, latest_label, has_large_claimant_report)``.
    """
    cand_docs: list[RawDoc] = []
    seen_ids: set[int] = set()
    for d in list((roles or {}).get("claims") or []) + list(docs or []):
        if id(d) in seen_ids:
            continue
        name_low = (getattr(d, "name", "") or "").lower()
        is_claims_role = bool(roles and d in (roles.get("claims") or []))
        if is_claims_role or re.search(r"(?:claim|large[_\-\s]*claim|stop[_\-\s]*loss)", name_low):
            seen_ids.add(id(d))
            cand_docs.append(d)

    months: set[tuple[int, int]] = set()
    has_large = False
    for d in cand_docs:
        name_low = (getattr(d, "name", "") or "").lower()
        txt = getattr(d, "text", "") or ""
        if re.search(r"large[_\-\s]*claim|high[_\-\s]*claim|shock[_\-\s]*claim", name_low) or re.search(
            r"\b(?:large|high)\s+claimants?\b", txt[:3000], re.I
        ):
            has_large = True
        for t in (getattr(d, "tables", None) or []):
            df = getattr(t, "df", None)
            if df is None or df.empty:
                continue
            hdr = [clean(v).lower() for v in df.iloc[0].tolist()]
            yr_col = next((i for i, h in enumerate(hdr) if h in ("year", "claim year", "plan year", "calendar year")), None)
            mo_col = next((i for i, h in enumerate(hdr) if h in ("month", "claim month", "service month", "paid month", "incurred month")), None)
            if yr_col is not None and mo_col is not None:
                for _, row in df.iloc[1:].iterrows():
                    ys = clean(row.iloc[yr_col])
                    ms = clean(row.iloc[mo_col]).lower().rstrip(".")
                    if re.fullmatch(r"20\d{2}", ys):
                        m_num = _MONTH_NAME_TO_NUM.get(ms) or (int(ms) if re.fullmatch(r"\d{1,2}", ms) and 1 <= int(ms) <= 12 else None)
                        if m_num:
                            months.add((int(ys), m_num))
            else:
                for _, row in df.iterrows():
                    for cell in row.tolist():
                        cs = clean(cell)
                        m_ym = re.fullmatch(r"(20\d{2})[-/](0?[1-9]|1[0-2])", cs)
                        if m_ym:
                            months.add((int(m_ym.group(1)), int(m_ym.group(2))))
                        else:
                            m_my = re.fullmatch(r"(0?[1-9]|1[0-2])/(20\d{2})", cs)
                            if m_my:
                                months.add((int(m_my.group(2)), int(m_my.group(1))))
        # Text fallback for PDF monthly claims tables (e.g. 'December 2025' or '2025 December')
        if not months and re.search(r"claims?.*by.*month|monthly\s+claims?|incurred\s+claims?|paid\s+claims?", f"{name_low} {txt[:2000]}", re.I):
            for m1, y1 in re.findall(r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(20\d{2})\b", txt, re.I):
                mn = _MONTH_NAME_TO_NUM.get(m1.lower())
                if mn:
                    months.add((int(y1), mn))
            for y2, m2 in re.findall(r"\b(20\d{2})\s+(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b", txt, re.I):
                mn = _MONTH_NAME_TO_NUM.get(m2.lower())
                if mn:
                    months.add((int(y2), mn))

    if not months:
        return 0, "", "", has_large
    ordered = sorted(months)
    e_y, e_m = ordered[0]
    l_y, l_m = ordered[-1]
    return len(ordered), f"{_NUM_TO_MONTH_NAME[e_m]} {e_y}", f"{_NUM_TO_MONTH_NAME[l_m]} {l_y}", has_large


def _extract_payroll_info(roles: dict | None, docs: list[RawDoc] | None) -> tuple[str, dict[tuple[str, str], float], str, set[tuple[str, str]]]:
    """Extract pay date, per-employee medical deduction amounts, payroll doc description, and set of payroll employee names."""
    pay_date = ""
    med_deductions: dict[tuple[str, str], float] = {}
    payroll_names: set[tuple[str, str]] = set()

    payroll_list = roles.get("payroll", []) if roles else []
    inv_list = roles.get("invoice", []) if roles else []
    all_docs = (docs or []) + payroll_list + inv_list

    has_register = False
    has_payroll_invoice = False

    for d in all_docs:
        low = d.name.lower()
        if "payroll register" in low or "payroll_register" in low:
            has_register = True
        if "payroll invoice" in low or "payroll_invoice" in low:
            has_payroll_invoice = True
        if not pay_date:
            m_dt = re.search(r"Pay\s*Date\s*[:|]?\s*(\d{1,2}/\d{1,2}/\d{2,4})", d.text or "", re.I)
            if m_dt:
                pay_date = m_dt.group(1)
            else:
                m_fn = re.search(r"(?:oct|nov|dec|jan|feb|mar|apr|may|jun|jul|aug|sep)[a-z]*[\s_-]*(\d{1,2})", d.path.stem, re.I)
                if m_fn and "payroll" in low:
                    mon_map = {"jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
                               "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12"}
                    mon_str = d.path.stem[:3].lower()
                    if mon_str in mon_map:
                        pay_date = f"{mon_map[mon_str]}/{int(m_fn.group(1)):02d}/2026"

    # Match medical deduction pattern (avoid Medicare statutory tax 'Med')
    pat_med = re.compile(r"\b(?:32\s+)?MEDICAL\s+([0-9]+\.[0-9]{2})\b", re.I)
    _CASUALTY_DOC_RE = re.compile(
        r"\b(workers'?\s*comp(?:ensation)?|loss\s*runs?|loss\s*affidavit|employers'?\s*liability|ncci)\b",
        re.I,
    )
    _PAYROLL_TABLE_HDR_RE = re.compile(
        r"\b(hours|gross|wages?|regular|overtime|net\s*pay|withholding|deductions?|payroll\s*name|earnings|salary)\b",
        re.I,
    )
    _NON_NAME_WORDS = {
        "department", "company", "total", "payroll", "earnings", "deductible", "policy",
        "coverage", "liability", "insurance", "workers", "compensation", "disease",
        "occupational", "bureau", "rate", "state", "texas", "florida", "circle", "street",
        "avenue", "boulevard", "annual", "wages", "headcount", "description", "code",
        "the", "and", "or", "but", "we", "have", "right", "not", "on", "client", "census",
    }

    for d in payroll_list:
        if _CASUALTY_DOC_RE.search(f"{d.name} {(d.text or '')[:1500]}"):
            continue
        for t in d.tables:
            df = t.df
            if df is None or df.empty:
                continue
            head_sample = " ".join(str(v) for v in df.iloc[:min(8, len(df))].values.flatten() if v is not None)
            if not _PAYROLL_TABLE_HDR_RE.search(head_sample):
                continue
            for r_idx, row in df.iterrows():
                row_str = " ".join(str(v) for v in row.values)
                # Check for medical deduction
                m_med = pat_med.search(row_str)
                amt = float(m_med.group(1)) if m_med else None

                # Check for employee name
                for val in row.values:
                    s = str(val).strip()
                    if "," in s and len(s) <= 45:
                        for line in s.split("\n"):
                            line = line.strip()
                            if len(line) > 40:
                                continue
                            m_name = re.match(r"^([A-Za-z\'\-]+(?:\s+[A-Za-z\'\-]+){0,2}),\s+([A-Za-z\'\-]+(?:\s+[A-Za-z\.\'\-]+){0,2})$", line)
                            if m_name:
                                last = m_name.group(1).strip().lower()
                                first_parts = m_name.group(2).strip().lower().split()
                                first = first_parts[0] if first_parts else ""
                                all_toks = set(last.split()) | set(first_parts)
                                if first and last and len(first) >= 2 and len(last) >= 2 and not (all_toks & _NON_NAME_WORDS):
                                    last = " ".join(last.split())
                                    payroll_names.add((first, last))
                                    if amt is not None:
                                        med_deductions[(first, last)] = amt
                                    break

    doc_desc_parts = []
    if has_register:
        doc_desc_parts.append("Payroll Register")
    if has_payroll_invoice:
        doc_desc_parts.append("Payroll Invoice")

    payroll_docs_desc = " or ".join(doc_desc_parts) if doc_desc_parts else "Payroll Register"
    if pay_date:
        payroll_docs_desc = f"{pay_date} {payroll_docs_desc}"

    return pay_date, med_deductions, payroll_docs_desc, payroll_names


def build_missing_information_email_parts(
    prospect: Prospect,
    routing: RoutingDecision,
    findings: Findings,
    census: Census | None,
    have_census: bool,
    have_invoice: bool,
    have_renewal: bool,
    renewal_required: bool,
    claims_required: bool,
    sbc_missing: list[str] | None = None,
    ghq_present: bool = True,
    ghq_partial: bool = False,
    ghq_details: list[str] | None = None,
    roles: dict | None = None,
    selected_invoices: list[InvoiceDoc] | None = None,
    invoice_records: list[InvoiceRecord] | None = None,
    results: dict | None = None,
    docs: list[RawDoc] | None = None,
) -> tuple[str, list[tuple[str, list[str]]]]:
    """Build structured (subject, sections) for the Missing Information Email."""
    prospect_name = prospect.company.strip() if prospect.company else "Prospect Name Required"
    subject = f"Medical Submission Missing Information - {prospect_name}"

    sections: list[tuple[str, list[str]]] = []

    # 0. Document Access Section (Section 6.1 F)
    access_records = getattr(findings, "access_records", {}) or {}
    access_items = []
    for fn, rec in access_records.items():
        st = getattr(rec, "status", None)
        st_val = getattr(st, "value", str(st))
        if st_val in ("PASSWORD_REJECTED", "PASSWORD_NOT_FOUND", "PRESENT_LOCKED", "DECRYPTION_TOOL_UNAVAILABLE", "UNSUPPORTED_PROTECTION"):
            if getattr(rec, "remedy_message", ""):
                access_items.append(rec.remedy_message)
            elif st_val == "PASSWORD_REJECTED":
                access_items.append(f"Please confirm the password for {fn} or provide an unlocked copy; the password supplied in the submission email did not open the file.")
            elif st_val == "PASSWORD_NOT_FOUND":
                access_items.append(f"Please confirm the password for {fn} or provide an unlocked copy.")
            else:
                access_items.append(f"Please provide an unlocked copy of {fn}.")
    if access_items:
        sections.append(("Document Access", access_items))

    # 1. GHQ Section (Florida Blue only)
    if routing.is_florida:
        ghq_items = []
        if not ghq_present:
            ghq_items.append("Complete and signed Group Health Questionnaire (GHQ) is required for Florida Blue submission.")
        elif ghq_partial:
            if ghq_details:
                ghq_items.extend(ghq_details)
            else:
                ghq_items.append("Group Health Questionnaire (GHQ) is incomplete; please provide complete underwriting questions and medical disclosures.")
        if ghq_items:
            sections.append(("GHQ", ghq_items))

    # 2. Submission Routing Section (if missing or conflicting)
    if routing.state_conflicting or routing.state_missing:
        routing_items = []
        if routing.state_conflicting:
            routing_items.append(f"Conflicting primary business addresses identified: {routing.conflict_detail}. Please confirm the prospect's primary business state.")
        elif routing.state_missing:
            routing_items.append("Prospect primary business address / state was not provided. Please confirm the primary business state to complete carrier assignment.")
        if routing_items:
            sections.append(("Submission Routing", routing_items))

    # 3. SBC Section
    sbc_items = []
    raw_all_docs = (
        list(docs or [])
        + (list(roles.get("sbc", [])) if roles else [])
        + (list(roles.get("plan_design", [])) if roles else [])
    )
    seen_doc_ids: set[int] = set()
    all_docs = []
    for d in raw_all_docs:
        if id(d) not in seen_doc_ids:
            seen_doc_ids.add(id(d))
            all_docs.append(d)
    from classifier import is_sbc_document
    from census_builder import _is_non_medical

    def _is_medical_benefit_summary(d) -> bool:
        if _is_non_medical(d.name, "") or re.search(r"(?:^|[^a-z0-9])(dental|vision|vsp|life|std|ltd)(?:$|[^a-z0-9])", d.name, re.I):
            return False
        head = (d.text or "")[:4000]
        # Employee benefits booklets / guides are NOT official carrier SBCs (Section 14)
        if re.search(r"\b(benefits?\s+booklet|benefits?\s+guide|enrollment\s+guide|employee\s+guide)\b", f"{d.name} {head[:1200]}", re.I):
            return False
        return bool(
            re.search(r"benefit\s+(?:highlights|overview|summary)", head, re.I)
            and re.search(r"deductible", head, re.I)
            and re.search(r"out[\-\s]of[\-\s]pocket", head, re.I)
        )

    sbc_docs = [
        d for d in all_docs
        if "sbc" in d.name.lower()
        or "summary of benefits" in d.name.lower()
        or is_sbc_document(d)
        or _is_medical_benefit_summary(d)
        or (roles and d in (roles.get("sbc", []) or []))
        or re.search(r"summary of benefits and coverage|\bcoverage period\b", (d.text or "")[:4000], re.I)
    ]
    has_sbc_doc = bool(sbc_docs)

    from census_builder import _is_non_medical
    from utils import _extract_plan_codes

    plan_candidates: set[str] = set()
    if census:
        for emp in census.active_medical_employees:
            if (
                emp.plan
                and emp.plan not in ("Medical", "Waived", "None", "NA", "N/A")
                and not _is_non_medical(emp.plan, getattr(emp, "plan_type", ""))
            ):
                plan_candidates.add(emp.plan)

    active_plans = sorted(plan_candidates)

    # Harvest any carrier plan-to-Rx code pairs from renewal/plan docs (e.g. 'EO-UI/RXK65S' links 'eoui' <-> 'k65s')
    linked_plan_codes: dict[str, set[str]] = {}
    for d in all_docs:
        for m_pair in re.finditer(r"\b([A-Za-z]{2}-[A-Za-z0-9]{2,4})/([A-Za-z0-9]{3,8})\b", getattr(d, "text", "") or ""):
            c_main = re.sub(r"[^a-z0-9]", "", m_pair.group(1).lower())
            c_rx = re.sub(r"[^a-z0-9]", "", m_pair.group(2).lower())
            c_rx_short = c_rx[2:] if c_rx.startswith("rx") and len(c_rx) >= 5 else c_rx
            for k_code in (c_main, c_rx, c_rx_short):
                linked_plan_codes.setdefault(k_code, set()).update({c_main, c_rx, c_rx_short})

    def _num_in_sbc(n: str, sbc_norm: str) -> bool:
        if re.search(rf"\b{re.escape(n)}\b", sbc_norm):
            return True
        if n == "100" and ("no charge" in sbc_norm or "0% coinsurance" in sbc_norm):
            return True
        if n in ("90", "80", "70", "60", "50") and f"{100 - int(n)}% coinsurance" in sbc_norm:
            return True
        return False

    if sbc_missing:
        missing_list = [p for p in sbc_missing if not _is_non_medical(p)]
    elif has_sbc_doc and active_plans:
        missing_list = []
        for p in active_plans:
            matched = False
            p_no_year = re.sub(r"\b202[3-9]\b", " ", p)
            p_no_year = re.sub(r"\b(pos|ppo|hmo|epo|hsa|hdhp)\s+2[4-9]\b", r"\1", p_no_year, flags=re.I)
            p_low = p_no_year.lower()
            p_codes = set(_extract_plan_codes(p_no_year))
            for c_tok in list(p_codes):
                p_codes.update(linked_plan_codes.get(c_tok, set()))
            # Harvest any renewal/billing-code links (e.g. "Renewal plan linked: '0006-PPO' -> 'P621CHC'")
            if findings and getattr(findings, "renewal_notes", None):
                for rn in findings.renewal_notes:
                    m_lnk = re.search(r"Renewal plan linked:\s*'([^']+)'\s*->\s*'([^']+)'", str(rn))
                    if m_lnk:
                        src_c = re.sub(r"[^a-z0-9]", "", m_lnk.group(1).lower())
                        dst_c = re.sub(r"[^a-z0-9]", "", m_lnk.group(2).lower())
                        if src_c and dst_c and (src_c in p_codes or m_lnk.group(1).lower() in p_low):
                            p_codes.add(dst_c)
            long_model_codes = [
                tok for tok in re.findall(r"\b(?=[a-z0-9]*[a-z])(?=[a-z0-9]*\d)[a-z0-9]{5,}\b", p_low)
                if not re.fullmatch(r"202\d[a-z]?", tok)
            ]
            # Strip trailing alphanumeric plan code tokens before extracting numeric benefit parameters
            p_for_nums = re.sub(r"\b[A-Za-z]{1,4}\d{1,4}[A-Za-z0-9]*\b", " ", p_no_year)
            nums = re.findall(r"\d+", p_for_nums)
            metals = [m for m in ["bronze", "silver", "gold", "platinum"] if m in p_low]
            carriers = [c for c in ["oxford", "anthem", "aetna", "cigna", "uhc", "united", "blue", "bcbs", "florida blue", "humana"] if c in p_low]
            from utils import normalize_reversed_text
            for sbc in sbc_docs:
                sbc_head = normalize_reversed_text(re.sub(r"\s+", " ", (sbc.text or "")[:25000]))[:4000]
                bp_ids_str = " ".join(getattr(sbc, "sbc_plan_ids", None) or [])
                sbc_raw = (sbc.name + " " + bp_ids_str + " " + sbc_head)
                sbc_str = re.sub(r"(?<=\d),(?=\d)", "", sbc_raw.lower())
                sbc_codes = _extract_plan_codes(sbc_raw)
                if p_codes and (p_codes & sbc_codes):
                    matched = True
                    break
                if long_model_codes:
                    if all(mc in sbc_str for mc in long_model_codes):
                        matched = True
                        break
                    continue
                if carriers and not any(c in sbc_str for c in carriers):
                    continue
                if metals and not any(m in sbc_str for m in metals):
                    continue
                if nums:
                    key_nums = [n for n in nums if len(n) >= 3 or n in ("10", "15", "20", "25", "30", "35", "40", "45", "50", "60", "70", "80", "90", "100")]
                    if key_nums and all(_num_in_sbc(n, sbc_str) for n in key_nums):
                        matched = True
                        break
                    elif not key_nums and any(_num_in_sbc(n, sbc_str) for n in nums):
                        matched = True
                        break
                else:
                    matched = True
                    break
            if not matched:
                missing_list.append(p)
    elif not has_sbc_doc and not routing.is_florida:
        missing_list = active_plans
    else:
        missing_list = []

    if missing_list:
        sbc_items.append("Please provide complete SBCs for each currently enrolled medical plan:")
        sbc_items.extend(missing_list)
        sections.append(("SBC", sbc_items))
    elif not has_sbc_doc and census and census.active_medical_employees and any(
        re.search(r"\b(benefits?\s+booklet|benefits?\s+guide|enrollment\s+guide|employee\s+guide)\b", f"{d.name} {(d.text or '')[:1200]}", re.I)
        for d in all_docs
    ):
        sbc_items.append(
            "Please provide the current carrier Summary of Benefits and Coverage (SBC) for each medical plan in which employees are currently enrolled "
            "(an employee benefits booklet/guide does not replace the official carrier SBC)."
        )
        sections.append(("SBC", sbc_items))

    # 4. Census vs. Invoice Comparison Section
    comparison_items = []
    if not have_census and have_invoice:
        comparison_items.append("Employee census document was not provided. Census creation and comparison could not be completed.")
    elif have_census:
        if not have_invoice:
            comparison_items.append("Current medical invoice or Benefit Enrollment Register was not provided. Full census versus invoice comparison could not be completed.")

        # Check for missing required demographics & structural spouse-flag anomalies (Section 10.3 / 10.4)
        if census:
            for emp in census.canonical_census_employees:
                if not getattr(emp, "invoice_only", False) and getattr(emp, "disposition", "") != "EXCLUDE_PART_TIME":
                    if not emp.first or not str(emp.first).strip() or not is_valid_person_name(emp.first):
                        comparison_items.append(f"{emp.last}: First name is missing or illegible in the uploaded census. Please provide the employee's full legal name.")
                    if emp.coverage == "WP" and (not emp.plan or emp.plan.upper() in ("NA", "N/A", "NONE", "")) and not have_invoice:
                        comparison_items.append(f"{emp.last}: No medical election is on file. Please confirm whether {emp.last} will elect medical coverage upon completing the waiting period.")
                    for nt_txt, _ in (emp.notes or []):
                        if "spouse = y" in str(nt_txt).lower():
                            comparison_items.append(f"{emp.display}: {nt_txt}")

        unbilled_handled = set()
        conflict_handled = set()

        if have_invoice:
            pay_date, med_deductions, payroll_docs_desc, payroll_names = _extract_payroll_info(roles, docs)

            # Invoice details
            inv_doc = selected_invoices[0] if selected_invoices else None
            inv_num = inv_doc.number if inv_doc else ""
            inv_period = inv_doc.period_start.strftime("%B %Y") if inv_doc and inv_doc.period_start else ""
            inv_base = f"{inv_period} Benefit Invoice" if inv_period else "Benefit Invoice"
            inv_with_num = f"{inv_base} (#{inv_num})" if inv_num else inv_base
            inv_without_num = inv_base

            # (A) Unbilled Active Employees (enrolled on census, missing from invoice)
            unbilled_active = []
            if census:
                for emp in census.active_medical_employees:
                    if not _is_non_medical(emp.plan, getattr(emp, "plan_type", "")):
                        res = results.get(id(emp)) if results else None
                        if not res or not res.inv or getattr(res, "status", "") == "Unbilled Active":
                            unbilled_active.append(emp)

            for idx, emp in enumerate(unbilled_active):
                who = f"{emp.first} {emp.last}".strip()
                unbilled_handled.add(who.lower())
                p_obj = "him" if emp.gender in ("M", "Male", "Man / Male") else ("her" if emp.gender in ("F", "Female", "Woman / Female") else "them")
                p_subj = "he" if emp.gender in ("M", "Male", "Man / Male") else ("she" if emp.gender in ("F", "Female", "Woman / Female") else "they")
                p_subj_cap = p_subj.capitalize()
                p_poss = "his" if emp.gender in ("M", "Male", "Man / Male") else ("her" if emp.gender in ("F", "Female", "Woman / Female") else "their")

                # Coverage tier text
                if emp.coverage == "EE":
                    tier_str = "Employee Only"
                elif emp.coverage == "ES":
                    sp = next((d for d in emp.dependents if getattr(d, "role", "") == "SP" or getattr(d, "relationship", "") == "SP"), None)
                    if sp:
                        tier_str = f"Employee + Spouse (spouse {sp.first} {sp.last})"
                    else:
                        tier_str = "Employee + Spouse"
                elif emp.coverage == "EC":
                    chs = [d for d in emp.dependents if getattr(d, "role", "") == "CH" or getattr(d, "relationship", "") == "CH"]
                    if chs:
                        tier_str = f"Employee + Child(ren) (child {', '.join(d.first + ' ' + d.last for d in chs)})"
                    else:
                        tier_str = "Employee + Child(ren)"
                elif emp.coverage == "FAM":
                    deps = emp.dependents
                    if deps:
                        tier_str = f"Family ({', '.join(d.first + ' ' + d.last for d in deps)})"
                    else:
                        tier_str = "Family"
                else:
                    tier_str = emp.coverage

                eff_str = f", effective {emp.effective_date:%m/%d/%Y}" if getattr(emp, "effective_date", None) else ""

                fn = emp.first.lower().split()[0] if emp.first else ""
                ln = emp.last.lower().strip() if emp.last else ""
                ded_amt = med_deductions.get((fn, ln))

                inv_ref = inv_with_num if idx == 0 else inv_without_num

                if ded_amt is not None:
                    ded_clause = f", and the {pay_date} payroll deducts ${ded_amt:.2f} for medical"
                    inv_clause = f"However, {p_subj} is not billed for medical on the {inv_ref}."
                else:
                    ded_clause = ""
                    inv_clause = f"{p_subj_cap} is not billed for medical on the {inv_ref}."

                if emp.plan:
                    lead_clause = f"The enrollment report shows {p_obj} on {emp.plan}, {tier_str}{eff_str}{ded_clause}."
                else:
                    cobra_tag = " (COBRA)" if str(getattr(emp, "cobra", "") or "").upper() == "Y" else ""
                    lead_clause = f"The submitted census shows {p_obj}{cobra_tag} enrolled in {tier_str} medical coverage{eff_str}{ded_clause}."
                paragraph = (
                    f"{who}: {lead_clause} "
                    f"{inv_clause} Please confirm {p_poss} coverage status and provide a corrected invoice or Benefit Enrollment Register."
                )
                comparison_items.append(paragraph)

            # (B) Cross-document conflicts:
            # Per Sections 1.2, 12, 28, and 29 of the Controlling Underwriting Instructions,
            # payroll and wage documents must never drive enrollment deficiencies. Active medical employees
            # billed on invoice are not questioned merely because they do not appear on a payroll register.

        # (C) Waiting Period Employees (coverage == WP)
        if census:
            for emp in census.employees:
                if emp.coverage == "WP":
                    who = f"{emp.first} {emp.last}".strip()
                    p_subj = "he" if emp.gender in ("M", "Male", "Man / Male") else ("she" if emp.gender in ("F", "Female", "Woman / Female") else "they")
                    hire_str = f" (hired {emp.hire_date:%m/%d/%Y})" if emp.hire_date else ""
                    if emp.hire_date:
                        y = emp.hire_date.year + (1 if emp.hire_date.month == 12 else 0)
                        m = 1 if emp.hire_date.month == 12 else emp.hire_date.month + 1
                        elig_dt = date(y, m, 1)
                        elig_str = f" when {p_subj} becomes eligible on {elig_dt:%m/%d/%Y}"
                    else:
                        elig_str = f" when {p_subj} becomes eligible"
                    paragraph = (
                        f"{who}{hire_str}: No medical election is on file. "
                        f"Please confirm whether {p_subj} will enroll (plan and tier) or waive{elig_str}."
                    )
                    comparison_items.append(paragraph)

        # (D) Not-Eligible Employees (coverage == NE)
        if census:
            ne_emps = [e for e in census.employees if e.coverage == "NE"]
            if ne_emps:
                ne_names = [f"{e.first} {e.last}".strip() for e in ne_emps]
                if len(ne_names) == 1:
                    names_str = ne_names[0]
                    verb_str = "this employee"
                elif len(ne_names) == 2:
                    names_str = f"{ne_names[0]} and {ne_names[1]}"
                    verb_str = "these employees"
                else:
                    names_str = f"{', '.join(ne_names[:-1])} and {ne_names[-1]}"
                    verb_str = "these employees"
                paragraph = (
                    f"{names_str}: There are no benefit eligibility or enrollment records for {verb_str}. "
                    f"Please confirm whether they are part-time or otherwise not eligible for medical coverage."
                )
                comparison_items.append(paragraph)

        # (E) Fallback for any other exceptions in findings (if not handled above)
        if findings:
            for cat, who, detail in findings.exceptions:
                low_who = who.lower().strip()
                cat_low = cat.lower()
                det_low = detail.lower()
                if ("missing from invoice" in cat_low or "missing from invoice" in det_low) and low_who not in unbilled_handled:
                    comparison_items.append(f"Employee {who} is listed on the census with active coverage but is missing from the invoice.")
                elif "missing from census" in cat_low or "missing from census" in det_low:
                    if "terminated" in det_low or "recent term" in det_low:
                        m_eff = re.search(r"effective\s+([A-Za-z0-9/,\-\s]{4,20}?)(?:$|;|\.)", detail, re.I)
                        eff_part = f" effective {m_eff.group(1).strip()}" if m_eff else ""
                        comparison_items.append(
                            f"Employee {who} appears on the medical invoice but is not included on the employee census; "
                            f"per the submission email, this employee was terminated{eff_part} and has not been added to the census. "
                            f"Please confirm removal from coverage/billing."
                        )
                    else:
                        comparison_items.append(
                            f"Employee {who} appears on the invoice but is not included on the employee census "
                            f"(not added to the census pending confirmation)."
                        )
                elif "tier mismatch" in cat_low or "tier mismatch" in det_low:
                    comparison_items.append(f"Coverage tier mismatch for {who}: {detail}.")
                elif ("eligibility conflict" in cat_low or "eligibility conflict" in det_low) and low_who not in conflict_handled:
                    comparison_items.append(f"Eligibility conflict for {who}: {detail}.")
                elif "invalid dependent structure" in cat_low:
                    if "no spouse listed" in det_low:
                        comparison_items.append(
                            f"{who}: {detail}. Please confirm whether a spouse is covered and provide the spouse's name, DOB, and gender."
                        )
                    elif "no child listed" in det_low:
                        comparison_items.append(
                            f"{who}: {detail}. Please confirm whether any children are covered and provide their details (or confirm Employee + Spouse tier)."
                        )
                    else:
                        comparison_items.append(
                            f"{who}: Tier does not match dependent structure ({detail}). Please confirm the covered dependents and coverage tier."
                        )

    if comparison_items:
        sections.append(("Census vs. Invoice Comparison", comparison_items))

        # 4b. Census Clarification Section (data-driven; shared with Learning Engine validator)
    #     Unresolved/invalid coverage codes, heuristically interpreted codes (e.g. QW),
    #     payroll employees absent from the census, declared-vs-census headcount, and Agent Blueprint clarifications.
    if have_census and census:
        try:
            from clarifications import collect_clarifications
            _, _, _, _pay_names = _extract_payroll_info(roles, docs)
            clar = collect_clarifications(prospect, census, roles=roles, docs=docs,
                                          invoice_records=invoice_records, extra_payroll_names=_pay_names,
                                          selected_invoices=selected_invoices)
            existing_low = "\n".join(comparison_items).lower()
            clar_items = [c.text for c in clar if c.text and c.text.lower() not in existing_low]
            seen_clar_low = {c.lower() for c in clar_items} | {c.lower() for c in comparison_items}
            if findings and getattr(findings, "notes", None):
                for fn_note in findings.notes:
                    fn_s = str(fn_note or "").strip()
                    if not fn_s or fn_s.lower() in seen_clar_low:
                        continue
                    if any(k in fn_s.lower() for k in ("please confirm", "please provide", "please clarify", "conflict:")):
                        clar_items.append(fn_s)
                        seen_clar_low.add(fn_s.lower())
            if getattr(census, "census_notes", None):
                for cn_note in census.census_notes:
                    cn_s = str(cn_note or "").strip()
                    if not cn_s or cn_s.lower() in seen_clar_low:
                        continue
                    if (
                        ("appears as an employee on" in cn_s.lower() and "please confirm" in cn_s.lower())
                        or ("conflict:" in cn_s.lower() and "please confirm" in cn_s.lower())
                    ):
                        clar_items.append(cn_s)
                        seen_clar_low.add(cn_s.lower())
            if clar_items:
                sections.append(("Census Clarification", clar_items))
        except Exception as _clar_err:  # never break email generation
            import logging as _lg
            _lg.getLogger("census.router").warning("Clarification detection skipped: %s", _clar_err)

    # 5. Renewal Section (Include ONLY when renewal is required under PEO & 90-day rule)
    if renewal_required and not have_renewal:
        sections.append(("Renewal", [
            "Current PEO renewal document with proposed renewal rates is required as the prospect is with a PEO and renewal is within 90 days."
        ]))
    elif renewal_required and have_renewal:
        ren_items: list[str] = []
        # Multi-entity check: when multiple entity censuses exist but fewer renewal docs were provided,
        # identify any entity whose renewal document was not included (e.g., Magnolia in a 7-entity group).
        if roles:
            census_docs = roles.get("census") or []
            ren_role_docs = roles.get("renewal") or []
            if len(census_docs) > len(ren_role_docs) and len(ren_role_docs) >= 1:
                ren_names_texts = [f"{getattr(d, 'name', '')} {(getattr(d, 'text', '') or '')[:1500]}" for d in ren_role_docs]
                ren_blob = " ".join(ren_names_texts).lower()
                # Build initials/acronyms of renewal filenames (e.g. "A Perfect Smile" -> "aps")
                ren_acronyms = set()
                for d in ren_role_docs:
                    wds = re.findall(r"[A-Za-z]+", Path(getattr(d, "name", "")).stem)
                    for n in range(2, min(5, len(wds) + 1)):
                        ren_acronyms.add("".join(w[0].lower() for w in wds[:n]))
                missing_ren_entities: list[str] = []
                for cd in census_docs:
                    stem = re.sub(r"(?i)\b(ee\s*census|eecensus|employee\s*census|census|updated|final|copy)\b", " ", Path(getattr(cd, "name", "")).stem)
                    stem = re.sub(r"[_\-\(\)\[\]]+", " ", stem)
                    tokens = [t for t in stem.split() if len(t) >= 3]
                    if tokens and not any((t.lower() in ren_blob or t.lower() in ren_acronyms) for t in tokens):
                        ent_label = " ".join(tokens).strip()
                        if ent_label and ent_label not in missing_ren_entities:
                            missing_ren_entities.append(ent_label)
                if missing_ren_entities:
                    ren_items.append(
                        f"Renewal document(s) were not provided for the following entity/entities (required under PEO 90-day rule): {', '.join(missing_ren_entities)}."
                    )
        # Undated renewal / allocation schedule confirmation: when a PEO renewal rate schedule is provided
        # without an explicit printed renewal effective date (e.g. Medical Allocation Report), ask to confirm
        # the effective date and that the proposed rates are final.
        if findings is not None and getattr(findings, "renewal_effective", None) is None:
            ren_dt_match = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", str(getattr(findings, "renewal_reason", "") or ""))
            eff_clause = f" effective {ren_dt_match.group(1)}" if ren_dt_match else ""
            ren_items.append(
                f"The submitted renewal/rate schedule shows proposed renewal rates without an explicit effective date. "
                f"Please confirm these are the final renewal rates{eff_clause} and provide the official dated renewal document if available."
            )
        if ren_items:
            sections.append(("Renewal", ren_items))

    # 6. Claims Documents Section (Include ONLY when required under Self/Level & >50 EEs rule)
    if claims_required:
        _c_months, _c_start, _c_end, _c_has_large = _summarize_submitted_claims(all_docs, roles=roles)
        if _c_months == 0:
            sections.append(("Claims Documents", [
                "24 months of monthly medical claims reports and large-claimant information are required for a self/level-funded group with over 50 enrolled employees."
            ]))
        elif _c_months < 24:
            _rng = f" ({_c_start} - {_c_end})" if (_c_start and _c_end) else ""
            _large_clause = "" if _c_has_large else " and large-claimant history"
            sections.append(("Claims Documents", [
                f"Submitted claims reports cover {_c_months} month(s){_rng}; 24 months of monthly medical claims{_large_clause} are required for a self/level-funded group with over 50 enrolled employees. Please provide the additional {24 - _c_months} month(s) of claims history."
            ]))
        elif not _c_has_large:
            sections.append(("Claims Documents", [
                "24 months of monthly claims were provided, but a large-claimant (high-claimant) report was not included. Please provide the large-claimant report for this self/level-funded group."
            ]))

    # 7. Section 28 & 29 Deterministic Email Normalization & False-Positive Prevention Gate
    from rules.s28_s29_missing_email import (
        filter_and_normalize_email_sections,
        is_virgin_group_submission,
    )
    _is_virgin = is_virgin_group_submission(
        prospect=prospect,
        have_invoice=have_invoice,
        docs=all_docs,
        findings=findings,
    )
    sections = filter_and_normalize_email_sections(
        sections,
        is_florida=bool(getattr(routing, "is_florida", False)),
        is_virgin=_is_virgin,
    )

    return subject, sections


def generate_missing_information_email(
    prospect: Prospect,
    routing: RoutingDecision,
    findings: Findings,
    census: Census | None,
    have_census: bool,
    have_invoice: bool,
    have_renewal: bool,
    renewal_required: bool,
    claims_required: bool,
    sbc_missing: list[str] | None = None,
    ghq_present: bool = True,
    ghq_partial: bool = False,
    ghq_details: list[str] | None = None,
    roles: dict | None = None,
    selected_invoices: list[InvoiceDoc] | None = None,
    invoice_records: list[InvoiceRecord] | None = None,
    results: dict | None = None,
    docs: list[RawDoc] | None = None,
) -> str:
    """Generate the standardized ready-to-send Missing Information Email per the Master Unified Medical Submission Agent Instruction."""
    subject, sections = build_missing_information_email_parts(
        prospect=prospect, routing=routing, findings=findings, census=census,
        have_census=have_census, have_invoice=have_invoice, have_renewal=have_renewal,
        renewal_required=renewal_required, claims_required=claims_required,
        sbc_missing=sbc_missing, ghq_present=ghq_present, ghq_partial=ghq_partial,
        ghq_details=ghq_details, roles=roles, selected_invoices=selected_invoices,
        invoice_records=invoice_records, results=results, docs=docs,
    )
    return format_missing_information_email_text(subject, sections)


def format_missing_information_email_text(subject: str, sections: list[tuple[str, list[str]]]) -> str:
    """Render structured (subject, sections) as plain text."""
    lines = [
        f"Subject: {subject}",
        "Hello,",
        "Please provide or clarify the following information required to complete the medical submission:",
    ]
    if not sections:
        lines.append("No missing information or material discrepancies were identified in the submitted medical documentation.")
    else:
        for sec_title, items in sections:
            lines.append(sec_title)
            for it in items:
                lines.append(it)

    lines.append("Thank you.")
    return "\n".join(lines)


def write_missing_information_docx(path: Path, subject: str, sections: list[tuple[str, list[str]]]) -> None:
    """Write the Missing Information Email as a formatted Word (.docx) document for clean email copy-paste."""
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)

    subj_p = doc.add_paragraph()
    subj_p.paragraph_format.space_after = Pt(8)
    lbl = subj_p.add_run("Subject: ")
    lbl.bold = True
    subj_p.add_run(subject)

    hello_p = doc.add_paragraph("Hello,")
    hello_p.paragraph_format.space_after = Pt(6)

    intro_p = doc.add_paragraph(
        "Please provide or clarify the following information required to complete the medical submission:"
    )
    intro_p.paragraph_format.space_after = Pt(8)

    if not sections:
        p = doc.add_paragraph(
            "No missing information or material discrepancies were identified in the submitted medical documentation."
        )
        p.paragraph_format.space_after = Pt(8)
    else:
        for sec_title, items in sections:
            h = doc.add_paragraph()
            h.paragraph_format.space_before = Pt(8)
            h.paragraph_format.space_after = Pt(4)
            run = h.add_run(sec_title)
            run.bold = True
            run.font.name = "Calibri"
            run.font.size = Pt(12)

            for it in items:
                bp = doc.add_paragraph(style="List Bullet")
                bp.paragraph_format.space_after = Pt(3)
                r = bp.add_run(it)
                r.font.name = "Calibri"
                r.font.size = Pt(11)

    thanks_p = doc.add_paragraph("Thank you.")
    thanks_p.paragraph_format.space_before = Pt(8)
    doc.save(str(path))
