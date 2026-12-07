"""Deterministic rule engine for Section 20 (Plan Name Resolution & Normalization).

Governing instructions (single source of truth):
- `20. MOST USED PLAN LOGIC (1).md`
- `12. SBC REQUIREMENT AND REVIEW.md`
- `16. CENSUS VERSUS INVOICE - BER COMPARISON.md`

Responsibilities:
1. Detect opaque carrier plan codes (e.g. `0033LC`, `0033LA`, `0024GI`, `FLBLUE01-1Q`)
   vs human-readable medical plan names (`BS-CA PPO 1000 S NTL`, `Aetna PPO 5000 Dallas`).
2. Select the descriptive plan column (`Plan Descr Long`, `Plan Description`, `Plan Option`)
   over a coded column (`Plan Name` containing `0033LC`, `Plan ID`) whenever both exist in a table.
3. Build a submission-wide `code -> readable_plan_name` dictionary deterministically from all
   spreadsheet tables across the submission.
4. Normalize current medical plan names:
   - Replace opaque carrier codes via the lookup table.
   - Strip renewal successor arrows (`"NY PPO $1650 HSA -> $1700 HSA"` -> `"NY PPO $1650 HSA"`).
   - Normalize Unicode non-breaking/typographic hyphens (`\\u2010..2015`, `\\u2212`) to ASCII `-`.
"""
from __future__ import annotations

import re
from typing import Any

_PLAN_KEYWORDS_RE = re.compile(
    r"\b(ppo|hmo|epo|pos|hdhp|hsa|hra|copay|blue\s*care|blue\s*options|blue\s*shield|"
    r"aetna|cigna|uhc|united|anthem|bcbs|humana|kaiser|univera|oscar|oxford|"
    r"silver|gold|bronze|platinum|choice\s*plus|open\s*access|navigate|everyday|access|"
    r"bs-ca|fl\s*blue|florida\s*blue)\b",
    re.I,
)

# Short alphanumeric carrier codes like 0033LC, 0033LA, 0033L9, 0024GI, 0024E3, FLBLUE01-1Q
_OPAQUE_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-_]{2,14}$", re.I)

_UNICODE_HYPHENS_RE = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]")
_SUCCESSOR_ARROW_RE = re.compile(r"\s*(?:→|->|=>)\s*.*$")

_PLAN_CODE_HDR_RE = re.compile(r"^(?:plan\s*(?:id|code|name|no|num|#)|medical\s*plan\s*(?:id|code))$", re.I)
_PLAN_DESC_HDR_RE = re.compile(
    r"(?:plan\s*(?:descr(?:iption)?|desc)(?:\s*long)?|plan\s*long\s*descr(?:iption)?|"
    r"medical\s*plan\s*(?:descr(?:iption)?|name)|carrier\s*plan\s*(?:descr(?:iption)?|name)|"
    r"plan\s*marketing\s*name|benefit\s*plan\s*descr)",
    re.I,
)
_NON_MEDICAL_TEXT_RE = re.compile(
    r"\b(dental|vision|vsp|life|ad&?d|std|ltd|disability|voluntary|accident|"
    r"critical\s*illness|hospital\s*indemnity|fsa|hsa\s*contrib|commuter|401k|eap|legal|pet)\b",
    re.I,
)


def _s(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "nat", "none") else s


def is_carrier_plan_code(text: Any) -> bool:
    """Return True if `text` looks like an opaque carrier/PEO plan code (e.g. `0033LC`, `0024GI`)
    rather than a human-readable medical plan name.
    """
    s = _s(text)
    if not s or " " in s:
        return False
    if _PLAN_KEYWORDS_RE.search(s):
        return False
    # Must contain at least one digit and match compact code syntax
    return bool(_OPAQUE_CODE_RE.match(s) and any(ch.isdigit() for ch in s))


def clean_current_plan_name(text: Any) -> str:
    """Normalize a current medical plan name:
    - Replace typographic/non-breaking hyphens with standard ASCII `-`.
    - Strip renewal successor arrow annotations (`Plan A -> Plan B` -> `Plan A`).
    - Collapse redundant whitespace.
    """
    s = _s(text)
    if not s:
        return ""
    s = _UNICODE_HYPHENS_RE.sub("-", s)
    if "→" in s or "->" in s or "=>" in s:
        base = _SUCCESSOR_ARROW_RE.sub("", s).strip()
        if base:
            s = base
    return re.sub(r"\s+", " ", s).strip()


def pick_descriptive_plan_column(headers: list[str], sample_rows: list[list[Any]]) -> int | None:
    """When a table has multiple plan-like columns (e.g. `Plan Name` = `0033LC` AND
    `Plan Descr Long` = `BS-CA PPO 1000 S NTL`), return the column index of the
    human-readable descriptive plan column.
    """
    code_cols: list[int] = []
    desc_cols: list[int] = []
    for idx, hdr in enumerate(headers):
        h = _s(hdr)
        if not h:
            continue
        if _NON_MEDICAL_TEXT_RE.search(h):
            continue
        if _PLAN_DESC_HDR_RE.search(h):
            desc_cols.append(idx)
        elif _PLAN_CODE_HDR_RE.match(h):
            code_cols.append(idx)

    if not desc_cols:
        return None

    # Score each descriptive candidate by how many non-empty human-readable plan names it holds
    best_idx = None
    best_score = -1
    for idx in desc_cols:
        readable = 0
        coded = 0
        for row in sample_rows[:60]:
            if idx >= len(row):
                continue
            v = _s(row[idx])
            if not v or _NON_MEDICAL_TEXT_RE.search(v):
                continue
            if is_carrier_plan_code(v):
                coded += 1
            elif len(v) >= 4:
                readable += 1
        score = readable * 3 - coded
        if score > best_score and readable > 0:
            best_score = score
            best_idx = idx
    return best_idx


def build_plan_code_map(docs: list[Any]) -> dict[str, str]:
    """Deterministically build a `{UPPER_CODE: Readable Plan Name}` mapping from all
    spreadsheet tables in the submission that contain both a plan code column
    (e.g. `Plan Name` / `Plan ID` / `Plan Code`) and a plan description column
    (e.g. `Plan Descr Long` / `Plan Description`).
    """
    code_map: dict[str, str] = {}
    for doc in (docs or []):
        for tbl in (getattr(doc, "tables", None) or []):
            df = getattr(tbl, "df", None)
            if df is None or len(df) < 2:
                continue
            # Scan first 15 rows to locate header row containing both a code col and a desc col
            max_hdr = min(15, len(df))
            for r_idx in range(max_hdr):
                hdrs = [_s(v) for v in df.iloc[r_idx].tolist()]
                code_idxs = [i for i, h in enumerate(hdrs) if h and _PLAN_CODE_HDR_RE.match(h)]
                desc_idxs = [i for i, h in enumerate(hdrs) if h and _PLAN_DESC_HDR_RE.search(h) and not _NON_MEDICAL_TEXT_RE.search(h)]
                if not code_idxs or not desc_idxs:
                    continue
                # Optional benefit/plan type column to restrict to Medical rows when present
                pt_idx = next(
                    (i for i, h in enumerate(hdrs) if re.search(r"plan\s*type\s*(?:descr|desc|long)|benefit\s*type|coverage\s*type", h, re.I)),
                    None,
                )
                c_col, d_col = code_idxs[0], desc_idxs[0]
                if c_col == d_col:
                    continue
                for _, row in df.iloc[r_idx + 1:].iterrows():
                    if pt_idx is not None and pt_idx < len(row):
                        pt_v = _s(row.iloc[pt_idx])
                        if pt_v and _NON_MEDICAL_TEXT_RE.search(pt_v):
                            continue
                    code_v = _s(row.iloc[c_col]) if c_col < len(row) else ""
                    desc_v = _s(row.iloc[d_col]) if d_col < len(row) else ""
                    if not code_v or not desc_v:
                        continue
                    if desc_v.lower() in ("no medical enrollment", "none", "waived", "n/a", "na"):
                        continue
                    if _NON_MEDICAL_TEXT_RE.search(desc_v):
                        continue
                    if is_carrier_plan_code(code_v) and not is_carrier_plan_code(desc_v):
                        code_map.setdefault(code_v.upper(), clean_current_plan_name(desc_v))
                break

        # Also extract carrier PDF invoice Group-ID -> Medical Product pairs
        # (e.g. Health Net: "GROUP ID and NAME: BEX23A..." + "MEDICAL PRODUCT: SBGHMOWHOLECARE STATUS: ACTIVE").
        txt = getattr(doc, "text", None) or ""
        if txt and ("MEDICAL PRODUCT" in txt.upper() or "GROUPID" in txt.upper().replace(" ", "")):
            lines = txt.splitlines()
            for idx, ln in enumerate(lines):
                m_grp = re.search(r"GROUP\s*ID\s*and\s*NAME\s*:\s*([A-Z0-9]{4,10})\b", ln, re.I)
                if not m_grp:
                    # Also handle compressed PDF text where code is immediately followed by group name letters
                    m_grp = re.search(r"GROUP\s*ID\s*and\s*NAME\s*:\s*([A-Z]{1,4}\d{2,5}[A-Z]?)", ln, re.I)
                if not m_grp:
                    continue
                code_v = m_grp.group(1).strip().upper()
                if not is_carrier_plan_code(code_v):
                    continue
                # Look ahead 1..3 lines for MEDICAL PRODUCT: <name>
                for nxt in lines[idx + 1 : idx + 4]:
                    m_prod = re.search(r"MEDICAL\s*PRODUCT\s*:\s*(.+?)(?:\s+STATUS\s*:|$)", nxt, re.I)
                    if m_prod:
                        raw_prod = m_prod.group(1).strip()
                        if raw_prod and not _NON_MEDICAL_TEXT_RE.search(raw_prod):
                            human_prod = _humanize_compressed_product(raw_prod)
                            code_map.setdefault(code_v, f"{human_prod} ({code_v})")
                        break
    return code_map


def _humanize_compressed_product(raw: str) -> str:
    """Restore clean spacing in PDF-compressed carrier product names like `SBGHMOWHOLECARE`
    -> `SBG HMO WHOLECARE` or `SMALLBUSINESSPLANS-PPO` -> `SMALL BUSINESS PLANS-PPO`.
    """
    s = re.sub(r"\s+", " ", _s(raw)).strip()
    if " " in s:
        return s
    # Insert spaces around known insurance product tokens when PDF text lacked inter-word spaces
    tokens = [
        ("SMALLBUSINESSPLANS", "SMALL BUSINESS PLANS"),
        ("WHOLECARE", " WHOLECARE"),
        ("HMOWHOLECARE", " HMO WHOLECARE"),
        ("SBGHMO", "SBG HMO"),
        ("SBGPPO", "SBG PPO"),
        ("OOSPPO", "OOS PPO"),
        ("FULLNETWORK", "FULL NETWORK"),
        ("PLATINUM", " PLATINUM"),
        ("GOLD", " GOLD"),
        ("SILVER", " SILVER"),
        ("BRONZE", " BRONZE"),
    ]
    out = s
    for pat, rep in tokens:
        if pat in out.upper():
            out = re.sub(pat, rep, out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip()


def resolve_plan_name(raw_plan: Any, code_map: dict[str, str] | None = None) -> str:
    """Resolve an opaque plan code via `code_map` and normalize the resulting plan name."""
    s = clean_current_plan_name(raw_plan)
    if not s:
        return ""
    if code_map:
        mapped = code_map.get(s.upper())
        if mapped:
            return clean_current_plan_name(mapped)
    return s


def apply_plan_name_resolution(census: Any, invs: list[Any], docs: list[Any]) -> dict[str, str]:
    """Resolve opaque plan codes and normalize current plan names across census & invoice records.

    Mutates `emp.plan`, `dep.plan`, `inv.plan`, and `inv.raw_plan` in place and returns
    the discovered `code_map` for audit/logging.
    """
    code_map = build_plan_code_map(docs)
    for emp in (getattr(census, "employees", None) or []):
        if getattr(emp, "plan", None):
            emp.plan = resolve_plan_name(emp.plan, code_map)
        for dep in (getattr(emp, "dependents", None) or []):
            if getattr(dep, "plan", None):
                dep.plan = resolve_plan_name(dep.plan, code_map)
    for inv in (invs or []):
        if getattr(inv, "plan", None):
            inv.plan = resolve_plan_name(inv.plan, code_map)
        if getattr(inv, "raw_plan", None):
            inv.raw_plan = resolve_plan_name(inv.raw_plan, code_map)
    return code_map
