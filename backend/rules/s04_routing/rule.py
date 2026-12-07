"""Deterministic rule engine for Section 4 (Prospect State & Template Routing).

Governing instruction (single source of truth):
- `4. PROSPECT STATE, CARRIER, AND TEMPLATE ROUTING.md`

Responsibilities:
1. Extract the prospect's primary business state reliably from AcroForm fillable PDF fields
   (e.g. `City: Kingston` / `State: WA` appended after blank template lines `State: ______`),
   so fillable-PDF RFPs never fail routing and withhold Marsh/SBU workbooks (fixes Karvid Partners).
"""
from __future__ import annotations

import re
from typing import Any

from utils import clean

_US_STATES = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN",
    "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT",
    "VT", "VA", "WA", "WV", "WI", "WY",
})

_STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

_ACROFORM_MARKER_RE = re.compile(r"(?:ACROFORM\s+FILLABLE\s+FIELDS|FILLABLE\s+FORM\s+FIELDS)", re.I)
_STATE_LINE_RE = re.compile(
    r"^\s*(?:hq\s+|business\s+|company\s+|primary\s+|mailing\s+|physical\s+|employer\s+)?state(?:\s+of\s+incorporation)?\s*[:=]\s*([A-Za-z ]{2,25})\s*$",
    re.I | re.M,
)
_CITY_LINE_RE = re.compile(r"^\s*(?:hq\s+|business\s+|company\s+)?city\s*[:=]\s*([A-Za-z][A-Za-z .'\-]{1,40})\s*$", re.I | re.M)
_ZIP_LINE_RE = re.compile(r"^\s*(?:hq\s+|business\s+|company\s+)?zip(?:\s*code)?\s*[:=]\s*(\d{5})(?:-\d{4})?\s*$", re.I | re.M)
_CSZ_RE = re.compile(r"\b([A-Z][a-zA-Z .'\-]{1,30}),\s*([A-Z]{2})\s+(\d{5})(?:-\d{4})?\b")


def _to_state_code(val: str) -> str:
    s = clean(val).strip(".,:; ")
    if not s or "_" in s:
        return ""
    u = s.upper()
    if u in _US_STATES:
        return u
    return _STATE_NAMES.get(s.lower(), "")


def extract_state_from_acroform_and_text(docs: list[Any]) -> tuple[str, str]:
    """Extract `(state_code, city_state_zip)` prioritizing AcroForm fillable fields on RFP/GHQ docs.

    Ignores blank template underscores (`State: ___________`) and broker/carrier license footers.
    """
    # Priority 1: AcroForm fillable fields in RFP / GHQ / Application PDFs
    ordered_docs = sorted(
        (docs or []),
        key=lambda d: (
            0 if re.search(r"(rfp|ghq|questionnaire|application|prospect)", getattr(d, "name", ""), re.I) else 1,
            getattr(d, "name", ""),
        ),
    )

    for doc in ordered_docs:
        txt = getattr(doc, "text", "") or ""
        if not txt:
            continue
        m_acro = _ACROFORM_MARKER_RE.search(txt)
        if m_acro:
            acro_block = txt[m_acro.start():]
            for m_st in _STATE_LINE_RE.finditer(acro_block):
                st = _to_state_code(m_st.group(1))
                if st:
                    city = ""
                    z5 = ""
                    mc = _CITY_LINE_RE.search(acro_block)
                    if mc and "_" not in mc.group(1):
                        city = clean(mc.group(1))
                    mz = _ZIP_LINE_RE.search(acro_block)
                    if mz:
                        z5 = mz.group(1)
                    csz = ", ".join(x for x in (city, f"{st} {z5}".strip()) if x)
                    return st, csz

    # Priority 2: Explicit non-underscore `State: XX` lines anywhere in RFP/GHQ documents (last 10k chars too!)
    for doc in ordered_docs:
        if not re.search(r"(rfp|ghq|questionnaire|application|prospect|email)", getattr(doc, "name", ""), re.I):
            continue
        txt = getattr(doc, "text", "") or ""
        for m_st in _STATE_LINE_RE.finditer(txt):
            st = _to_state_code(m_st.group(1))
            if st:
                city = ""
                z5 = ""
                mc = _CITY_LINE_RE.search(txt)
                if mc and "_" not in mc.group(1):
                    city = clean(mc.group(1))
                mz = _ZIP_LINE_RE.search(txt)
                if mz:
                    z5 = mz.group(1)
                csz = ", ".join(x for x in (city, f"{st} {z5}".strip()) if x)
                return st, csz

    # Priority 3: City, ST 12345 pattern in RFP/GHQ (excluding carrier/broker license lines)
    for doc in ordered_docs:
        if not re.search(r"(rfp|ghq|questionnaire|application|prospect|email)", getattr(doc, "name", ""), re.I):
            continue
        txt = getattr(doc, "text", "") or ""
        for ln in txt.splitlines():
            if re.search(r"(license|centerstone|decisionhr|decision\s*hr|insurance\s+services|po\s*box\s*\d+\s*,\s*jacksonville)", ln, re.I):
                continue
            m_csz = _CSZ_RE.search(ln)
            if m_csz and m_csz.group(2) in _US_STATES:
                return m_csz.group(2), f"{m_csz.group(1).strip()}, {m_csz.group(2)} {m_csz.group(3)}"

    return "", ""
