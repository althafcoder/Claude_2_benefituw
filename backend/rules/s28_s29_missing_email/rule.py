"""Deterministic rule engine for Section 28 (Missing Information Email) & Section 29 (False-Positive Test).

Governing instructions (single source of truth):
- `28. MISSING INFORMATION EMAIL.md`
- `29. FALSE-POSITIVE PREVENTION TEST FOR EVERY EMAIL ITEM.md`

Responsibilities:
1. Enforce the exact 7 authorized §28.3 section headings (`Document Access`, `Submission Routing`,
   `GHQ`, `SBC`, `Census vs. Invoice Comparison`, `Renewal`, `Claims Documents`). Never emit
   unauthorized headings like `"Census Clarification"` or `"Rate Sheet"`.
2. Enforce §29 False-Positive Prevention Test on every bullet:
   - Rule #2 (Applicability): omit GHQ for Cigna; omit missing-invoice request for confirmed
     Virgin Groups without current employer-sponsored medical coverage.
   - Rule #3 (Availability elsewhere / §6.1 Document Access): never ask for a password-locked
     file as "missing / not included" when it is already listed under `Document Access`.
   - Rule #6 (Workers' Comp exclusion): drop WC-only / salary-only / job-title-only items.
   - Rule #7 (Duplicate elimination): never repeat SBC requests, SIC code requests, headcount
     conflicts, effective-date conflicts, or blank-coverage employee questions across sections.
   - §21 / §29 Status rules: never complain about expected `WP` waiting-period, `NE` ineligible/PT,
     or confirmed `WO` waived employees lacking an invoice record; never flag valid Marsh/RAPT
     standard codes (`EF`, `FAM`, `EE`, `ES`, `EC`, `WO`, `WP`, `NE`, `RC`) as "not standard".
   - Form-label guard: drop bogus `"Legal Entity Mismatch ... Headquarters Adress"` items.
3. Provide `audit_email_compliance()` so both unit tests and `golden_set/score.py` verify every
   generated Missing Information Email against §28 & §29.
"""
from __future__ import annotations

import re
from typing import Any

from utils import clean

AUTHORIZED_EMAIL_SECTIONS: tuple[str, ...] = (
    "Document Access",
    "Submission Routing",
    "GHQ",
    "SBC",
    "Census vs. Invoice Comparison",
    "Renewal",
    "Claims Documents",
)

_SECTION_ORDER = {name: i for i, name in enumerate(AUTHORIZED_EMAIL_SECTIONS)}

_BOGUS_ENTITY_LABEL_RE = re.compile(
    r"legal\s+entity\s+mismatch.*?(?:headquarters?\s*ad{1,2}ress?|address\s*:|title\s*:|company\s+name\s*:|business\s+information)",
    re.I,
)
_BOGUS_STANDARD_CODE_RE = re.compile(
    r"(?:code|tier)\s*['\"]?\s*(?:ef|fam|ee|es|ec|wo|wp|ne|rc)\b[^'\"]*['\"]?\s*is\s+not\s+a\s+standard\s+coverage",
    re.I,
)
_WP_WAITING_PERIOD_BULLET_RE = re.compile(
    r"(?:becomes?\s+eligible\s+on|will\s+enroll\s*\(plan\s+and\s+tier\)\s+or\s+waive\s+when)",
    re.I,
)
_NE_PT_BOILERPLATE_RE = re.compile(
    r"there\s+are\s+no\s+benefit\s+eligibility\s+or\s+enrollment\s+records\s+for\s+(?:this|these)\s+employee",
    re.I,
)
_WO_WAIVED_CODE_NOISE_RE = re.compile(
    r"census\s+medical\s+tier\s+(?:code\s+['\"]?(?:waived|wo)['\"]?|was\s+marked\s+waived)",
    re.I,
)
_MISSING_INVOICE_BOILERPLATE_RE = re.compile(
    r"current\s+medical\s+invoice\s+or\s+benefit\s+enrollment\s+register\s+was\s+not\s+provided",
    re.I,
)
_SBC_PROSE_DUPLICATE_RE = re.compile(
    r"(?:^sbcs?\s*:|please\s+provide\s+(?:the\s+)?(?:complete\s+|official\s+|carrier\s+)?(?:[a-z0-9&\-\s]{0,30}?\s+)?sbcs?\b|"
    r"not\s+(?:an?\s+)?(?:official\s+)?(?:carrier|cms[\-\s]format|cms)\s+sbcs?|does\s+not\s+replace\s+the\s+official\s+(?:carrier\s+)?sbc)",
    re.I,
)
_WC_ONLY_RE = re.compile(
    r"^(?:missing\s+)?(?:workers'?\s*comp(?:ensation)?|wc\s+class|wc\s+code|wc\s+payroll|job\s+title|salary)\b",
    re.I,
)
_EMPTY_BOILERPLATE_RE = re.compile(
    r"^(?:none|n/?a|no\s+missing\s+information\b.*)$",
    re.I,
)
_VIRGIN_CARRIER_RE = re.compile(
    r"^(?:none|n/?a|na|no\s+current\s+(?:carrier|medical|coverage)|no\s+medical\s+coverage|virgin|not\s+currently\s+offered|not\s+applicable)$",
    re.I,
)
_VIRGIN_TEXT_RE = re.compile(
    r"(?:health\s+today\s*[:\-]\s*no\b|no\s+medical\s+coverage\b|no\s+current\s+employer[\-\s]sponsored\s+medical|"
    r"currently\s+offers?\s+health\s+insurance\s*[:\-]?\s*no\b|not\s+through\s+the\s+employer)",
    re.I,
)


def is_virgin_group_submission(
    prospect: Any,
    have_invoice: bool,
    docs: list[Any] | None = None,
    findings: Any = None,
) -> bool:
    """Return True when the submission is a confirmed Virgin Group (no current employer medical plan)."""
    if have_invoice:
        return False
    gt = clean(getattr(prospect, "group_type", "")).lower()
    if "virgin" in gt or "no current" in gt:
        return True
    carrier = clean(getattr(prospect, "current_carrier", ""))
    if carrier and _VIRGIN_CARRIER_RE.match(carrier):
        return True
    # Check findings / prospect text for explicit virgin-group / no-current-medical statement
    for d in (docs or []):
        txt = (getattr(d, "text", "") or "")[:6000]
        if _VIRGIN_TEXT_RE.search(txt):
            return True
    if findings and getattr(findings, "notes", None):
        for n in findings.notes:
            if _VIRGIN_TEXT_RE.search(str(n or "")):
                return True
    return False


def _topic_fingerprint(text: str) -> str:
    """Identify coarse semantic topics to prevent duplicate requests across bullets (§29 Rule #7)."""
    low = clean(text).lower()
    if re.search(r"\b(?:sic|naics)\b.*(?:code|not\s+provided|missing|blank)", low):
        return "missing_sic"
    if re.search(r"(?:^headcount|eligible\s+employee\s+count|employees?\s+on\s+payroll.*census\s+(?:lists|has))", low):
        return "headcount_mismatch"
    if re.search(r"(?:effective\s+date\s+conflict|confirm\s+the\s+(?:exact\s+)?proposed\s+(?:medical\s+)?effective\s+date)", low):
        return "effective_date_conflict"
    if re.search(r"(?:coverage\s+level\s+was\s+left\s+blank|no\s+(?:aetna\s+)?medical\s+election|medical\s+(?:coverage\s+)?status\s+(?:was\s+left\s+blank|not\s+provided))", low):
        return "blank_medical_status_group"
    if re.search(r"password\s+required\s+to\s+open|password[\-\s]protected", low):
        return "doc_access_locked"
    if re.search(
        r"(?:current\s+medical\s+invoice\s+or\s+benefit\s+enrollment\s+register\s+was\s+not\s+provided|"
        r"no\s+member[\-\s]level\s+(?:carrier\s+)?invoice\s+or\s+benefit\s+enrollment\s+register\s+was\s+submitted|"
        r"member[\-\s]level\s+medical\s+invoice\s+or\s+ber\s+(?:was\s+)?not\s+provided)",
        low,
    ):
        return "missing_invoice"
    return ""


def _route_section(heading: str, text: str, *, is_florida: bool) -> str:
    """Map legacy/unauthorized headings (e.g. 'Census Clarification') to exact §28.3 headings."""
    h = clean(heading)
    if h in AUTHORIZED_EMAIL_SECTIONS:
        return h
    low = clean(text).lower()
    if re.search(r"password[\-\s]protected|password\s+required\s+to\s+open|unreadable|corrupt", low):
        return "Document Access"
    if is_florida and re.search(r"^(?:the\s+)?(?:florida\s+blue\s+)?ghq\b|florida\s+prospect\s+routed\s+to\s+florida\s+blue.*ghq", low):
        return "GHQ"
    if _SBC_PROSE_DUPLICATE_RE.search(low):
        return "SBC"
    if re.search(r"(?:level[\-\s]funded|self[\-\s]funded).*(?:claims|large[\-\s]claimant)|24\s+months?\s+of\s+(?:monthly\s+)?(?:medical\s+)?claims", low):
        return "Claims Documents"
    return "Census vs. Invoice Comparison"


def passes_false_positive_test(
    heading: str,
    text: str,
    *,
    is_florida: bool,
    is_virgin: bool = False,
    locked_filenames: set[str] | None = None,
    has_sbc_section: bool = False,
    existing_topics: set[str] | None = None,
) -> tuple[bool, str]:
    """Run the Section 29 False-Positive Prevention Test on a single email bullet.

    Returns `(keep: bool, reject_reason: str)`.
    """
    t = clean(text)
    if not t or _EMPTY_BOILERPLATE_RE.match(t):
        return False, "empty_or_boilerplate"

    low = t.lower()

    # §28.3 / §29 Rule #2: Never request GHQ for Cigna (non-Florida)
    if heading == "GHQ" and not is_florida:
        return False, "ghq_not_applicable_for_cigna"

    # §29 Rule #2: Never request current medical invoice for confirmed Virgin Groups
    if is_virgin and _MISSING_INVOICE_BOILERPLATE_RE.search(low):
        return False, "virgin_group_no_current_invoice"

    # §28.3 Document Access / §29 Rule #3: Never claim a password-locked file is "missing / not included"
    if heading != "Document Access" and locked_filenames:
        for fn in locked_filenames:
            fn_l = clean(fn).lower()
            if fn_l and fn_l in low and any(k in low for k in ("not included", "missing", "please provide", "attachment")):
                return False, f"duplicate_locked_file:{fn}"

    # §29 Form-label guard: bogus "Legal Entity Mismatch ... Headquarters Adress"
    if _BOGUS_ENTITY_LABEL_RE.search(low):
        return False, "bogus_form_label_entity_mismatch"

    # §29 Standard code guard: EF / FAM / EE / ES / EC / WO / WP / NE / RC ARE standard codes
    if _BOGUS_STANDARD_CODE_RE.search(low):
        return False, "bogus_nonstandard_tier_code"

    # §21 / §29: Do not list expected WP waiting period or NE/PT non-enrolled employees solely for absence
    if _WP_WAITING_PERIOD_BULLET_RE.search(low):
        return False, "expected_wp_absence"
    if _NE_PT_BOILERPLATE_RE.search(low):
        return False, "expected_ne_pt_absence"
    if _WO_WAIVED_CODE_NOISE_RE.search(low):
        return False, "expected_wo_waived"

    # §29 Rule #6: Workers' Comp / salary-only exclusion
    if _WC_ONLY_RE.search(low):
        return False, "wc_or_salary_only"

    # §29 Rule #7: Duplicate prose SBC request when SBC section already exists
    if has_sbc_section and heading != "SBC" and _SBC_PROSE_DUPLICATE_RE.search(low):
        return False, "duplicate_sbc_request"

    # §29 Rule #7: Semantic topic deduplication (SIC, headcount, effective date, blank-coverage group)
    topic = _topic_fingerprint(t)
    if topic and existing_topics is not None:
        if topic in existing_topics:
            return False, f"duplicate_topic:{topic}"
        existing_topics.add(topic)

    return True, ""


def filter_and_normalize_email_sections(
    sections: list[tuple[str, list[str]]],
    *,
    is_florida: bool,
    is_virgin: bool = False,
    locked_filenames: set[str] | None = None,
) -> list[tuple[str, list[str]]]:
    """Enforce §28.3 authorized headings & §29 False-Positive Prevention across all email sections."""
    locked = {clean(x) for x in (locked_filenames or set()) if clean(x)}
    # Also harvest locked filenames directly from any Document Access section items
    for h, items in (sections or []):
        if clean(h) == "Document Access":
            for it in items:
                s_it = str(it)
                # Strip standard lead-in phrases before extracting filename
                s_it = re.sub(r"^(?:password\s+required\s+to\s+open|unable\s+to\s+open|locked\s+file\s*:?)\s+", "", s_it, flags=re.I)
                for m in re.findall(r"['\"]?([A-Za-z0-9][A-Za-z0-9 _\-\.\(\)]+\.(?:xlsx?|pdf|csv|zip|docx?))['\"]?", s_it, re.I):
                    locked.add(m.strip())

    has_sbc = any(clean(h) == "SBC" and bool(items) for h, items in (sections or []))
    buckets: dict[str, list[str]] = {}
    seen_exact: set[str] = set()
    seen_topics: set[str] = set()

    for raw_heading, items in (sections or []):
        for item in (items or []):
            t = clean(item)
            if not t:
                continue
            target_h = _route_section(raw_heading, t, is_florida=is_florida)
            # If SBC section already exists, drop secondary prose SBC explanations routed to SBC too
            if target_h == "SBC" and has_sbc and clean(raw_heading) != "SBC":
                continue
            norm_key = re.sub(r"\s+", " ", t.lower())
            if norm_key in seen_exact:
                continue
            keep, _reason = passes_false_positive_test(
                target_h,
                t,
                is_florida=is_florida,
                is_virgin=is_virgin,
                locked_filenames=locked,
                has_sbc_section=has_sbc,
                existing_topics=seen_topics,
            )
            if not keep:
                continue
            seen_exact.add(norm_key)
            buckets.setdefault(target_h, []).append(t)

    # Emit non-empty sections in strict §28.3 canonical order
    ordered = [
        (h, buckets[h])
        for h in AUTHORIZED_EMAIL_SECTIONS
        if buckets.get(h)
    ]
    return ordered


def audit_email_compliance(
    subject: str,
    sections: list[tuple[str, list[str]]],
    *,
    is_florida: bool,
    is_virgin: bool = False,
    locked_filenames: set[str] | None = None,
) -> list[str]:
    """Return a list of §28 / §29 compliance violations found in a rendered email (empty = 100% compliant)."""
    violations: list[str] = []
    if not clean(subject).startswith("Medical Submission Missing Information - "):
        violations.append("S28.1: Subject does not match 'Medical Submission Missing Information - [Prospect Name]'")

    has_sbc = any(clean(h) == "SBC" and bool(items) for h, items in sections)
    seen_topics: set[str] = set()
    for heading, items in sections:
        h = clean(heading)
        if h not in AUTHORIZED_EMAIL_SECTIONS:
            violations.append(f"S28.3: Unauthorized section heading '{h}'")
        if not items:
            violations.append(f"S28.5: Empty section '{h}'")
            continue
        for it in items:
            ok, reason = passes_false_positive_test(
                h,
                it,
                is_florida=is_florida,
                is_virgin=is_virgin,
                locked_filenames=locked_filenames,
                has_sbc_section=has_sbc,
                existing_topics=seen_topics,
            )
            if not ok:
                violations.append(f"S29 ({reason}): {clean(it)[:80]}")
    return violations
