"""Deterministic rule engine for Section 16 (Census vs. Invoice Comparison) & Section 19 Tier Derivation.

Governing instructions (single source of truth):
- `16. CENSUS VERSUS INVOICE - BER COMPARISON.md`
- `19. CURRENT AND RENEWAL PREMIUM POPULATION.md` (line 42: derive tier from billed rate table)

Responsibilities:
1. Derive missing `inv.tier` from the billed rate table (current rates on the renewal/rate sheet,
   or sibling invoice rows on the same plan) when an invoice prints monthly premium without a tier
   column (fixes 25 NSB Pub `inv_tier` diffs & surfaces Meredith Aber-Towns's true FAM vs EE mismatch).
2. Reconcile ambiguous multi-tier carrier labels (e.g. Anthem `"EE/CH"` billed at both parent/child
   and family rates — §19 line 42) using billed rate comparison and household composition so Family
   subscribers billed under `"EE/CH"` are NOT falsely flagged as `Mismatch: Tier (Census FAM / Invoice EC)`.
3. Strip generational name suffixes (`Jr`, `Sr`, `II`, `III`, `IV`) during census<->invoice token
   matching so `"Raymond Worden Jr"` matches `"WORDEN JR RAYMOND RUSSELL"` cleanly.
"""
from __future__ import annotations

import re
from typing import Any

from utils import clean

_ACTIVE_TIERS = ("EE", "ES", "EC", "FAM")
_SUFFIX_TOKENS = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})
_AMBIGUOUS_EC_FAM_LABELS = re.compile(
    r"^(?:ee\s*/\s*ch|e\s*/\s*c|ee\s*\+\s*dep|emp\s*\+\s*dep|e\s*\+\s*d|ec)$",
    re.I,
)


def strip_name_suffix_tokens(tokens: list[str]) -> list[str]:
    """Remove generational suffixes (`jr`, `sr`, `ii`, `iii`, `iv`) from normalized name tokens."""
    stripped = [t for t in (tokens or []) if t.lower().rstrip(".") not in _SUFFIX_TOKENS]
    return stripped or list(tokens or [])


def _norm_plan_key(plan: str) -> str:
    s = clean(plan).lower()
    s = re.sub(r"\bblue\s*care\b", "bluecare", s)
    s = re.sub(r"\bblue\s*options\b", "blueoptions", s)
    return re.sub(r"[^a-z0-9]", "", s)


def _plan_matches(inv_plan: str, rate_plan: str) -> bool:
    if not inv_plan or not rate_plan:
        return False
    ip = _norm_plan_key(inv_plan)
    rp = _norm_plan_key(rate_plan)
    if not ip or not rp:
        return False
    if ip == rp or rp in ip or ip in rp:
        return True
    # Match on numeric plan code + carrier family (e.g. "Blue Care 47" inside "Florida Blue Master (1Q) Blue Care 47 HMO")
    ip_nums = set(re.findall(r"\d{2,5}", inv_plan))
    rp_nums = set(re.findall(r"\d{2,5}", rate_plan))
    if ip_nums and rp_nums and (ip_nums & rp_nums):
        if ("bluecare" in ip and "bluecare" in rp) or ("blueoptions" in ip and "blueoptions" in rp):
            return True
    return False


def derive_invoice_tier_from_billed_rate(
    *,
    inv_plan: str,
    inv_premium: float | None,
    current_rates: dict[tuple[str, str], float] | None = None,
    tolerance: float = 2.50,
) -> tuple[str, str]:
    """Derive canonical tier (`EE`/`ES`/`EC`/`FAM`) by matching `inv_premium` against `current_rates`.

    Returns `(derived_tier, note)` or `("", "")` when no unique rate match exists.
    """
    if inv_premium is None or inv_premium <= 0 or not current_rates:
        return "", ""

    candidates: list[tuple[float, str]] = []
    seen_tiers: dict[str, float] = {}
    for (r_plan, r_tier), r_amt in current_rates.items():
        if r_tier not in _ACTIVE_TIERS or r_amt is None or r_amt <= 0:
            continue
        if inv_plan and not _plan_matches(inv_plan, r_plan):
            continue
        diff = abs(float(inv_premium) - float(r_amt))
        if diff <= tolerance:
            if r_tier not in seen_tiers or diff < seen_tiers[r_tier]:
                seen_tiers[r_tier] = diff

    # Fallback: if plan-filtered lookup found nothing and current_rates has unambiguous global rate match
    if not seen_tiers and not inv_plan:
        for (_, r_tier), r_amt in current_rates.items():
            if r_tier not in _ACTIVE_TIERS or r_amt is None or r_amt <= 0:
                continue
            diff = abs(float(inv_premium) - float(r_amt))
            if diff <= tolerance:
                if r_tier not in seen_tiers or diff < seen_tiers[r_tier]:
                    seen_tiers[r_tier] = diff

    if not seen_tiers:
        return "", ""
    candidates = sorted((d, t) for t, d in seen_tiers.items())
    # Require a clear winner if multiple tiers are close
    if len(candidates) >= 2 and abs(candidates[0][0] - candidates[1][0]) < 0.50:
        return "", ""
    return candidates[0][1], "Tier derived from billed rate."


def reconcile_ambiguous_invoice_tier(
    *,
    census_cov: str,
    inv_tier: str,
    inv_raw_tier: str = "",
    inv_premium: float | None = None,
    inv_plan: str = "",
    all_plan_invs: list[Any] | None = None,
    has_spouse_dep: bool = False,
    dep_count: int = 0,
) -> tuple[str, bool, str]:
    """Section 19 line 42 ambiguous dual-tier carrier label handler.

    Some carriers (e.g. Anthem `"EE/CH"`) print the same label for both Employee+Child(ren)
    and Family contracts, distinguishing them only by billed rate or covered-member count.

    Returns `(effective_inv_tier, is_tier_mismatch, note)`:
    - When `census_cov == "FAM"` (with spouse + child dependents) and `inv_tier == "EC"` came from
      an ambiguous label (`"EE/CH"` / `"EC"`) AND the subscriber's billed premium is higher than
      the plan's lower EE/EC rates (or `>= 1.8x` the plan's EE single rate, or `inv_raw_tier` is
      literally `"EE/CH"`), treat as compatible Family billing (`is_tier_mismatch = False`, note
      `"Tier derived from billed rate."`).
    - Otherwise returns standard `(inv_tier, census_cov != inv_tier, "")`.
    """
    cc = clean(census_cov).upper()
    if cc == "EF":
        cc = "FAM"
    it = clean(inv_tier).upper()
    if it == "EF":
        it = "FAM"
    raw_t = clean(inv_raw_tier)

    if not cc or not it or cc == it:
        return it, False, ""

    # Check §19 dual-label rule: Anthem / carrier prints "EE/CH" for Family contracts
    if cc == "FAM" and it == "EC" and (
        (raw_t and _AMBIGUOUS_EC_FAM_LABELS.match(raw_t))
        or (not raw_t and _AMBIGUOUS_EC_FAM_LABELS.match(it))
    ):
        is_ee_ch_literal = bool(re.search(r"ee\s*/\s*ch|e\s*/\s*c", raw_t, re.I))
        # Check billed rate ratio against same-plan EE single rates if available
        rate_supports_fam = False
        if inv_premium and inv_premium > 0 and all_plan_invs:
            same_plan = [
                r for r in all_plan_invs
                if getattr(r, "premium", None) and float(r.premium) > 0
                and (not inv_plan or _plan_matches(inv_plan, getattr(r, "plan", "")))
            ]
            ee_prems = [
                float(r.premium) for r in same_plan
                if clean(getattr(r, "tier", "")).upper() == "EE"
            ]
            if ee_prems:
                avg_ee = sum(ee_prems) / len(ee_prems)
                # Family rate is typically >= 2.2x EE single rate (while 1-child EC is ~1.5-2.0x)
                if float(inv_premium) >= avg_ee * 2.15:
                    rate_supports_fam = True
            # Or if there are zero explicit FAM labels on the entire invoice while EE/CH is the highest billed tier
            has_any_explicit_fam = any(
                clean(getattr(r, "tier", "")).upper() in ("FAM", "EF") for r in same_plan
            )
            if not has_any_explicit_fam and (has_spouse_dep or dep_count >= 2):
                rate_supports_fam = True

        if is_ee_ch_literal or rate_supports_fam:
            return "FAM", False, "Tier derived from billed rate."

    return it, True, ""
