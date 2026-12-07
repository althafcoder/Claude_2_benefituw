"""Deterministic rule engine for Section 10 (Census Standardization & Optional Field Preservation).

Governing instructions (single source of truth):
- `10. CENSUS STANDARDIZATION AND REQUIRED FIELDS.md`
- `24. CIGNA MARSH-TO-SBU RECONCILIATION.md`

Responsibilities:
1. Preserve employee `Email` and `Phone` values from source spreadsheets (e.g. Buffalo Society
   CSV `'Email'` column) into `person.raw_data["email"]` / `person.raw_data["phone"]` so SBU &
   RAPT workbooks never drop available employee emails.
2. Strictly enforce employee-only email extraction (never copy dependent email onto employee or
   employee email onto dependent rows).
"""
from __future__ import annotations

import re
from typing import Any

from utils import clean

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_EMAIL_HDR_RE = re.compile(
    r"^(?:employee\s*|work\s*|business\s*|company\s*|corporate\s*|office\s*|personal\s*|home\s*|primary\s*|ee\s*)?"
    r"e[\-\s]?mail(?:\s*address)?\*?$",
    re.I,
)
_WORK_EMAIL_HDR_RE = re.compile(r"\b(work|business|company|corporate|office)\b", re.I)
_PERSONAL_EMAIL_HDR_RE = re.compile(r"\b(personal|home|private)\b", re.I)
_DEP_HDR_RE = re.compile(r"\b(dep(?:endent)?|spouse|child|emergency|beneficiary|broker|agent)\b", re.I)
_PHONE_HDR_RE = re.compile(r"^(?:employee\s*|work\s*|home\s*|cell\s*|mobile\s*|primary\s*|ee\s*)?(?:phone|telephone|mobile)(?:\s*(?:number|no|#))?\*?$", re.I)


def extract_employee_email(raw_row: dict[Any, Any] | None, headers: list[str] | None) -> str:
    """Extract a validated employee email address from a raw source row + header list.

    Precedence when multiple email columns exist (e.g. `PERSONAL E-MAIL` + `WORK E-MAIL`):
    Tier 1: Work / Business / Company / Office Email
    Tier 2: Generic `Email` / `Employee Email` / `Primary Email`
    Tier 3: Personal / Home Email (fallback when Work Email is absent/blank)
    """
    if not raw_row or not headers:
        return ""
    candidates: list[tuple[int, int, str]] = []
    for idx, hdr in enumerate(headers):
        h = clean(hdr)
        if not h or _DEP_HDR_RE.search(h):
            continue
        if _EMAIL_HDR_RE.match(h):
            val = clean(raw_row.get(idx))
            if val and _EMAIL_RE.match(val):
                if _WORK_EMAIL_HDR_RE.search(h):
                    tier = 0
                elif _PERSONAL_EMAIL_HDR_RE.search(h):
                    tier = 2
                else:
                    tier = 1
                candidates.append((tier, idx, val))
    if not candidates:
        return ""
    candidates.sort(key=lambda t: (t[0], t[1]))
    return candidates[0][2]


def extract_employee_phone(raw_row: dict[Any, Any] | None, headers: list[str] | None) -> str:
    """Extract an employee phone value from a raw source row + header list."""
    if not raw_row or not headers:
        return ""
    for idx, hdr in enumerate(headers):
        h = clean(hdr)
        if not h or _DEP_HDR_RE.search(h):
            continue
        if _PHONE_HDR_RE.match(h):
            val = clean(raw_row.get(idx))
            digits = re.sub(r"\D", "", val)
            if 10 <= len(digits) <= 11:
                return val
    return ""


def populate_sbu_optional_fields(person: Any) -> None:
    """Ensure `person.raw_data['email']` and `person.raw_data['phone']` are populated for EE rows."""
    if getattr(person, "role", "") != "EE":
        return
    rd = getattr(person, "raw_data", None)
    if not isinstance(rd, dict):
        return
    raw_row = rd.get("row") if isinstance(rd.get("row"), dict) else None
    headers = rd.get("headers") if isinstance(rd.get("headers"), list) else None
    if not raw_row or not headers:
        return
    if not rd.get("email"):
        em = extract_employee_email(raw_row, headers)
        if em:
            rd["email"] = em
    if not rd.get("phone"):
        ph = extract_employee_phone(raw_row, headers)
        if ph:
            rd["phone"] = ph
