"""Deterministic rule engine for Section 22 (Prospect Information Population & Sanitization).

Governing instructions (single source of truth):
- `22. PROSPECT INFORMATION POPULATION IN THE CENSUS.md`

Responsibilities:
1. Reject carrier toll-free / customer-service phone numbers (`1-800`, `800`, `888`, `877`,
   `866`, `855`, `844`, `833`) from `prospect.contact_phone` (fixes Vaneesa `1-800-352-2583`).
2. Reject form/template field labels and parsing artifacts (`"Title:"`, `"E-Mail:"`,
   `"Address:"`, `"Headquarters Adress"`, `"Company Name:"`, bare single digits like `"6"`)
   from `legal_name`, `contact_name`, `contact_phone`, `city`, `state`, and `zip_code`
   (fixes NSB Pub `Contact='TITLE:'`, Blueprint `City/State/ZIP='6'`, and ECG/York IE bogus
   `"Headquarters Adress"` legal entity mismatches).
3. Standardize prospect ZIP codes to 5-digit format (`33770-3763` -> `33770`).
"""
from __future__ import annotations

import re
from typing import Any

from utils import clean

_TOLL_FREE_PREFIXES = frozenset({"800", "888", "877", "866", "855", "844", "833"})

_FORM_LABEL_ARTIFACT_RE = re.compile(
    r"^(?:"
    r"(?:title|e[\-\s]?mail|phone|fax|contact|address|city|state|zip|company\s*name|"
    r"legal\s*name|fein|ein|sic|naics|broker|carrier|effective\s*date|website)\s*:?"
    r"|headquarters?\s*ad{1,2}ress?"
    r"|business\s*information"
    r"|prospect\s*information"
    r"|company\s*information"
    r"|required(?:\s+for\s+all.*)?"
    r"|n/?a|none|unknown|tbd|\d{1,2}"
    r")$",
    re.I,
)


def is_toll_free_or_carrier_phone(phone: Any) -> bool:
    """Return True if `phone` is a toll-free customer-service line (800/888/877/866/855/844/833)."""
    s = clean(phone)
    if not s:
        return False
    digits = re.sub(r"\D", "", s)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return len(digits) == 10 and digits[:3] in _TOLL_FREE_PREFIXES


def is_form_label_artifact(value: Any) -> bool:
    """Return True if `value` is a spreadsheet/PDF form label or parsing artifact rather than real data."""
    s = clean(value)
    if not s:
        return False
    if s.endswith(":") and len(s) <= 35:
        return True
    return bool(_FORM_LABEL_ARTIFACT_RE.match(s))


def format_zip5(zip_val: Any) -> str:
    """Normalize a US ZIP or ZIP+4 (`33770-3763`) to 5-digit text (`33770`)."""
    s = clean(zip_val)
    if not s:
        return ""
    m = re.match(r"^(\d{5})(?:-\d{4})?$", s)
    if m:
        return m.group(1)
    digits = re.sub(r"\D", "", s)
    if len(digits) in (5, 9):
        return digits[:5]
    return s


def sanitize_prospect_info(prospect: Any) -> None:
    """Clean carrier toll-free phones, form-label artifacts, and ZIP+4 on a `Prospect` object."""
    if prospect is None:
        return

    if is_toll_free_or_carrier_phone(getattr(prospect, "contact_phone", "")) or is_form_label_artifact(getattr(prospect, "contact_phone", "")):
        prospect.contact_phone = ""

    if is_form_label_artifact(getattr(prospect, "contact_name", "")):
        prospect.contact_name = ""

    if is_form_label_artifact(getattr(prospect, "contact_title", "")):
        prospect.contact_title = ""

    if is_form_label_artifact(getattr(prospect, "city", "")):
        prospect.city = ""

    if is_form_label_artifact(getattr(prospect, "address", "")):
        prospect.address = ""

    z = getattr(prospect, "zip_code", "")
    if z:
        if is_form_label_artifact(z):
            prospect.zip_code = ""
        else:
            prospect.zip_code = format_zip5(z)

    csz = clean(getattr(prospect, "city_state_zip", ""))
    if csz:
        if is_form_label_artifact(csz):
            prospect.city_state_zip = ""
        else:
            # Normalize trailing ZIP+4 (e.g. "Windermere, FL 34786-8427" -> "Windermere, FL 34786")
            prospect.city_state_zip = re.sub(r"\b(\d{5})-\d{4}\b", r"\1", csz)
