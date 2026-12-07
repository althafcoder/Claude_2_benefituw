"""Comprehensive tests for dynamic template alignment, workbook formatting, and Section 30.15 Delivery Gate."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import sys

import openpyxl
from openpyxl.styles import Border, Font
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import census_config as C  # noqa: E402
from comparator import run_comparison  # noqa: E402
from models import Census, Findings, InvoiceRecord, Person, Prospect, RenewalDoc  # noqa: E402
from workbook_auditor import run_saved_workbook_delivery_gate  # noqa: E402
from workbook_writer import save_marsh_workbook, save_rapt_workbook, save_sbu_workbook  # noqa: E402


def _build_sample_case():
    e1 = Person(
        "EE", "Alice", "Smith", gender="F", dob=date(1985, 1, 10), zip="02138-1234",
        coverage="ES", cobra="N", plan="Blue PPO 1000", premium=1450.50,
    )
    d1 = Person(
        "SP", "Sam", "Smith", gender="M", dob=date(1984, 5, 20), zip="02138",
        employee=e1,
    )
    e1.dependents = [d1]
    e2 = Person(
        "EE", "Bob", "Waived", gender="M", dob=date(1980, 3, 5), zip="33150",
        coverage="WO", cobra="N",
    )
    e3 = Person(
        "EE", "Carol", "Waiting", gender="F", dob=date(1992, 6, 15), zip="33150",
        coverage="WP", cobra="N", plan="Blue PPO 1000",
    )
    e4 = Person(
        "EE", "Dan", "NotElig", gender="M", dob=date(1990, 7, 1), zip="33150",
        coverage="NE", cobra="N",
    )
    e5 = Person(
        "EE", "Eve", "Refused", gender="F", dob=date(1991, 8, 2), zip="33150",
        coverage="RC", cobra="N",
    )
    e6 = Person(
        "EE", "Frank", "Unbilled", gender="M", dob=date(1988, 9, 12), zip="33150",
        coverage="EE", cobra="N", plan="Blue PPO 1000",
    )
    e6.note("Minor awareness note", red=False)
    e6.note("Critical discrepancy note", red=True)

    census = Census(people=[e1, d1, e2, e3, e4, e5, e6])
    invs = [
        InvoiceRecord(
            raw_name="Smith, Alice", first="Alice", last="Smith",
            plan="INV_PPO_1000", raw_plan="INV_PPO_1000", tier="ES",
            status="Active", premium=1450.50, sub_id="0012345",
        ),
        InvoiceRecord(
            raw_name="Ghost, InvoiceOnly", first="InvoiceOnly", last="Ghost",
            plan="INV_PPO_1000", raw_plan="INV_PPO_1000", tier="EE",
            status="Active", premium=680.00, sub_id="0099999",
        ),
    ]
    F = Findings(selected_invoice="Invoice_Oct2026.pdf", invoice_period="10/01/2026 - 10/31/2026")
    results = run_comparison(census, invs, renewal=None, meta={}, F=F, have_invoice=True, renewal_required=False)
    prospect = Prospect(
        company="Dynamic Test Corp",
        address="100 Main Street",
        city_state_zip="Miami, FL 33150-9999",
        state="FL",
        effective_date=date(2027, 1, 1),
        sic="7382",
        sales_person="Jane Broker",
        referral="OneDigital",
        current_carrier="Florida Blue",
        peo_name="TriNet",
        is_peo=True,
    )
    audit = {"src_employees": 6, "out_employees": 6, "src_dependents": 1, "out_dependents": 1, "missing_employees": 0}
    return census, prospect, results, F, audit


def test_dynamic_template_layout_resolver_matches_approved_templates():
    for kind, path, exp_sheets, exp_hdr, exp_data in (
        ("RAPT", C.RAPT_TEMPLATE_PATH, C.RAPT_EXPECTED_SHEETS, 20, 21),
        ("MARSH", C.MARSH_TEMPLATE_PATH, C.MARSH_EXPECTED_SHEETS, 12, 14),
        ("SBU", C.SBU_TEMPLATE_PATH, C.SBU_EXPECTED_SHEETS, 3, 5),
    ):
        wb = openpyxl.load_workbook(path)
        assert tuple(wb.sheetnames) == exp_sheets
        layout = C.resolve_template_layout(wb, kind)
        assert layout["header_row"] == exp_hdr
        assert layout["first_data_row"] == exp_data
        wb.close()


def test_rapt_workbook_passes_delivery_gate_and_preserves_instruction_row_over_72_rows(tmp_path: Path):
    census, prospect, results, F, audit = _build_sample_case()
    out_rapt = tmp_path / "RAPT_Dynamic.xlsx"
    save_rapt_workbook(C.RAPT_TEMPLATE_PATH, out_rapt, census, prospect, results, F, audit)

    ok, findings = run_saved_workbook_delivery_gate(out_rapt, expected_template_kind="RAPT")
    assert ok is True, f"RAPT delivery gate failed: {[(f.code, f.summary) for f in findings]}"

    # Verify invoice-only employee was NOT appended to Census Sheet, but IS in Summary Sheet Section 6
    wb = openpyxl.load_workbook(out_rapt)
    ws = wb[C.RAPT_CENSUS_SHEET]
    assert ws["C4"].value == "Dynamic Test Corp"
    assert ws["H14"].value == "Jane Broker"
    names_on_census = [str(ws.cell(r, 3).value or "") for r in range(21, 35)]
    assert "Ghost" not in names_on_census

    ws_sum = wb[C.RAPT_SUMMARY_SHEET]
    assert ws_sum["B6"].value == 6   # Total Employees
    assert ws_sum["B9"].value == 2   # Enrolled (Alice + Frank)
    assert ws_sum["B10"].value == 4  # Other Not Enrolled (WP+WO+NE+RC)
    assert ws_sum["B11"].value == 1  # WP
    assert ws_sum["B12"].value == 1  # WO
    assert ws_sum["B13"].value == 1  # NE
    assert ws_sum["B14"].value == 1  # RC
    assert ws_sum["B16"].value == 1  # WP with plan
    assert ws_sum["B17"].value == 0  # WP missing plan
    assert ws_sum["B21"].value == 3  # Lives Covered (2 enrolled + 1 spouse)
    disc_texts = [(ws_sum.cell(r, 1).value, ws_sum.cell(r, 2).value) for r in range(24, ws_sum.max_row + 1)]
    assert any(t == "Invoice Employee Not Found In Census" and "Ghost" in str(w) for t, w in disc_texts)
    wb.close()

    # Capacity > 72 rows: build 80 employees and confirm Row 93 instruction row shifts cleanly intact
    big_people = [
        Person("EE", f"Emp{i}", f"User{i}", gender="M" if i % 2 else "F", dob=date(1985, 1, 1),
               zip="33150", coverage="EE", cobra="N", plan="Blue PPO 1000")
        for i in range(1, 81)
    ]
    big_census = Census(people=big_people)
    big_out = tmp_path / "RAPT_Large80.xlsx"
    save_rapt_workbook(
        C.RAPT_TEMPLATE_PATH, big_out, big_census, prospect, {}, Findings(),
        {"src_employees": 80, "out_employees": 80, "src_dependents": 0, "out_dependents": 0, "missing_employees": 0},
    )
    ok_big, f_big = run_saved_workbook_delivery_gate(big_out, expected_template_kind="RAPT")
    assert ok_big is True, f"Large RAPT (>72 rows) failed gate: {[(f.code, f.summary) for f in f_big]}"


def test_marsh_and_sbu_pass_delivery_gate_with_exact_sbu_gender_and_waiver_rules(tmp_path: Path):
    census, prospect, results, F, audit = _build_sample_case()
    prospect.state = "NC"
    prospect.city_state_zip = "Charlotte, NC 28277-4444"
    prospect.current_carrier = "BCBSNC"

    out_marsh = tmp_path / "Marsh_Dynamic.xlsx"
    out_sbu = tmp_path / "SBU_Dynamic.xlsx"
    save_marsh_workbook(C.MARSH_TEMPLATE_PATH, out_marsh, census, prospect, results, F, audit)
    save_sbu_workbook(C.SBU_TEMPLATE_PATH, out_sbu, census, prospect)

    ok, findings = run_saved_workbook_delivery_gate(out_marsh, expected_template_kind="MARSH", sbu_path=out_sbu)
    assert ok is True, f"Marsh+SBU delivery gate failed: {[(f.code, f.summary) for f in findings]}"

    # Verify Marsh Col K..U mapping, Col J General format, leading-zero Sub ID in Col U
    wb_m = openpyxl.load_workbook(out_marsh)
    ws_m = wb_m[C.MARSH_CENSUS_SHEET]
    assert ws_m["J14"].number_format == "General"
    assert ws_m["E14"].number_format == "mm/dd/yyyy"
    assert ws_m["U14"].value == "0012345"
    assert ws_m["U14"].number_format == "@"
    assert ws_m["F14"].value == "02138"  # leading zero preserved, +4 stripped
    wb_m.close()

    # Verify SBU gender = M/F, Waived = Y ONLY for WO, N for active/WP/NE/RC, blank for dependent
    wb_s = openpyxl.load_workbook(out_sbu)
    ws_s = wb_s[C.SBU_CENSUS_SHEET]
    rows_by_first = {
        ws_s.cell(r, 1).value: (ws_s.cell(r, 3).value, ws_s.cell(r, 5).value, ws_s.cell(r, 7).value, ws_s.cell(r, 9).value)
        for r in range(5, 12)
    }
    assert rows_by_first["Alice"] == ("Employee", "F", "N", None)
    assert rows_by_first["Sam"] == ("Spouse", "M", None, None)    # dependent Waived MUST be blank
    assert rows_by_first["Bob"] == ("Employee", "M", "Y", None)   # WO -> Y
    assert rows_by_first["Carol"] == ("Employee", "F", "N", None) # WP -> N (not Y!)
    assert rows_by_first["Dan"] == ("Employee", "M", "N", None)   # NE -> N (not Y!)
    assert rows_by_first["Eve"] == ("Employee", "F", "N", None)   # RC -> N (not Y!)
    assert wb_s[C.SBU_COMPANY_SHEET]["B14"].value == 6            # matches Marsh Summary Total Employees
    wb_s.close()


def test_delivery_gate_catches_injected_formatting_and_reconciliation_defects(tmp_path: Path):
    census, prospect, results, F, audit = _build_sample_case()
    out_marsh = tmp_path / "Marsh_Bad.xlsx"
    out_sbu = tmp_path / "SBU_Bad.xlsx"
    save_marsh_workbook(C.MARSH_TEMPLATE_PATH, out_marsh, census, prospect, results, F, audit)
    save_sbu_workbook(C.SBU_TEMPLATE_PATH, out_sbu, census, prospect)

    # Inject multiple Section 30.15 defects into the saved files on disk
    wb_m = openpyxl.load_workbook(out_marsh)
    ws_m = wb_m[C.MARSH_CENSUS_SHEET]
    ws_m["B14"].font = Font(name="Arial", sz=10, bold=True)  # bold data cell
    ws_m["C14"].border = Border()                            # unbordered data cell
    ws_m["J14"].number_format = "mm-dd-yy"                   # date format leaked onto plan
    wb_m.save(out_marsh)
    wb_m.close()

    wb_s = openpyxl.load_workbook(out_sbu)
    ws_s = wb_s[C.SBU_CENSUS_SHEET]
    ws_s["E5"].value = "Female"                              # invalid gender (must be F)
    ws_s["G6"].value = "N"                                   # dependent waived populated (must be blank)
    wb_s.save(out_sbu)
    wb_s.close()

    ok, findings = run_saved_workbook_delivery_gate(out_marsh, expected_template_kind="MARSH", sbu_path=out_sbu)
    assert ok is False
    codes = {f.code for f in findings}
    assert "BOLD_DATA_CELLS" in codes
    assert "UNBORDERED_CELLS" in codes
    assert "MARSH_PLAN_DATE_FORMAT" in codes
    assert "SBU_INVALID_GENDER" in codes
    assert "SBU_INVALID_WAIVED" in codes


def test_pipeline_withholds_workbook_when_delivery_gate_fails(tmp_path: Path, monkeypatch):
    """Verify run_pipeline prevents delivery (unlinks defective workbook & marks delivery_gate ERROR) when checks fail."""
    import pandas as pd
    import main as main_mod

    # Minimal valid FL census input
    in_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()

    df = pd.DataFrame([
        ["First Name", "Last Name", "Gender", "DOB", "Zip", "Relationship", "Coverage", "Plan"],
        ["Alice", "Smith", "F", "01/10/1985", "33150", "EE", "EE", "FL Blue PPO"],
    ])
    df.to_excel(in_dir / "Census.xlsx", index=False, header=False)
    (in_dir / "RFP.txt").write_text(
        "Company Name: Gate Block Test LLC\nAddress: 100 Main St, Miami, FL 33150\nProposed Effective Date: 01/01/2027\n",
        encoding="utf-8",
    )

    # Corrupt the saved workbook right after save_rapt_workbook to simulate a real formatting defect
    orig_save = main_mod.save_rapt_workbook

    def _corrupting_save(template, out, *args, **kwargs):
        p = orig_save(template, out, *args, **kwargs)
        wb = openpyxl.load_workbook(p)
        wb[C.RAPT_CENSUS_SHEET]["B21"].font = Font(name="Calibri", sz=11, bold=True)
        wb.save(p)
        wb.close()
        return p

    monkeypatch.setenv("CENSUS_DISABLE_WORKBOOK_AUDITOR", "1")
    monkeypatch.setattr(main_mod, "save_rapt_workbook", _corrupting_save)
    # Disable live LLM intake calls so test runs fast and deterministically offline
    monkeypatch.setattr(main_mod, "run_agent_intake_plan", lambda *a, **kw: None)
    monkeypatch.setattr(main_mod, "generate_submission_blueprint", lambda *a, **kw: None)

    res = main_mod.run_pipeline(in_dir, out_dir, enable_learning=False)
    assert res["delivery_gate"]["passed"] is False
    assert res["delivery_gate"]["status"] == "ERROR"
    assert res["output_file"] is None
    assert len(res["delivery_gate"]["withheld_files"]) == 1
    assert any("BOLD_DATA_CELLS" in e for e in res["delivery_gate"]["errors"])
    # Ensure defective .xlsx file is NOT left in output_dir for delivery
    assert list(out_dir.glob("*.xlsx")) == []


def test_coverage_code_in_relationship_preserves_employee_and_child_household(tmp_path: Path):
    """Regression test: when a source census puts a coverage tier code (e.g. 'EC') in the Relationship
    column on an employee row and leaves the child's Dependent-of-Row blank, both employee and child
    must be preserved (never silently attached to the prior EE-only employee and dropped as EXCLUDE_NON_MEDICAL)."""
    import pandas as pd
    from census_builder import build_census, refine_non_enrolled_statuses
    from readers import RawDoc, RawTable

    rows = [
        ["Data Row *", "First Name *", "Last Name *", "Gender *", "Date of Birth *",
         "Home Zip Code *", "Relationship to Employee *", "Dependent of Employee Row *", "Coverage *"],
        [1, "LEIGHTON", "DAIGLE", "M", "01/15/2002", "33983", "EE", "", "EE"],
        [2, "MARK", "THOMAS", "M", "04/09/1981", "33991", "EC", 3, "EC"],
        [3, "ASHTON", "THOMAS", "M", "11/16/2011", "33991", "CH", "", "EC"],
        [4, "CURTIS", "GOTTLIEB", "M", "12/10/1989", "33993", "EE", "", "EE"],
    ]
    doc = RawDoc(path=Path("DHR Medical Census.xlsx"), ext=".xlsx", tables=[RawTable("Sheet1", pd.DataFrame(rows))])
    census, _ = build_census([doc], effective_date=date(2027, 1, 1))
    refine_non_enrolled_statuses(census, effective_date=date(2027, 1, 1))

    emp_names = [f"{e.first} {e.last}" for e in census.canonical_census_employees]
    assert emp_names == ["LEIGHTON DAIGLE", "MARK THOMAS", "CURTIS GOTTLIEB"]
    assert len(census.dependents) == 1
    assert census.excluded_dependents == []

    ashton = census.dependents[0]
    mark = next(e for e in census.canonical_census_employees if e.first == "MARK")
    assert ashton.first == "ASHTON" and ashton.last == "THOMAS"
    assert ashton.role == "CH"
    assert ashton.employee is mark
    assert mark.coverage == "EC"

    # Save RAPT workbook and confirm Section 30.15 delivery gate passes with both Mark and Ashton present
    out_rapt = tmp_path / "RAPT_ThomasHousehold.xlsx"
    prospect = Prospect(company="Southwest Environmental", address="17530 Rockefeller Cir",
                        city_state_zip="Fort Myers, FL 33967", state="FL", effective_date=date(2027, 1, 1))
    audit = {"src_employees": 3, "out_employees": 3, "src_dependents": 1, "out_dependents": 1, "missing_employees": 0}
    save_rapt_workbook(C.RAPT_TEMPLATE_PATH, out_rapt, census, prospect, {}, Findings(), audit)

    ok, findings = run_saved_workbook_delivery_gate(out_rapt, expected_template_kind="RAPT")
    assert ok is True, f"RAPT gate failed: {[(f.code, f.summary) for f in findings]}"
    wb = openpyxl.load_workbook(out_rapt)
    ws = wb[C.RAPT_CENSUS_SHEET]
    assert ws.cell(22, 2).value == "MARK" and ws.cell(22, 7).value == "EE" and ws.cell(22, 9).value == "EC"
    assert ws.cell(23, 2).value == "ASHTON" and ws.cell(23, 7).value == "CH" and ws.cell(23, 8).value == 2
    assert wb[C.RAPT_SUMMARY_SHEET]["B6"].value == 3
    assert wb[C.RAPT_SUMMARY_SHEET]["B21"].value == 4
    wb.close()


def test_learning_engine_catches_and_repairs_falsely_excluded_coverage_code_employee():
    """Verify Learning Engine fails RULE_09_DEPENDENT_DISPOSITION & RULE_06_CENSUS_CONSERVATION when an
    adult with rel_raw='EC' is wrongly excluded as EXCLUDE_NON_MEDICAL, and RepairEngine restores the household."""
    from learning_engine.contracts import CheckStatus, RepairAction
    from learning_engine.repair import RepairEngine
    from learning_engine.validator import UnderwritingValidator
    from router import RoutingDecision

    e1 = Person("EE", "LEIGHTON", "DAIGLE", gender="M", dob=date(2002, 1, 15), zip="33983",
                coverage="EE", record_id="rec_0001", disposition="INCLUDE_ACTIVE_MEDICAL")
    mark = Person("CH", "MARK", "THOMAS", gender="M", dob=date(1981, 4, 9), zip="33991",
                  coverage="EC", rel_raw="EC", record_id="rec_0002", subscriber_id="rec_0001",
                  disposition="EXCLUDE_NON_MEDICAL",
                  coverage_associations=[{"is_medical": True, "tier": "EC"}])
    ashton = Person("CH", "ASHTON", "THOMAS", gender="M", dob=date(2011, 11, 16), zip="33991",
                    coverage="EC", rel_raw="CH", record_id="rec_0003", subscriber_id="rec_0001",
                    disposition="EXCLUDE_NON_MEDICAL",
                    coverage_associations=[{"is_medical": True, "tier": "EC"}])
    census = Census(people=[e1], raw_employee_rows=1, raw_dependent_rows=2, excluded_dependents=[mark, ashton])

    validator = UnderwritingValidator(instruction_hash="test_hash")
    prospect = Prospect(company="Southwest Environmental", state="FL")
    routing = RoutingDecision(carrier=C.CARRIER_FLORIDA_BLUE, state="FL", is_florida=True)
    report = validator.validate_full_pipeline(
        prospect=prospect, routing=routing, census=census, selected_invoices=[],
        renewal=None, ren_required=False, claims_required=False,
        findings=Findings(), results={}, roles={"ghq": [object()]},
    )

    r09 = next(c for c in report.checks if c.rule_id == "RULE_09_DEPENDENT_DISPOSITION")
    r06 = next(c for c in report.checks if c.rule_id == "RULE_06_CENSUS_CONSERVATION")
    assert r09.status == CheckStatus.FAIL
    assert r06.status == CheckStatus.FAIL

    # RepairEngine must restore Mark Thomas as EE and rescue Ashton Thomas as his linked CH dependent
    engine = RepairEngine()
    working_state = {"census": census, "findings": Findings(), "results": {}}
    patches = engine.propose_patches(report, working_state)
    assert any(p.action == RepairAction.REPAIR_LINKAGE_OR_NORMALIZATION for p in patches)
    for p in patches:
        engine.execute_patch(p, working_state)

    assert len(census.canonical_census_employees) == 2
    assert any(e.first == "MARK" and e.role == "EE" and e.coverage == "EC" for e in census.canonical_census_employees)
    assert len(census.dependents) == 1
    assert census.dependents[0].first == "ASHTON" and census.dependents[0].employee.first == "MARK"
    assert census.excluded_dependents == []


def test_blueprint_prose_relationship_value_map_preserves_employee_and_passes_delivery_gate(tmp_path: Path):
    """Regression test: if an Intake Blueprint value_map attaches parenthetical commentary mentioning
    'child' or 'dependent' to an 'Employee' meaning, std_relationship and validate_blueprint_dict
    must resolve it cleanly to 'EE'/'Employee' so the employee & child are never left unassigned
    (which previously triggered INVALID_RAPT_DEP_LINK and withheld the workbook)."""
    import pandas as pd
    from census_builder import build_census, refine_non_enrolled_statuses
    from readers import RawDoc, RawTable
    from submission_blueprint import validate_blueprint_dict
    from utils import std_relationship

    prose = "Employee (anomaly: Data Row 2 has relationship coded 'EC' and Dependent-of-Employee Row = 3, which points to his child; this is treated as the employee row)"
    assert std_relationship(prose) == "EE"
    assert std_relationship("Spouse (covered under employee plan)") == "SP"
    assert std_relationship("Child - dependent of row 2") == "CH"

    rows = [
        ["Data Row *", "First Name *", "Last Name *", "Gender *", "Date of Birth *",
         "Home Zip Code *", "Relationship to Employee *", "Dependent of Employee Row *", "Coverage *"],
        [1, "LEIGHTON", "DAIGLE", "M", "01/15/2002", "33983", "EE", "", "EE"],
        [2, "MARK", "THOMAS", "M", "04/09/1981", "33991", "EC", 3, "EC"],
        [3, "ASHTON", "THOMAS", "M", "11/16/2011", "33991", "CH", "", "EC"],
    ]
    doc = RawDoc(path=Path("DHR Medical Census.xlsx"), ext=".xlsx", tables=[RawTable("Sheet1", pd.DataFrame(rows))])

    raw_bp = {
        "documents": [{"file_name": "DHR Medical Census.xlsx", "role": "census"}],
        "prospect": {"company": "Southwest Environmental", "state": "FL"},
        "census_schemas": [{
            "file_name": "DHR Medical Census.xlsx",
            "sheet_name": "Sheet1",
            "header_row": 0,
            "is_census_table": True,
            "column_mappings": [
                {"field": "row_no", "column_index": 0},
                {"field": "first", "column_index": 1},
                {"field": "last", "column_index": 2},
                {"field": "gender", "column_index": 3},
                {"field": "dob", "column_index": 4},
                {"field": "zip", "column_index": 5},
                {"field": "relationship", "column_index": 6},
                {"field": "dep_of", "column_index": 7},
                {"field": "coverage", "column_index": 8},
            ],
            "value_maps": [{
                "field": "relationship",
                "mappings": [
                    {"raw_code": "EE", "meaning": "Employee"},
                    {"raw_code": "EC", "meaning": prose},
                    {"raw_code": "CH", "meaning": "Child"},
                ],
            }],
        }],
        "email_facts": [],
        "plan_links": [],
        "invoice_control_totals": [],
    }
    bp = validate_blueprint_dict(raw_bp, docs=[doc])
    assert bp.census_schemas[0].value_maps["relationship"]["ec"] == "Employee"

    census, _ = build_census([doc], effective_date=date(2027, 1, 1), blueprint=bp)
    refine_non_enrolled_statuses(census, effective_date=date(2027, 1, 1))

    assert [f"{e.first} {e.last}" for e in census.canonical_census_employees] == ["LEIGHTON DAIGLE", "MARK THOMAS"]
    assert len(census.dependents) == 1
    assert census.unassigned_dependents == []
    assert census.excluded_dependents == []
    assert census.dependents[0].first == "ASHTON"
    assert census.dependents[0].employee.first == "MARK"

    out_rapt = tmp_path / "RAPT_BlueprintProse.xlsx"
    prospect = Prospect(company="Southwest Environmental", address="17530 Rockefeller Cir",
                        city_state_zip="Fort Myers, FL 33967", state="FL", effective_date=date(2027, 1, 1))
    audit = {"src_employees": 2, "out_employees": 2, "src_dependents": 1, "out_dependents": 1, "missing_employees": 0}
    save_rapt_workbook(C.RAPT_TEMPLATE_PATH, out_rapt, census, prospect, {}, Findings(), audit)

    ok, findings = run_saved_workbook_delivery_gate(out_rapt, expected_template_kind="RAPT")
    assert ok is True, f"RAPT delivery gate unexpectedly failed: {[(f.code, f.summary) for f in findings]}"


def test_learning_engine_repairs_unassigned_dependent_with_employee_prose_rel_raw():
    """Verify Learning Engine detects and repairs an employee trapped in unassigned_dependents
    because of prose rel_raw (alongside their matching same-surname/same-ZIP child)."""
    from learning_engine.contracts import CheckStatus, RepairAction
    from learning_engine.repair import RepairEngine
    from learning_engine.validator import UnderwritingValidator
    from router import RoutingDecision

    e1 = Person("EE", "LEIGHTON", "DAIGLE", gender="M", dob=date(2002, 1, 15), zip="33983",
                coverage="EE", record_id="rec_0001", disposition="INCLUDE_ACTIVE_MEDICAL")
    mark = Person("CH", "MARK", "THOMAS", gender="M", dob=date(1981, 4, 9), zip="33991",
                  coverage="EC", rel_raw="Employee (anomaly: points to child)", record_id="rec_0002",
                  disposition="UNRESOLVED")
    ashton = Person("CH", "ASHTON", "THOMAS", gender="M", dob=date(2011, 11, 16), zip="33991",
                    coverage="EC", rel_raw="CH", record_id="rec_0003", disposition="UNRESOLVED")
    census = Census(people=[e1], raw_employee_rows=1, raw_dependent_rows=2, unassigned_dependents=[mark, ashton])

    validator = UnderwritingValidator(instruction_hash="test_hash")
    prospect = Prospect(company="Southwest Environmental", state="FL")
    routing = RoutingDecision(carrier=C.CARRIER_FLORIDA_BLUE, state="FL", is_florida=True)
    report = validator.validate_full_pipeline(
        prospect=prospect, routing=routing, census=census, selected_invoices=[],
        renewal=None, ren_required=False, claims_required=False,
        findings=Findings(), results={}, roles={"ghq": [object()]},
    )

    r09 = next(c for c in report.checks if c.rule_id == "RULE_09_DEPENDENT_DISPOSITION")
    r06 = next(c for c in report.checks if c.rule_id == "RULE_06_CENSUS_CONSERVATION")
    assert r09.status == CheckStatus.FAIL
    assert r06.status == CheckStatus.FAIL

    engine = RepairEngine()
    working_state = {"census": census, "findings": Findings(), "results": {}}
    patches = engine.propose_patches(report, working_state)
    assert any(p.action == RepairAction.REPAIR_LINKAGE_OR_NORMALIZATION for p in patches)
    for p in patches:
        engine.execute_patch(p, working_state)

    assert len(census.canonical_census_employees) == 2
    assert any(e.first == "MARK" and e.role == "EE" and e.coverage == "EC" for e in census.canonical_census_employees)
    assert len(census.dependents) == 1
    assert census.dependents[0].first == "ASHTON" and census.dependents[0].employee.first == "MARK"
    assert census.unassigned_dependents == []


