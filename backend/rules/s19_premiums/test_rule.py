"""Unit & golden-case regression tests for Section 19 (Premiums) & Section 13 (Renewal)."""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s19_premiums import (
    detect_pay_frequency_multiplier,
    extract_contribution_deduction_premium,
    is_current_year_renewal_over_90_days,
    is_salary_rate_column,
    parse_side_by_side_renewal_workbook,
)


def test_blueprint_monthly_rate_salary_column_rejected():
    """Golden case 05_blueprint: Monthly Rate beside Hourly Rate & Annual Rate is SALARY, not premium."""
    headers = ["FLSA Status", "Hourly Rate", "Monthly Rate", "Annual Rate", "Cmpy Contribution -NonTaxable"]
    assert is_salary_rate_column(2, headers, [12849.80, 8333.33, 10000.00]) is True
    # Standalone Monthly Rate with normal medical premium values is NOT salary
    assert is_salary_rate_column(1, ["Plan Name", "Monthly Rate", "Tier"], [718.61, 691.38, 1200.00]) is False


def test_blueprint_biweekly_contribution_converts_to_exact_monthly_premium():
    """Golden case 05_blueprint: Biweekly ER contrib 996.00 -> 2158.00/mo; 1479.00 -> 3204.50/mo."""
    headers = [
        "Employee Name",
        "Cmpy Contribution -NonTaxable",
        "Company Contribution Taxable",
        "Employee PostTax Deduction",
        "Employee PreTax Deduction",
    ]
    pay_df = pd.DataFrame([
        ["Employee Name", "Pay Frequency Descr Long"],
        ["Johnson,Anna L", "Biweekly"],
        ["Cang,Apriyanti", "Biweekly"],
    ])
    mult = detect_pay_frequency_multiplier([SimpleNamespace(tables=[SimpleNamespace(df=pay_df)])])
    assert abs(mult - 26.0 / 12.0) < 1e-6

    anna_prem = extract_contribution_deduction_premium(["Anna Johnson", 996.0, 0.0, 0.0, 0.0], headers, mult)
    apri_prem = extract_contribution_deduction_premium(["Apriyanti Cang", 1479.0, 0.0, 0.0, 0.0], headers, mult)
    assert anna_prem == 2158.00
    assert apri_prem == 3204.50

    # Employee-contribution-only table (no ER contribution col, like NSB Pub / Buffalo CSV) must return None!
    assert extract_contribution_deduction_premium(
        ["Dylan Adams", 56.13], ["Employee Name", "Employee Contribution"], 1.0
    ) is None
    assert extract_contribution_deduction_premium(
        ["Amy Biber", 160.72], ["Employee Name", "Suppl Life EE Per Deduction"], 1.0
    ) is None


def test_inspired_beauty_horizontal_cost_analysis_renewal_parser():
    """Golden case 07_inspired_beauty: 2026 CURRENT | 2027 RENEWAL side-by-side Cost Analysis."""
    rows = [
        [None] * 18,
        [None, "2026", None, None, None, "CURRENT", None, None, None, None, None, "2027", None, None, None, "RENEWAL", None, None],
        [None, None, None, None, "Current Participation", "Current Monthly Premium", "EE", None, "ER", None, None, None, None, None, "Proposed Participation", "Renewal Monthly Premium", "EE", None],
        [None, "AETNA EPO 2000-80 NE (ENYC20)", None, None, "# Active", "Monthly Prem", "%", "$", "%", "$", None, "AETNA EPO 2000-80 NE (ENYC20)", None, None, "# Active", "Monthly Prem", "%", "$"],
        [None, None, "Employee Only", None, 10, 910.79, 0.09, 81.97, 0.91, 828.82, None, None, "Employee Only", None, 10, 1151.53, 0.09, 103.64],
        [None, None, "Employee & Child(ren)", None, 1, 1821.57, 0.09, 163.95, 0.91, 1657.62, None, None, "Employee & Child(ren)", None, 1, 2304.01, 0.09, 207.36],
        [None, None, "Employee & Family", None, 1, 2823.68, 0.09, 254.14, 0.91, 2569.54, None, None, "Employee & Family", None, 1, 3570.87, 0.09, 321.38],
        [None, "AETNA EPO 0-100 45/65 NE (EP)", None, None, "# Active", "Monthly Prem", "%", "$", "%", "$", None, "AETNA EPO 0-100 45/65 NE (EP)", None, None, "# Active", "Monthly Prem", "%", "$"],
        [None, None, "Employee Only", None, 9, 1124.99, 0.22, 247.50, 0.78, 877.49, None, None, "Employee Only", None, 9, 1423.21, 0.22, 313.11],
        [None, None, "Employee & Spouse", None, 3, 2474.98, 0.22, 544.50, 0.78, 1930.48, None, None, "Employee & Spouse", None, 3, 3272.51, 0.22, 719.95],
    ]
    doc = SimpleNamespace(tables=[
        SimpleNamespace(name="Class 1-Staff", df=pd.DataFrame(rows)),
        SimpleNamespace(name="Medical Rates (2020)", df=pd.DataFrame(rows)),  # must be skipped!
    ])
    parsed = parse_side_by_side_renewal_workbook(doc)
    rr = parsed["renewal_rates"]
    assert rr[("AETNA EPO 2000-80 NE", "EE")] == 1151.53
    assert rr[("AETNA EPO 2000-80 NE", "EC")] == 2304.01
    assert rr[("AETNA EPO 2000-80 NE", "FAM")] == 3570.87
    assert rr[("AETNA EPO 0-100 45-65 NE", "EE")] == 1423.21
    assert rr[("AETNA EPO 0-100 45-65 NE", "ES")] == 3272.51
    assert parsed["effective"] == dt.date(2027, 1, 1)


def test_nsb_pub_alternating_multiplan_renewal_parser_and_90_day_guard():
    """Golden case 03_nsb_pub: alternating CURRENT PLAN | RENEWAL PLAN columns + 2027 Plan Date Range."""
    ws_df = pd.DataFrame([
        ["Client Name", "NSB Pub Enterprises LLC"],
        ["Plan Date Range", "01/01/2027 to 12/31/2027"],
    ])
    med_df = pd.DataFrame([
        [None, "CURRENT PLAN", None, "RENEWAL PLAN", None, "CURRENT PLAN", None, "RENEWAL PLAN", None],
        ["RATES", "BlueCare 132/133", None, "BlueCare 132/133", None, "BlueCare 47", None, "BlueCare 47", None],
        ["Employee ", 1, 424.76, 1, 466.57, 3, 585.34, 3, 642.97],
        ["EE + Spouse", 0, 1001.22, 0, 1099.78, 0, 1287.74, 0, 1414.53],
        ["EE + Child(ren)", 0, 887.44, 0, 974.82, 0, 1141.42, 0, 1253.80],
        ["Family", 0, 1410.79, 0, 1549.71, 1, 1814.56, 1, 1993.21],
    ])
    doc = SimpleNamespace(tables=[
        SimpleNamespace(name="WORKSHEET", df=ws_df),
        SimpleNamespace(name="Medical - Carrier 1", df=med_df),
    ])
    parsed = parse_side_by_side_renewal_workbook(doc)
    rr = parsed["renewal_rates"]
    assert rr[("BlueCare 132/133", "EE")] == 466.57
    assert rr[("BlueCare 47", "EE")] == 642.97
    assert rr[("Blue Care 47", "FAM")] == 1993.21
    assert parsed["effective"] == dt.date(2027, 1, 1)
    assert parsed["termination"] == dt.date(2027, 12, 31)

    # Future renewal (2027-01-01 to 2027-12-31) compared against Nov 2026 invoice must NOT be skipped!
    assert is_current_year_renewal_over_90_days(
        dt.date(2027, 1, 1), dt.date(2027, 12, 31), dt.date(2026, 11, 30)
    ) is False
    # Current plan year (2026-06-01 to 2027-05-31) compared against Nov 2026 invoice IS > 90 days away!
    assert is_current_year_renewal_over_90_days(
        dt.date(2026, 6, 1), dt.date(2027, 5, 31), dt.date(2026, 11, 30)
    ) is True


def test_insperity_mar_allocation_report_parses_current_and_renewal():
    """Layout C (Insperity MAR): Current Monthly Alloc. + New Monthly Alloc."""
    mar_df = pd.DataFrame([
        ["MEDICAL ALLOCATION REPORT", "", "", "", "", "", ""],
        ["", "Current\nMonthly\nAlloc.", "Current\nEmployee\nContr.", "Current\nClient", "", "", "New\nMonthly\nAlloc."],
        ["500 Deductible", "", "", "", "", "", ""],
        ["Employee Only", 1036.06, 0, 1036.06, "", "Employee Only", 1180.05],
        ["Emp. + Spouse", 2168.56, 0, 2168.56, "", "Emp. + Spouse", 2471.30],
        ["Emp. + Child", 1959.77, 0, 1959.77, "", "Emp. + Child", 2233.46],
        ["Emp. + Family", 3201.33, 0, 3201.33, "", "Emp. + Family", 3647.96],
    ])
    doc = SimpleNamespace(tables=[SimpleNamespace(name="Sheet1", df=mar_df)])
    parsed = parse_side_by_side_renewal_workbook(doc)
    assert parsed["current_rates"][("500 Deductible", "EE")] == 1036.06
    assert parsed["current_rates"][("500 Deductible", "ES")] == 2168.56
    assert parsed["current_rates"][("500 Deductible", "EC")] == 1959.77
    assert parsed["current_rates"][("500 Deductible", "FAM")] == 3201.33
    assert parsed["renewal_rates"][("500 Deductible", "EE")] == 1180.05
    assert parsed["renewal_rates"][("500 Deductible", "FAM")] == 3647.96
