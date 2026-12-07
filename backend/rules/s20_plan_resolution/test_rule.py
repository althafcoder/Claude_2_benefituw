"""Unit & golden-case regression tests for Section 20 Plan Name Resolution."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s20_plan_resolution import (
    apply_plan_name_resolution,
    build_plan_code_map,
    clean_current_plan_name,
    is_carrier_plan_code,
    pick_descriptive_plan_column,
    resolve_plan_name,
)


def test_detects_blueprint_carrier_codes_vs_readable_names():
    for code in ("0033LC", "0033LA", "0033L9", "0024GI", "0024E3", "FLBLUE01-1Q"):
        assert is_carrier_plan_code(code) is True
    for name in ("BS-CA PPO 1000 S NTL", "Aetna PPO 5000 Dallas", "Access Silver 5", "BlueCare 47"):
        assert is_carrier_plan_code(name) is False


def test_trinet_benefit_elections_code_map_and_descriptive_col():
    """Golden case 05_blueprint: Plan Name='0033LC' + Plan Descr Long='BS-CA PPO 1000 S NTL'."""
    df = pd.DataFrame([
        ["Plan Type Descr Long", "Plan Name", "Plan Descr Long"],
        ["Medical", "0033LC", "BS-CA PPO 1000 S NTL"],
        ["Medical", "0033LA", "BS-CA PPO 1000 CA South"],
        ["Medical", "0024GI", "Aetna PPO 5000 Dallas"],
        ["Dental", "0065PG", "Aetna Dental 50"],
    ])
    doc = SimpleNamespace(tables=[SimpleNamespace(df=df)])
    cmap = build_plan_code_map([doc])
    assert cmap["0033LC"] == "BS-CA PPO 1000 S NTL"
    assert cmap["0033LA"] == "BS-CA PPO 1000 CA South"
    assert cmap["0024GI"] == "Aetna PPO 5000 Dallas"
    assert "0065PG" not in cmap  # Dental excluded

    idx = pick_descriptive_plan_column(df.iloc[0].tolist(), df.iloc[1:].values.tolist())
    assert idx == 2


def test_clean_current_plan_name_strips_successor_arrow_and_unicode_hyphens():
    """Golden cases 02_ecg_americas & 07_inspired_beauty."""
    assert clean_current_plan_name("NY PPO $1650 HSA → $1700 HSA") == "NY PPO $1650 HSA"
    assert clean_current_plan_name("AETNA EPO 0\u2011100 45\u201165 NE") == "AETNA EPO 0-100 45-65 NE"


def test_apply_plan_name_resolution_updates_census_and_invoices():
    df = pd.DataFrame([
        ["Plan Type Descr Long", "Plan Name", "Plan Descr Long"],
        ["Medical", "0033LC", "BS-CA PPO 1000 S NTL"],
    ])
    doc = SimpleNamespace(tables=[SimpleNamespace(df=df)])
    dep = SimpleNamespace(plan="0033LC")
    emp = SimpleNamespace(plan="0033LC", dependents=[dep])
    census = SimpleNamespace(employees=[emp])
    inv = SimpleNamespace(plan="0033LC", raw_plan="0033LC")

    apply_plan_name_resolution(census, [inv], [doc])
    assert emp.plan == "BS-CA PPO 1000 S NTL"
    assert dep.plan == "BS-CA PPO 1000 S NTL"
    assert inv.plan == "BS-CA PPO 1000 S NTL"
    assert inv.raw_plan == "BS-CA PPO 1000 S NTL"
    assert resolve_plan_name("0033LC", {"0033LC": "BS-CA PPO 1000 S NTL"}) == "BS-CA PPO 1000 S NTL"


def test_health_net_invoice_group_id_to_medical_product_mapping():
    """Golden Set 2 case s2_06_eye_physicians: GROUPID + MEDICAL PRODUCT in invoice PDF."""
    pdf_text = (
        "GROUPIDand NAME: BEX23AEYEPHYSICIANSOFLONGBEACH,AMEDICAL\n"
        "MEDICAL PRODUCT: SBGHMOWHOLECARE                         STATUS: ACTIVE\n"
        "GROUPIDand NAME: I9056AEYEPHYSICIANSOFLONGBEACH,AMEDICAL\n"
        "MEDICAL PRODUCT: SMALLBUSINESSPLANS-PPO                  STATUS: ACTIVE\n"
    )
    doc = SimpleNamespace(tables=[], text=pdf_text)
    cmap = build_plan_code_map([doc])
    assert cmap["BEX23A"] == "SBG HMO WHOLECARE (BEX23A)"
    assert cmap["I9056A"] == "SMALL BUSINESS PLANS-PPO (I9056A)"
    assert resolve_plan_name("BEX23A", cmap) == "SBG HMO WHOLECARE (BEX23A)"
