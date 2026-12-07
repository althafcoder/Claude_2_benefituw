"""Unit & golden-case regression tests for Section 16 Census vs Invoice Comparison."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s16_census_vs_invoice import (
    derive_invoice_tier_from_billed_rate,
    reconcile_ambiguous_invoice_tier,
    strip_name_suffix_tokens,
)


def test_nsb_pub_derives_exact_tier_from_billed_rate():
    """Golden case 03_nsb_pub: Benefits Report Flagler omits tier -> derive from current rates."""
    current_rates = {
        ("Blue Care 47", "EE"): 585.34,
        ("Blue Care 47", "ES"): 1287.74,
        ("Blue Care 47", "EC"): 1141.42,
        ("Blue Care 47", "FAM"): 1814.56,
        ("Blue Care 60", "EE"): 651.16,
        ("Blue Care 60", "EC"): 1269.72,
        ("Blue Care 71", "EE"): 454.40,
    }
    # Meredith Aber-Towns billed $1,814.56 -> FAM (exposes real mismatch vs Census EE!)
    tier, note = derive_invoice_tier_from_billed_rate(
        inv_plan="Florida Blue Master (1Q) Blue Care 47 HMO",
        inv_premium=1814.56,
        current_rates=current_rates,
    )
    assert tier == "FAM"
    assert note == "Tier derived from billed rate."

    # Caitlyn Arsenault billed $1,269.72 -> EC
    tier2, _ = derive_invoice_tier_from_billed_rate(
        inv_plan="Florida Blue Master (1Q) Blue Care 60 HMO",
        inv_premium=1269.72,
        current_rates=current_rates,
    )
    assert tier2 == "EC"

    # Nicolas Christaldi billed $454.40 -> EE
    tier3, _ = derive_invoice_tier_from_billed_rate(
        inv_plan="Florida Blue Master (1Q) Blue Care 71 HMO",
        inv_premium=454.40,
        current_rates=current_rates,
    )
    assert tier3 == "EE"


def test_york_ie_ambiguous_ee_ch_billed_at_family_rate_not_flagged_as_mismatch():
    """Golden case 10_york_ie: Anthem prints 'EE/CH' for Family contracts billed at ~$2,072 vs ~$576 EE."""
    invs = [
        SimpleNamespace(plan="SV 94Q8", tier="EE", premium=576.57),
        SimpleNamespace(plan="SV 94Q8", tier="EE", premium=545.38),
        SimpleNamespace(plan="SV 94Q8", tier="EC", premium=2072.35),
    ]
    eff_tier, is_mismatch, note = reconcile_ambiguous_invoice_tier(
        census_cov="FAM",
        inv_tier="EC",
        inv_raw_tier="EE/CH",
        inv_premium=2072.35,
        inv_plan="SV 94Q8",
        all_plan_invs=invs,
        has_spouse_dep=True,
        dep_count=3,
    )
    assert eff_tier == "FAM"
    assert is_mismatch is False
    assert note == "Tier derived from billed rate."


def test_real_tier_mismatch_still_flagged():
    eff_tier, is_mismatch, _ = reconcile_ambiguous_invoice_tier(
        census_cov="EE",
        inv_tier="FAM",
        inv_raw_tier="FAM",
        inv_premium=1814.56,
        inv_plan="Blue Care 47",
    )
    assert eff_tier == "FAM"
    assert is_mismatch is True


def test_name_suffix_stripping_matches_worden_jr():
    """Golden case 03_nsb_pub: 'Raymond Worden Jr' vs 'WORDEN JR RAYMOND RUSSELL'."""
    assert strip_name_suffix_tokens(["raymond", "worden", "jr"]) == ["raymond", "worden"]
    assert strip_name_suffix_tokens(["worden", "jr", "raymond", "russell"]) == ["worden", "raymond", "russell"]
