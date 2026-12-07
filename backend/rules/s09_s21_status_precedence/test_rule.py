"""Unit & golden-case regression tests for Section 9 & Section 21 deterministic rules."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s09_s21_status_precedence import (
    detect_explicit_non_enrollment,
    enforce_non_enrolled_workbook_fields,
    is_non_enrollment_plan_text,
    is_sbu_waived,
    resolve_blank_coverage_status,
    resolve_dependent_display_coverage,
    sync_dependent_coverage_tiers,
)


def test_nsb_pub_no_medical_enrollment_detects_wo():
    """Golden case 03_nsb_pub: Plan Type blank, Plan ID=None, Plan Description='No medical enrollment' -> WO."""
    code, reason = detect_explicit_non_enrollment(
        raw_plan="No medical enrollment",
        plan_desc="No medical enrollment",
        cov_raw="",
        raw_row={11: "None", 12: "No medical enrollment"},
        headers=[""] * 11 + ["Plan ID", "Plan Description"],
    )
    assert code == "WO"
    assert "No medical enrollment" in reason
    assert is_non_enrollment_plan_text("No medical enrollment") is True
    assert is_non_enrollment_plan_text("Florida Blue Master (1Q) Blue Care 71 HMO") is False


def test_active_tier_never_overridden_by_blank_or_none_plan():
    code, _ = detect_explicit_non_enrollment(
        raw_plan="None",
        cov_raw="EMPLOYEE + CHILD(REN)",
    )
    assert code == ""


def test_wp_ne_rc_explicit_detection():
    assert detect_explicit_non_enrollment(raw_plan="Waiting Period", cov_raw="")[0] == "WP"
    assert detect_explicit_non_enrollment(cov_raw="Not Eligible")[0] == "NE"
    assert detect_explicit_non_enrollment(cov_raw="Refused Coverage")[0] == "RC"
    assert detect_explicit_non_enrollment(raw_plan="Opted Out", cov_raw="")[0] == "WO"


def test_inspired_beauty_and_buffalo_blank_status_never_fabricates_wo():
    """Golden cases 07_inspired_beauty & 04_buffalo_society: blank coverage + no waiver + not billed stays blank."""
    status, reason = resolve_blank_coverage_status(
        current_coverage="",
        cov_raw="",
        has_waiver_evidence=False,
        explicit_non_enrolled="",
        is_wp=False,
        roster_authoritative=False,
        has_active_plan=False,
        is_billed_on_invoice=False,
        has_medical_roster=True,
        derived_active_tier="EE",
    )
    assert status == ""
    assert reason == "coverage_not_provided"


def test_plain_demographic_census_still_defaults_to_active_tier():
    status, reason = resolve_blank_coverage_status(
        current_coverage="",
        cov_raw="",
        has_medical_roster=False,
        derived_active_tier="ES",
    )
    assert status == "ES"
    assert reason == "demographic_census_default"


def test_buffalo_dependent_tier_sync_overwrites_stale_dependent_tier():
    """Golden case 04_buffalo_society: Amy Biber (ES) -> spouse Brett Collson must sync from stale EF -> ES."""
    sp = SimpleNamespace(coverage="EF", role="SP")
    emp = SimpleNamespace(coverage="ES", dependents=[sp])
    sync_dependent_coverage_tiers(emp)
    assert sp.coverage == "ES"

    ch = SimpleNamespace(coverage="EC", role="CH")
    emp2 = SimpleNamespace(coverage="EF", dependents=[ch])
    sync_dependent_coverage_tiers(emp2)
    assert ch.coverage == "EF"

    assert resolve_dependent_display_coverage("EF", "ES") == "ES"
    assert resolve_dependent_display_coverage("EC", "EF") == "EF"


def test_non_enrolled_workbook_invariants():
    # WO/NE/RC/blank: plan, current premium, renewal premium must all be None
    for code in ("WO", "NE", "RC", ""):
        p, cur, ren = enforce_non_enrolled_workbook_fields(
            coverage=code,
            plan="Florida Blue Master (1Q) Blue Care 71 HMO",
            premium=454.40,
            renewal_premium=1213.57,
        )
        assert (p, cur, ren) == (None, None, None)

    # WP with elected plan: keep plan & renewal, clear unsupported current premium (§21.1)
    p, cur, ren = enforce_non_enrolled_workbook_fields(
        coverage="WP",
        plan="Aetna EPO 2000",
        premium=600.0,
        renewal_premium=650.0,
    )
    assert (p, cur, ren) == ("Aetna EPO 2000", None, 650.0)

    # WP without elected plan: all None
    p, cur, ren = enforce_non_enrolled_workbook_fields(
        coverage="WP",
        plan="NA",
        premium=600.0,
        renewal_premium=650.0,
    )
    assert (p, cur, ren) == (None, None, None)


def test_sbu_waived_only_confirmed_wo():
    assert is_sbu_waived(SimpleNamespace(coverage="WO", waive_reason="")) is True
    assert is_sbu_waived(SimpleNamespace(coverage="", waive_reason="")) is False
    assert is_sbu_waived(SimpleNamespace(coverage="WP", waive_reason="")) is False
    assert is_sbu_waived(SimpleNamespace(coverage="NE", waive_reason="")) is False
    assert is_sbu_waived(SimpleNamespace(coverage="RC", waive_reason="")) is False
    assert is_sbu_waived(SimpleNamespace(coverage="EE", waive_reason="")) is False
    assert is_sbu_waived(SimpleNamespace(coverage="", waive_reason="Enrolled in non-medical benefits only (waived medical)")) is False
    assert is_sbu_waived(SimpleNamespace(coverage="", waive_reason="Waived - spouse coverage")) is True


def test_deduplicate_employees_by_name_dob_merges_sparse_cross_file_dups():
    from datetime import date
    from rules.s09_s21_status_precedence import deduplicate_employees_by_name_dob

    rich = SimpleNamespace(
        first="Kimberly", last="Adoptante", dob=date(1990, 4, 10), zip="01036",
        gender="F", coverage="EE", plan="EPO OA 1000", premium=None, cobra="N",
        hire_date=None, effective_date=None, salary=None, sub_id="U42561",
        job_title="", worker_category="", eligibility_class="", position_status="",
        waive_reason="", preferred_first="", middle_name="", raw_data={},
        dependents=[], is_duplicate=False,
    )
    sparse = SimpleNamespace(
        first="Kimberly A", last="Adoptante", dob=None, zip="",
        gender="F", coverage="", plan="", premium=None, cobra="",
        hire_date=date(2025, 10, 6), effective_date=None, salary=62400, sub_id="981992",
        job_title="", worker_category="", eligibility_class="", position_status="",
        waive_reason="", preferred_first="", middle_name="", raw_data={"email": "k@co.com"},
        dependents=[], is_duplicate=False,
    )
    emps = [sparse, rich]
    people = [sparse, rich]
    merged = deduplicate_employees_by_name_dob(emps, people)
    assert merged == 1
    assert len(emps) == 1
    assert emps[0] is rich
    assert emps[0].dob == date(1990, 4, 10)
    assert emps[0].salary == 62400
    assert emps[0].raw_data["email"] == "k@co.com"
    assert people == [rich]


def test_filter_absent_from_authoritative_ft_pt_roster_excludes_inactive_only():
    import pandas as pd
    from rules.s09_s21_status_precedence import filter_absent_from_authoritative_ft_pt_roster

    ft_rows = [["Employee Name", "Status"]] + [[f"Active{i}, User", "ACTIVE"] for i in range(6)]
    pt_rows = [["Employee Name", "Status"]] + [[f"Part{i}, User", "ACTIVE"] for i in range(6)]
    auth_doc = SimpleNamespace(
        name="Authoritative FT and PT Census.xlsx",
        ext=".xlsx",
        text="",
        tables=[
            SimpleNamespace(name="Active benefits eligible EE", df=pd.DataFrame(ft_rows)),
            SimpleNamespace(name="Active part time not Ben eligib", df=pd.DataFrame(pt_rows)),
        ],
    )
    all_rows = ft_rows + [["Croker, Doretha", "ACTIVE"], ["Billed, Inactive", "ACTIVE"]]
    all_doc = SimpleNamespace(
        name="Census All Employees.xlsx",
        ext=".xlsx",
        text="",
        tables=[SimpleNamespace(name="Consolidated", df=pd.DataFrame(all_rows))],
    )

    def _mk(first, last):
        return SimpleNamespace(
            first=first, last=last, display=f"{first} {last}",
            invoice_only=False, disposition="", eligibility_status="", dependents=[],
        )

    e_ft = [_mk("User", f"Active{i}") for i in range(6)]
    e_term = _mk("Doretha", "Croker")
    e_inv = _mk("Inactive", "Billed")
    e_email = _mk("New", "Hire")  # not in any secondary spreadsheet -> preserved
    census = SimpleNamespace(
        employees=e_ft + [e_term, e_inv, e_email],
        people=e_ft + [e_term, e_inv, e_email],
        excluded_employees=[],
    )
    inv_records = [SimpleNamespace(first="Inactive", last="Billed")]

    removed = filter_absent_from_authoritative_ft_pt_roster(census, [auth_doc, all_doc], inv_records)
    assert removed == ["Doretha Croker"]
    assert e_term not in census.employees
    assert e_term in census.excluded_employees
    assert e_inv in census.employees  # actively billed on invoice -> preserved
    assert e_email in census.employees  # not from secondary spreadsheet -> preserved


def test_sparse_pdf_and_legend_guards_block_fractured_schedule_a_rows():
    from datetime import date
    from rules.s09_s21_status_precedence import (
        is_non_person_legend_name,
        should_block_sparse_pdf_new_employee,
    )

    # Guard 2: legend / single-char garbage blocked from any source
    assert is_non_person_legend_name("y", "") is True
    assert is_non_person_legend_name("able Care Act", "") is True
    assert is_non_person_legend_name("Signifies", "Indemnity") is True
    assert is_non_person_legend_name("Elizabeth", "Allen") is False

    # Guard 1: secondary PDF row with blank DOB + blank Gender blocked when Excel census exists
    fractured = SimpleNamespace(first="IZABETH", last="", dob=None, gender="")
    bryson_s = SimpleNamespace(first="BRYSON", last="S", dob=None, gender="")
    assert should_block_sparse_pdf_new_employee(fractured, source_ext=".pdf", has_spreadsheet_employees=True) is True
    assert should_block_sparse_pdf_new_employee(bryson_s, source_ext=".pdf", has_spreadsheet_employees=True) is True

    # PDF-only census (no spreadsheet employees) is NOT blocked for valid names
    pdf_only_emp = SimpleNamespace(first="Elizabeth", last="Allen", dob=None, gender="")
    assert should_block_sparse_pdf_new_employee(pdf_only_emp, source_ext=".pdf", has_spreadsheet_employees=False) is False

    # Secondary PDF row WITH real DOB + Gender + full name is NOT blocked
    valid_pdf_emp = SimpleNamespace(first="Elizabeth", last="Allen", dob=date(1991, 1, 31), gender="F")
    assert should_block_sparse_pdf_new_employee(valid_pdf_emp, source_ext=".pdf", has_spreadsheet_employees=True) is False

    # Excel rows with real names are NOT blocked even if DOB/Gender missing
    excel_emp = SimpleNamespace(first="Elizabeth", last="Allen", dob=None, gender="")
    assert should_block_sparse_pdf_new_employee(excel_emp, source_ext=".xlsx", has_spreadsheet_employees=True) is False


def test_non_medical_fsa_guard_and_wide_dep_backfill():
    import pandas as pd
    from datetime import date
    from rules.s09_s21_status_precedence import (
        is_strict_non_medical_plan,
        reconcile_wide_dependents_and_non_medical_plans,
    )

    assert is_strict_non_medical_plan("Health FSA") is True
    assert is_strict_non_medical_plan("Commuter Benefits") is True
    assert is_strict_non_medical_plan("UHC Choice Plus PPO 500 (90%)") is False

    # Simulate Agent-Python-First having only Slot 1 spouse + leaking Health FSA + Seasonal worker
    sp = SimpleNamespace(first="Jason", last="Bjoralt", role="SP", dob=date(1981, 1, 21), zip="83687")
    emp_fam = SimpleNamespace(
        first="Meredith", last="Bjoralt", role="EE", coverage="FAM",
        plan="UHC Choice Plus PPO 500 (90%)", zip="83687", premium=3201.33,
        dependents=[sp], invoice_only=False, disposition="", eligibility_status="",
    )
    emp_fsa = SimpleNamespace(
        first="Robert", last="Cochran", role="EE", coverage="EE",
        plan="Health FSA", zip="20191", premium=100.0,
        dependents=[], invoice_only=False, disposition="", eligibility_status="",
    )
    emp_seas = SimpleNamespace(
        first="Connor", last="Tarbert", role="EE", coverage="",
        plan="", zip="80126", premium=None,
        dependents=[], invoice_only=False, disposition="", eligibility_status="",
    )
    census = SimpleNamespace(
        employees=[emp_fam, emp_fsa, emp_seas],
        people=[emp_fam, sp, emp_fsa, emp_seas],
        excluded_employees=[],
    )
    cen_df = pd.DataFrame([
        ["Employee Name", "Classification"],
        ["BJORALT, MEREDITH", "Full Time"],
        ["COCHRAN, ROBERT", "Full Time"],
        ["TARBERT, CONNOR", "Seasonal"],
    ])
    ber_df = pd.DataFrame([
        [
            "Employee Name", "Coverage Type", "Coverage Option", "Coverage Level",
            "Dependent Last Name", "Dependent First Name", "Dependent Gender", "Dependent Birth Date", "Relationship Desc",
            "Dependent Last Name", "Dependent First Name", "Dependent Gender", "Dependent Birth Date", "Relationship Desc",
        ],
        [
            "BJORALT, MEREDITH", "Choice Plus", "UHC Choice Plus PPO 500 (90%)", "Family",
            "BJORALT", "JASON", "MALE", "01/21/1981", "Spouse",
            "BJORALT", "NOAH", "MALE", "10/07/2010", "Child",
        ],
    ])
    docs = [
        SimpleNamespace(name="Employee Census.xlsx", ext=".xlsx", tables=[SimpleNamespace(name="Detail", df=cen_df)]),
        SimpleNamespace(name="Benefit Enrollment Report.xlsx", ext=".xlsx", tables=[SimpleNamespace(name="Detail", df=ber_df)]),
    ]
    invs = [
        SimpleNamespace(first="Meredith", last="Bjoralt", plan="UHC Choice Plus PPO 500 (90%)"),
        SimpleNamespace(first="Robert", last="Cochran", plan="Health FSA"),
    ]

    stats = reconcile_wide_dependents_and_non_medical_plans(census, docs, invs)
    assert stats["inv_non_med_removed"] == 1
    assert stats["non_med_cleared"] == 1
    assert stats["seasonal_excluded"] == 1
    assert stats["wide_deps_added"] == 1
    assert emp_fsa.plan == "" and emp_fsa.coverage == ""
    assert emp_seas not in census.employees
    assert len(emp_fam.dependents) == 2
    assert any(d.first.upper() == "NOAH" and d.role == "CH" for d in emp_fam.dependents)
