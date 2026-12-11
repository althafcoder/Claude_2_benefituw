"""Regression tests for PEO Renewal Health Employee Roster extraction, NO/NA/yes coverage
normalization, PT-excluded invoice-only guard (Section 9.1 / 16.5), and stacked GHQ tables."""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import census_config as C
from census_builder import _State, _standardise
from comparator import run_comparison
from models import Census, Findings, InvoiceRecord, Person, Prospect, RenewalDoc
from prospect import _is_garbage_val, _kv_pairs
from readers import RawDoc, RawTable
from renewal_parser import build_invoice_docs_from_renewal_rosters, parse_renewal, select_renewal
from workbook_writer import save_marsh_workbook


def _make_helpside_renewal_doc(name: str, rows: list[list[str]]) -> RawDoc:
    cols = [
        "Benefit 2027 Total 2026 Total\nFirst Name Last Name Coverage Level 2027 Plan\nGroup Monthly Premium Monthly Premium",
        "", "", "", "", "", "", "2027 Employee 2026 Employee\nMonthly Premium", "", "2026 Plan",
    ]
    df = pd.DataFrame([cols] + rows)
    return RawDoc(
        path=Path(name),
        ext=".pdf",
        text="2027 Renewal\nHealth Contribution Schedule: Next Renewal: 1/1/2028 Last Renewal: 1/1/2026\nHealth Employee Roster\n",
        tables=[RawTable(name="p9_t1", df=df)],
    )


def test_helpside_health_roster_parse_and_multi_entity_merge():
    d1 = _make_helpside_renewal_doc(
        "Canyon Vista Dental LLC.pdf",
        [
            ["Sylvia", "Friebe", "1", "Employee + Child", "Choice Plus Consumer 2000 †", "$1,171.12", "$761.47", "$554.74", "$469.29", "Health Select"],
            ["Ana", "Gutierrez Borquez", "1", "Employee", "Choice Plus Consumer 2000", "$616.38", "$292.18", "$0.00", "$0.00", "Health Essential"],
            ["Total", "", "", "", "", "$1,787.50", "$1,053.65", "", "", ""],
        ],
    )
    d2 = _make_helpside_renewal_doc(
        "Dr Support LLC.pdf",
        [
            ["Valerie", "Anderson", "1", "Employee", "Choice Plus Consumer 2000 †", "$616.38", "$486.98", "$0.00", "$194.80", "Health Select"],
        ],
    )

    r1 = parse_renewal(d1)
    r2 = parse_renewal(d2)
    assert r1.effective == dt.date(2027, 1, 1)
    assert r2.effective == dt.date(2027, 1, 1)
    assert len(r1.employee_rates) == 2
    assert len(r2.employee_rates) == 1

    merged, _ = select_renewal([r1, r2], dt.date(2026, 11, 30), dt.date(2026, 11, 1))
    assert merged is not None
    assert len(merged.employee_rates) == 3
    assert merged.employee_rates["sylviafriebe"]["renewal_premium"] == pytest.approx(1171.12)
    assert merged.employee_rates["valerieanderson"]["renewal_premium"] == pytest.approx(616.38)

    inv_docs = build_invoice_docs_from_renewal_rosters([r1, r2])
    assert len(inv_docs) == 2
    all_recs = [rec for doc in inv_docs for rec in doc.records]
    assert len(all_recs) == 3
    sylvia = next(r for r in all_recs if r.first == "Sylvia")
    assert sylvia.tier == "EC"
    assert sylvia.plan == "Health Select"
    assert sylvia.premium == pytest.approx(761.47)


def _make_emp(first: str, last: str, gender: str, dob: str, zip_code: str, coverage: str) -> Person:
    p = Person("EE", first, last, source="c.xlsx")
    _standardise(p, {"first": first, "last": last, "gender": gender, "dob": dob, "zip": zip_code, "coverage": coverage}, True, _State())
    return p


def test_coverage_no_na_yes_reconciliation_and_section_16_5_invoice_only(tmp_path):
    # 1. Coverage 'NO' -> WO without invalid code note
    p_no = _make_emp("Karisma", "Gonzalez", "F", "12/11/2005", "85345", "NO")
    assert p_no.coverage == "WO"
    assert not any("Invalid Coverage Code" in str(t) for t, _ in p_no.notes)

    # 2. Coverage 'NA' -> blank pre-comparison without red invalid code note, resolved to WO when unbilled
    p_na = _make_emp("Andrea", "Gerits", "F", "08/22/1974", "85298", "NA")
    assert p_na.coverage == ""
    assert not any("Invalid Coverage Code" in str(t) for t, _ in p_na.notes)

    # 3. Boolean 'YES' & 'yes not sure' adopt authoritative tier (EC) from matched roster
    p_yes = _make_emp("Sylvia", "Friebe", "F", "01/25/1977", "85610", "YES")
    p_yns = _make_emp("Mikaleen", "Mellor", "F", "06/09/1987", "84501", "yes not sure")

    # 4. PT excluded employee who still appears on roster must NOT become a false invoice-only discrepancy
    p_pt = Person("EE", "Jolie", "Takashima", gender="F", dob=dt.date(1970, 1, 13), zip="85296", coverage="EE", disposition="EXCLUDE_PART_TIME")

    census = Census(people=[p_no, p_na, p_yes, p_yns], excluded_employees=[p_pt])
    invs = [
        InvoiceRecord(first="Sylvia", last="Friebe", raw_name="Sylvia Friebe", tier="EC", plan="Health Select", premium=761.47, status="Active"),
        InvoiceRecord(first="Mikaleen", last="Mellor", raw_name="Mikaleen Mellor", tier="EC", plan="Health MedSave 7000", premium=827.93, status="Active"),
        InvoiceRecord(first="Jolie", last="Takashima", raw_name="Jolie Takashima", tier="EE", plan="Health Select", premium=486.98, status="Active"),
        InvoiceRecord(first="Ana", last="Gutierrez Borquez", raw_name="Ana Gutierrez Borquez", tier="EE", plan="Health Essential", premium=292.18, status="Active"),
        InvoiceRecord(first="Esmeralda", last="Medina", raw_name="MEDINA ESMERALDA GUADALUPE", tier="EE", plan="Health Essential", premium=292.18, status="Active"),
    ]
    ren = RenewalDoc(
        path="combined",
        effective=dt.date(2027, 1, 1),
        rates={("Health Select", "EC"): 1171.12, ("Health MedSave 7000", "EC"): 915.05, ("Health Essential", "EE"): 616.38},
        employee_rates={
            "sylviafriebe": {"renewal_premium": 1171.12},
            "mikaleenmellor": {"renewal_premium": 915.05},
            "anagutierrezborquez": {"renewal_premium": 616.38},
        },
    )

    F = Findings()
    results = run_comparison(census, invs, ren, meta={}, F=F, have_invoice=True, renewal_required=True)

    assert p_yes.coverage == "EC"
    assert p_yns.coverage == "EC"
    assert p_na.coverage == "WO"
    assert F.counters.get("tier_mismatch", 0) == 0
    assert F.counters["missing_census"] == 2  # Ana + Esmeralda ONLY (NOT Jolie PT)
    inv_only_names = sorted(p.display for p in census.people if p.invoice_only)
    assert inv_only_names == ["Ana Gutierrez Borquez", "Esmeralda Medina"]

    # Section 16.5: Marsh workbook Census tab has strictly 4 FT rows (NOT the 2 invoice-only rows),
    # while Summary Sheet Section 6 Discrepancy Summary lists BOTH invoice-only people.
    out_xlsx = tmp_path / "marsh.xlsx"
    audit = {"src_employees": 5, "out_employees": 4, "src_dependents": 0, "out_dependents": 0, "pt_excluded": 1, "missing_employees": 0}
    save_marsh_workbook(C.MARSH_TEMPLATE_PATH, out_xlsx, census, Prospect(company="Test Dental", state="AZ"), results, F, audit)

    wb = openpyxl.load_workbook(out_xlsx, data_only=True)
    ws_c = wb[C.MARSH_CENSUS_SHEET]
    census_names = [f"{ws_c.cell(r, 2).value} {ws_c.cell(r, 3).value}".strip() for r in range(14, ws_c.max_row + 1) if ws_c.cell(r, 2).value]
    assert len(census_names) == 4
    assert "Ana Gutierrez Borquez" not in census_names
    assert "Esmeralda Medina" not in census_names

    ws_s = wb[C.MARSH_SUMMARY_SHEET]
    sum_text = "\n".join(str(ws_s.cell(r, c).value or "") for r in range(1, ws_s.max_row + 1) for c in range(1, 8))
    assert "Ana Gutierrez Borquez" in sum_text
    assert "MEDINA ESMERALDA GUADALUPE" in sum_text or "Esmeralda Medina" in sum_text


def test_stacked_ghq_table_extracts_address_and_phone_without_label_leak():
    df = pd.DataFrame([
        ["Legal Name:", "", "Business Owner Name:", "", "Company Phone:", "Years In Business:"],
        ["APS AZ", "", "Blane and Stephanie", "", "602-485-1588", "since 2000"],
        ["Headquartered Address:", "", "", "Company Website:", "", ""],
        ["6200 S McClintock Dr #111 Tempe, AZ 85283", "", "", "www.tndentistryaz.com", "", ""],
        ["Medical Carrier:", "Dental / Vision Carrier:", "", "Workers Comp Carrier:", "", ""],
        ["?", "?", "", "?", "", ""],
    ])
    doc = RawDoc(path=Path("APS_GHQ.pdf"), ext=".pdf", text="", tables=[RawTable(name="p1_t1", df=df)])
    pairs = _kv_pairs(doc)
    assert pairs.get("companyphone") == "602-485-1588"
    assert pairs.get("headquarteredaddress") == "6200 S McClintock Dr #111 Tempe, AZ 85283"
    assert "medicalcarrier" not in pairs
    assert _is_garbage_val("Dental / Vision")
    assert _is_garbage_val("Years In")


def test_zero_indexed_example_row_above_seq_1_is_filtered():
    from census_builder import build_census, refine_non_enrolled_statuses

    rows = [
        ["", "Relationship", "First Name", "Last Name", "Gender", "DOB", "Home Zip Code", "Medical Coverage Type", "Current Medical Plan"],
        ["", "Example:", "", "", "", "", "", "", ""],
        ["", "Employee", "John", "Doe", "M", "02/15/1973", "32789", "FAM", "Plan ABC"],
        ["", "Spouse", "Jane", "Doe", "F", "08/28/1975", "", "", ""],
        ["0", "Child", "Johnny", "Doe", "M", "12/25/2011", "", "", ""],
        ["1", "Employee", "Brandon", "Graves", "M", "02/27/1981", "61802", "FAM", "PPO 30-2500 RX"],
        ["2", "Employee", "Lillian", "Grogean", "F", "07/23/1999", "43204", "EE", "PPO 30-2500 RX"],
        ["3", "Employee", "Thomas", "Weilbacher", "M", "10/27/1979", "44140", "FAM", "PPO 30-2500 RX"],
        ["4", "Employee", "Mimi", "Clark", "F", "01/28/1982", "95762", "Decline", ""],
    ]
    doc = RawDoc(path=Path("Legacy_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(rows))])
    census, _ = build_census([doc])
    names = [p.display for p in census.people]
    assert "Johnny Doe" not in names
    assert "John Doe" not in names
    assert "Jane Doe" not in names
    assert len(census.employees) == 4


def test_carrier_enrollment_detail_roster_isolates_medical_and_builds_invoice_doc():
    df = pd.DataFrame([
        ["Census Information"] + [""] * 15,
        ["County : OTTAWA   SIC : 8742   Number of Enrollees : 3"] + [""] * 15,
        ["Census", "", "", "", "", "", "Medical and Drug", "", "", "Dental", "", "", "Vision", "", "", "Total"],
        ["emaN\neeyolpmE", "xeS", "egA", "esuopS", "speD", "deM", "epyt", "tnerruC", "weN", "epyt", "tnerruC", "weN", "epyt", "tnerruC", "weN", "latot"],
        ["GRAVES, BRANDON", "M", "45", "46", "4", "", "FCN", "$1,693.65", "$1,909.68", "FCN", "$145.50", "$152.76", "FCN", "$25.52", "$29.07", "$1,864.67"],
        ["GROGEAN, LILLIAN", "F", "27", "", "0", "", "S", "$564.55", "$636.56", "S", "$41.69", "$43.77", "S", "$8.10", "$9.23", "$614.34"],
        ["WEILBACHER, THOMAS", "M", "47", "43", "1", "", "FCN", "$1,693.65", "$1,909.68", "FCN", "$145.50", "$152.76", "FCN", "$25.52", "$29.07", "$1,864.67"],
        ["Total Funding Amount", "", "", "", "", "", "", "$3,951.85", "$4,455.92", "", "$332.69", "$349.29", "", "$59.14", "$67.37", "$4,343.68"],
    ])
    doc = RawDoc(
        path=Path("Legacy Renewal.pdf"),
        ext=".pdf",
        text=(
            "EMPLOYEE ENROLLMENT DETAIL AND FUNDING RATES\n"
            "Renewal Date : 02/01/2027\n"
            "Select an Alternate Plan option for PPO 30-2500 RX.\n"
            "Contract Type(s)\nFCN - Family\nS - Employee\n"
        ),
        tables=[RawTable(name="p10_t1", df=df)],
    )
    rd = parse_renewal(doc)
    assert rd.effective == dt.date(2027, 2, 1)
    assert len(rd.employee_rates) == 3
    assert rd.employee_rates["brandongraves"]["tier"] == "FAM"
    assert rd.employee_rates["brandongraves"]["current_premium"] == pytest.approx(1693.65)
    assert rd.employee_rates["brandongraves"]["renewal_premium"] == pytest.approx(1909.68)
    assert rd.employee_rates["lilliangrogean"]["tier"] == "EE"
    assert rd.employee_rates["lilliangrogean"]["current_premium"] == pytest.approx(564.55)

    inv_docs = build_invoice_docs_from_renewal_rosters([rd])
    assert len(inv_docs) == 1
    assert len(inv_docs[0].records) == 3
    assert {r.plan for r in inv_docs[0].records} == {"PPO 30-2500 RX"}


def test_prose_banners_totals_footer_superseded_draft_and_no_fabricated_ne():
    from census_builder import build_census, refine_non_enrolled_statuses, refine_non_enrolled_statuses

    hdr = ["#", "Last Name", "First Name", "Relationship", "Gender", "DOB", "ZIP", "Medical Coverage"]
    draft_rows = [
        hdr,
        ["1", "Trepel", "Daniel", "Employee", "M", "08/29/1994", "33140", "EE"],
        ["2", "Eisenacher", "Mark", "Employee", "M", "07/26/1983", "33140", "Waived"],
        ["", "— Active W-2 employees NOT on current UHC plan (added from ADP list) —", "", "", "", "", "", ""],
        ["3", "Bennett", "William J", "Employee", "", "", "", ""],
        ["4", "Shamsey", "Samuel", "Employee", "", "", "", ""],
        ["5", "Torres", "Chloe", "Employee", "", "", "", ""],
        ["", "Totals", "", "", "", "", "", ""],
        ["", "Active W-2 employees: 30 | Dependents: 11 | Total members: 41", "", "", "", "", "", ""],
        ["", "How to complete this census", "", "", "", "", "", ""],
        ["", "Sources: UHC renewal (11/03/2026) for the 23 enrolled; ADP active list.", "", "", "", "", "", ""],
    ]
    final_rows = [
        hdr,
        ["1", "Trepel", "Daniel", "Employee", "M", "08/29/1994", "33140", "EE"],
        ["2", "Eisenacher", "Mark", "Employee", "M", "07/26/1983", "33140", "Waived"],
        ["3", "Bennett", "William J", "Employee", "M", "07/05/1979", "29115", ""],
        ["4", "Arce", "Chloe", "Employee", "F", "06/01/1994", "33186", ""],
    ]
    compiled_rows = [
        ["Last Name", "First Name", "Relationship", "Gender", "DOB", "Medical", "Plan"],
        ["Trepel", "Daniel", "Employee", "M", "08/29/1994", "EE", "EP9Z"],
        ["Ficken", "Anna Maria", "Employee", "F", "11/09/1987", "EE", "EP9Z"],
    ]

    d_draft = RawDoc(path=Path("LoanBud_Census_30_for_Quoting.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(draft_rows))])
    d_final = RawDoc(path=Path("LoanBud_Census_for_Quoting_FINAL.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(final_rows))])
    d_comp = RawDoc(path=Path("Loanbud_Inc_Compiled_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(compiled_rows))])

    census, _ = build_census([d_draft, d_final, d_comp])
    refine_non_enrolled_statuses(census)

    emp_names = sorted(e.display for e in census.employees)
    assert emp_names == ["Anna Maria Ficken", "Chloe Arce", "Daniel Trepel", "Mark Eisenacher", "William J Bennett"]
    # Blank-coverage employees from FINAL must stay blank (Coverage Not Determined), NOT fabricated as NE
    by_name = {e.display: e for e in census.employees}
    assert by_name["William J Bennett"].coverage == ""
    assert by_name["Chloe Arce"].coverage == ""
    assert by_name["Mark Eisenacher"].coverage == "WO"
    assert by_name["Anna Maria Ficken"].coverage == "EE"
    # Trailing notes preserved in census_notes, not as employees
    assert any("Active W-2 employees: 30" in n for n in census.census_notes)


def test_detail_bill_multi_entity_hq_routing_pt30_and_inferred_dependents():
    """Verify generic fixes for:
    1. Masked-SSN carrier Detail Bill parsing (skipping DENTAL-G, preserving distinct single-initial surnames),
    2. Multi-entity same-month invoice selection (12/01-12/31 vs 12/01-01/01),
    3. GHQ 'City, State and Zip Code:City, TX 75201' routing,
    4. PT30 / P-Part Time exclusion, mis-tagged adult EE promotion, cross-file child linking,
       and unbilled/SINGLE-tier dependent handling + apostrophe-stripped abbreviated matching,
    5. Carrier plan-summary PDF classification.
    """
    from datetime import date
    import pandas as pd
    from census_builder import build_census, refine_non_enrolled_statuses
    from classifier import classify
    from comparator import run_comparison
    from invoice_parser import combine_records, parse_invoice, select_invoices
    from models import Findings, InvoiceDoc, InvoiceRecord, Prospect
    from readers import RawDoc, RawTable
    from router import extract_prospect_state

    # 1. Masked-SSN Detail Bill with medical groups + non-medical DENTAL-G + two Lopez initials
    detail_bill_txt = (
        "BILLING PERIOD COVERED\n"
        "03/01/26 03/01/27 12/01/26 01/01/27\n"
        "DATE PREPARED GROUP NUMBER\n"
        "11/16/26 01-9999K\n"
        "SOCIAL SECURITY EMPLOYEE IDENTIFICATION EMPLOYEE NAME S CONTRACT TYPE OMNIA PRESCRIPTION PAY LOCATION TOTAL\n"
        "XXX-XX-1111 3HZN00000001 OCONNOR,E.C. F P&C $1,500.00 $0.00 $1,500.00\n"
        "XXX-XX-2222 3HZN00000002 LOPEZ,A. F SINGLE $900.00 $0.00 $900.00\n"
        "XXX-XX-3333 3HZN00000003 LOPEZ,G. F SINGLE $950.00 $0.00 $950.00\n"
        "XXX-XX-4444 3HZN00000004 HILL,M.K. F FAMILY $2,300.00 $0.00 $2,300.00\n"
        "DATE PREPARED GROUP NUMBER\n"
        "11/16/26 02-9999K\n"
        "SOCIAL SECURITY EMPLOYEE IDENTIFICATION EMPLOYEE NAME S CONTRACT TYPE DENTAL-G PAY LOCATION TOTAL\n"
        "XXX-XX-1111 3HZN00000001 OCONNOR,E.C. F P&C $27.68 $27.68\n"
    )
    ren_hint = RawDoc(
        path=Path("Alpha_Gold_Renewal_09999K001.pdf"),
        ext=".pdf",
        text="Rate Notification – OMNIA Gold (G1234)\nGroup #: 09999K001\n",
    )
    inv_doc_a = parse_invoice(
        RawDoc(path=Path("Alpha_DetailedBill.pdf"), ext=".pdf", text=detail_bill_txt),
        all_docs=[ren_hint],
    )
    assert len(inv_doc_a.records) == 4  # DENTAL-G skipped
    assert all(r.plan == "OMNIA GOLD" for r in inv_doc_a.records)

    # 2. Multi-entity selection: inclusive-exclusive 12/01-01/01 alongside 12/01-12/31 (0% overlap)
    inv_doc_b = InvoiceDoc(
        path="Beta_UHC_Invoice.pdf",
        records=[InvoiceRecord(first="Kolin", last="Park", raw_name="Park, Kolin", tier="FAM", plan="PPO 26", premium=3100.0)],
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 31),
        entity="default",
    )
    inv_doc_a.entity = "default"
    inv_doc_a.period_start = date(2026, 12, 1)
    inv_doc_a.period_end = date(2027, 1, 1)
    selected, _, _ = select_invoices([inv_doc_a, inv_doc_b])
    assert len(selected) == 2
    combined = combine_records(selected)
    assert len(combined) == 5  # Both LOPEZ,A. and LOPEZ,G. preserved!

    # 3. GHQ 'City, State and Zip Code:Dallas, TX 75201' wins over NJ/CA carrier billing addresses
    ghq_doc = RawDoc(
        path=Path("Alpha_GHQ.pdf"), ext=".pdf",
        text="Company Legal Name: Alpha Health LLC\nStreet Address: 100 Main St\nCity, State and Zip Code:Dallas, TX 75201\n",
    )
    ghq_doc.role = "ghq"
    nj_bill = RawDoc(path=Path("NJ_Bill.pdf"), ext=".pdf", text="100 Broad Ave\nNewark, NJ 07102\n")
    nj_bill.role = "invoice"
    st_code, conflict, _ = extract_prospect_state(Prospect(), [ghq_doc, nj_bill])
    assert st_code == "TX" and not conflict

    # 4. PT30 / P-Part Time exclusion, mis-tagged adult EE promotion, cross-file child linking,
    #    and no-coverage-column invoice comparison (apostrophe O'Connor <-> OCONNOR,E.C., SINGLE dep exclusion)
    rows_a = [
        ["First Name", "Last Name", "Sex", "Date of Birth", "Home Zip Code", "Job Title", "Salary", "Employee Types - Full or Part Time", "Enrollee Type"],
        ["Erin", "O'Connor", "Female", "02/16/1986", "07032", "Coordinator", 55000, "F-Full Time", "Employee"],
        ["Kate", "Park", "Female", "09/22/2021", "92677", "Chief Strategy Officer", 60000, None, "Child of Employee"],
        ["Alice", "Lopez", "Female", "12/25/1996", "08753", "Specialist", 48000, "F-Full Time", "Employee"],
        ["Gina", "Lopez", "Female", "12/12/1994", "07002", "Nurse", 120000, "F-Full Time", "Employee"],
        ["Spouse", "Lopez", "Male", "01/01/1993", "07002", None, None, None, "Spouse of Employee"],
        ["Maya", "Hill", "Female", "06/28/1999", "08758", "RN", 95000, "F-Full Time", "Employee"],
        ["Mark", "Hill", "Male", "04/18/1998", "08758", None, None, None, "Spouse of Employee"],
        ["Josh", "Stone", "Male", "06/27/1989", "08527", "Physician", 500000, None, "Spouse of Employee"],
        ["Zoe", "Temp", "Female", "06/20/2002", "07017", "Lab", 45000, "P-Part Time", "Employee"],
        ["Clara", "Hourly", "Female", "03/14/1980", "08724", "RN", 80000, "PT30-Part-Time Hourly 30", "Employee"],
    ]
    rows_b = [
        ["First Name", "Last Name", "Sex", "Date of Birth", "Home Zip Code", "Job Title", "Salary", "Employee Types - Full or Part Time", "Enrollee Type"],
        ["Kolin", "Park", "Male", "08/21/1984", "92677", "Chief Strategy Officer", 160000, "F-Full Time", "Employee"],
        ["Nik", "Park", "Male", "04/05/2017", "92677", None, None, None, "Child of Employee"],
    ]
    c_doc_a = RawDoc(path=Path("Alpha_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(rows_a))])
    c_doc_b = RawDoc(path=Path("Beta_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(rows_b))])
    census, meta = build_census([c_doc_a, c_doc_b])
    refine_non_enrolled_statuses(census)
    active_emps = [e for e in census.employees if getattr(e, "disposition", "") != "EXCLUDE_PART_TIME"]
    emp_names = sorted(e.display for e in active_emps)
    assert emp_names == ["Alice Lopez", "Erin O'Connor", "Gina Lopez", "Josh Stone", "Kolin Park", "Maya Hill"]
    assert sorted(e.display for e in census.excluded_employees) == ["Clara Hourly", "Zoe Temp"]
    # Kate Park (age 5, ZIP 92677 on Alpha census) linked cross-file to Kolin Park
    kolin = next(e for e in census.employees if e.display == "Kolin Park")
    assert sorted(d.display for d in kolin.dependents) == ["Kate Park", "Nik Park"]

    F = Findings()
    results = run_comparison(census, combined, renewal=None, have_invoice=True, meta=meta, F=F)
    by_emp = {e.display: e for e in census.employees}
    # Erin O'Connor matched OCONNOR,E.C. (P&C -> EC) and flagged Tier Does Not Match Dependent Structure (0 children)
    assert by_emp["Erin O'Connor"].coverage == "EC"
    assert results[id(by_emp["Erin O'Connor"])].inv_name == "OCONNOR,E.C."
    assert any("Tier Does Not Match Dependent Structure" in n[0] for n in results[id(by_emp["Erin O'Connor"])].notes)
    # Maya Hill matched HILL,M.K. (FAMILY -> FAM) with spouse only -> Tier Does Not Match Dependent Structure
    assert by_emp["Maya Hill"].coverage == "FAM"
    assert any("Tier Does Not Match Dependent Structure" in n[0] for n in results[id(by_emp["Maya Hill"])].notes)
    # Gina Lopez matched LOPEZ,G. (SINGLE -> EE) -> spouse excluded from active covered rows
    assert by_emp["Gina Lopez"].coverage == "EE"
    assert by_emp["Gina Lopez"].dependents == []
    # Josh Stone promoted to EE, unbilled -> Coverage Not Determined (blank coverage)
    assert by_emp["Josh Stone"].coverage == ""

    # 5. Carrier Plan Summary PDF classified deterministically as plan_design
    assert classify(RawDoc(path=Path("Alpha_Omnia_Gold_Summary(1).PDF"), ext=".pdf", text="(cid:0)(cid:1)")) == "plan_design"


def test_multi_offer_census_last_first_flip_deduction_register_and_rate_tier():
    """Verify generic fixes for:
    1. Multi-offer benefit census (Plan Type -> coverage, skipping unelected offer rows, ER+EE total premium, Waive Reason),
    2. Explicit First/Last overriding single combined 'LAST FIRST' column + table-wide auto-flip + surname 'See' preserved,
    3. PEO Deduction Register Detail parser (MED* only, Unicode hyphen, modal Monthly Prem EE + ER across pay dates),
    4. Exact sub_id + 20-char truncated name match + dynamic rate-fingerprint tier & plan derivation.
    """
    import pandas as pd
    from census_builder import build_census, refine_non_enrolled_statuses
    from classifier import classify
    from comparator import run_comparison
    from invoice_parser import combine_records, parse_invoice, select_invoices
    from models import Findings
    from readers import RawDoc, RawTable

    # 1. Single-column comma-less 'LAST FIRST [MIDDLE]' HR census + explicit-column multi-offer benefit census
    hr_rows = [
        ["Employee ID", "Employee Name", "Status Classification", "Birth Date", "Gender", "Last Hire Date"],
        ["E1001", "ARANA JESSICA", "Active", "12/28/1998", "Female", "03/30/2026"],
        ["E1002", "ACOSTA CAROLINA", "Active", "10/02/1964", "Female", "04/11/2016"],
        ["E1003", "SEE BILL", "Active", "05/09/1973", "Male", "01/05/2018"],
        ["E1004", "REYES KRISTINE MARIE FERNANDEZ", "Active", "11/13/1984", "Female", "09/01/2026"],
        ["E1005", "GONZALEZ VICTOR M", "Active", "07/04/1980", "Male", "06/01/2020"],
    ]
    ins_rows = [
        ["Insured Name", "Employee or Dependent", "Plan Type", "Employee ID", "Last Name", "First Name",
         "Middle Name", "Relation Description", "ZIP Code", "Birth Date", "Gender",
         "Plan Description", "Employer Contribution", "Employee Contribution", "Coverage", "Waive Reason"],
        # Unelected offer row BEFORE elected Kaiser row for Jessica Arana
        ["Arana, Jessica", "Employee", None, "E1001", "Arana", "Jessica", None, None, "90001", "12/28/1998", "Female", "EPO OA 8700", None, None, None, None],
        ["Arana, Jessica", "Employee", "EMPLOYEE", "E1001", "Arana", "Jessica", None, None, "90001", "12/28/1998", "Female", "Kaiser HMO 3400", 321.97, 248.84, None, None],
        # Waived employee Carolina Acosta (offer rows + Waive Reason only)
        ["Acosta, Carolina", "Employee", None, "E1002", "Acosta", "Carolina", None, None, "90240", "10/02/1964", "Female", "EPO OA 8700", None, None, None, "Covered through Spouse"],
        ["Acosta, Carolina", "Employee", None, "E1002", "Acosta", "Carolina", None, None, "90240", "10/02/1964", "Female", "Kaiser HMO 3400", None, None, None, "Covered through Spouse"],
        # Bill See (surname 'See' must NOT be rejected as junk!) with EC + child Michelle See
        ["See, Bill", "Employee", "EMPLOYEE + CHILD(REN)", "E1003", "See", "Bill", None, None, "90058", "05/09/1973", "Male", "EPO OA 8700", 574.85, 502.96, None, None],
        ["See, Bill", "Dependent", "EMPLOYEE + CHILD(REN)", "E1003", "See", "Michelle", None, "CHILD", "90058", "04/15/2004", "Female", "EPO OA 8700", None, None, None, None],
        # Kristine Reyes: unelected offer rows only on 7/1 census (enrolled later on Nov Deduction Register!)
        ["Reyes, Kristine Marie Fernandez", "Employee", None, "E1004", "Reyes", "Kristine Marie", "Fernandez", None, "90058", "11/13/1984", "Female", "EPO OA 8700", None, None, None, None],
    ]
    d_hr = RawDoc(path=Path("Alpha_Employee_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Employee Census", df=pd.DataFrame(hr_rows))])
    d_ins = RawDoc(path=Path("Alpha_Insurance_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Insurance", df=pd.DataFrame(ins_rows))])
    census, meta = build_census([d_hr, d_ins])
    refine_non_enrolled_statuses(census)

    by_id = {e.sub_id: e for e in census.employees}
    assert len(by_id) == 5
    # Explicit First/Last won on E1001-E1004 AND E1005 auto-flipped from 'GONZALEZ VICTOR M' -> First='Victor M', Last='Gonzalez'
    assert (by_id["E1001"].first, by_id["E1001"].last) == ("Jessica", "Arana")
    assert (by_id["E1003"].first, by_id["E1003"].last) == ("Bill", "See")
    assert (by_id["E1005"].first, by_id["E1005"].last) == ("Victor M", "Gonzalez")
    # Multi-offer filtering: Arana got Kaiser (NOT earlier EPO offer), Acosta got WO, See got EC + full $1077.81 + child Michelle
    assert by_id["E1001"].plan == "Kaiser HMO 3400" and by_id["E1001"].coverage == "EE" and by_id["E1001"].premium == 570.81
    assert by_id["E1002"].coverage == "WO" and by_id["E1002"].plan in ("", "NA")
    assert by_id["E1003"].coverage == "EC" and by_id["E1003"].premium == 1077.81
    assert [d.display for d in by_id["E1003"].dependents] == ["Michelle See"]
    assert by_id["E1004"].coverage == ""

    # 2. PEO Deduction Register PDF classification & deterministic parser (Unicode hyphen + 20-char name truncation)
    dr_text = (
        "ALPHA CORP\n"
        "Deduction Register Detail Only\n"
        "Pay Dates from 11/01/2026 to 11/30/2026\n"
        "Emp ID Employee Name Ded Code Benefit Plan EE Amt ER Amt Total Amt Retained Returned Monthly Monthly Pay Date Check\n"
        "Amount Amount Prem EE Prem ER Number\n"
        "E1001 Arana, Jessica 401KAR 401KCR 0.00 0.00 0.00 0.00 0.00 0.00 0.00 11/05/261001\n"
        "E1001 Arana, Jessica MED125 KAISER\u2011MP\u2011 124.42 160.98 285.40 0.00 0.00 248.84 321.97 11/05/261001\n"
        "E1001 Arana, Jessica MED125 KAISER\u2011MP\u2011 124.42 160.98 285.40 0.00 0.00 248.84 321.97 11/19/261002\n"
        "E1003 See, Bill MED125 AETNA\u2011EPO8 251.48 287.42 538.90 0.00 0.00 502.96 574.85 11/05/261003\n"
        "E1004 Reyes, Kristine Mari MED125 AETNA\u2011EPO8 251.48 287.42 538.90 0.00 0.00 502.96 574.85 11/05/261004\n"
    )
    dr_doc = RawDoc(path=Path("Alpha_Deduction_Register_Report_Nov_2026.pdf"), ext=".pdf", text=dr_text)
    assert classify(dr_doc) == "invoice"
    inv_doc = parse_invoice(dr_doc)
    assert len(inv_doc.records) == 3  # 401K skipped & duplicate pay dates collapsed
    selected, _, period = select_invoices([inv_doc])
    combined = combine_records(selected)
    assert len(combined) == 3 and period == "NOV 2026"

    # 3. Comparison: E1004 (20-char truncated 'Reyes, Kristine Mari') matched via sub_id/prefix AND derives EC + EPO OA 8700 from $1077.81 rate!
    F = Findings()
    results = run_comparison(census, combined, renewal=None, have_invoice=True, meta=meta, F=F)
    assert results[id(by_id["E1001"])].tier == "EE"
    assert results[id(by_id["E1003"])].tier == "EC"
    assert results[id(by_id["E1004"])].inv_name == "Reyes, Kristine Mari"
    assert results[id(by_id["E1004"])].match_pct == 100
    assert by_id["E1004"].coverage == "EC"
    assert by_id["E1004"].plan == "EPO OA 8700"

    # 4. Simulate Live-mode Blueprint schema where 'Coverage Tier' is already mapped directly to 'coverage'
    #    (no 'plan_type' column): unelected offer rows must STILL be skipped cleanly!
    ins_rows_live = [
        ["Insured Name", "Employee or Dependent", "Coverage Tier", "Employee ID", "Last Name", "First Name",
         "ZIP Code", "Birth Date", "Gender", "Plan Description", "Employer Contribution", "Employee Contribution", "Waive Reason"],
        ["Acosta, Carolina", "Employee", None, "E1002", "Acosta", "Carolina", "90240", "10/02/1964", "Female", "EPO OA 8700", None, None, "Covered through Spouse"],
        ["Acosta, Carolina", "Employee", None, "E1002", "Acosta", "Carolina", "90240", "10/02/1964", "Female", "Kaiser HMO 3400", None, None, "Covered through Spouse"],
        ["Arana, Jessica", "Employee", None, "E1001", "Arana", "Jessica", "90001", "12/28/1998", "Female", "EPO OA 8700", None, None, None],
        ["Arana, Jessica", "Employee", "EMPLOYEE", "E1001", "Arana", "Jessica", "90001", "12/28/1998", "Female", "Kaiser HMO 3400", 321.97, 248.84, None],
        ["See, Bill", "Employee", None, "E1003", "See", "Bill", "90058", "05/09/1973", "Male", "Kaiser HMO 3400", None, None, None],
        ["See, Bill", "Employee", "EMPLOYEE + CHILD(REN)", "E1003", "See", "Bill", "90058", "05/09/1973", "Male", "EPO OA 8700", 574.85, 502.96, None],
    ]
    d_ins_live = RawDoc(path=Path("Alpha_Insurance_Live.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Insurance", df=pd.DataFrame(ins_rows_live))])
    c_live, _ = build_census([d_ins_live])
    refine_non_enrolled_statuses(c_live)
    by_id_live = {e.sub_id: e for e in c_live.employees}
    assert by_id_live["E1002"].coverage == "WO" and by_id_live["E1002"].plan in ("", "NA")
    assert by_id_live["E1001"].coverage == "EE" and by_id_live["E1001"].plan == "Kaiser HMO 3400"
    assert by_id_live["E1003"].coverage == "EC" and by_id_live["E1003"].plan == "EPO OA 8700"


def test_coverage_term_date_scenario2_proposal_rates_dep_col_o_and_claims_email(tmp_path):
    """Verify 4 generic, instruction-driven upgrades (zero hardcoding):
    1. Past Coverage Termination Date on medical rows clears active tier/plan to Coverage Not Determined
       (while future/year-end termination dates stay active, newer active medical rows override old termed rows,
       terminated dependents are excluded, and 'Decline' is never misclassified into inferred_non_med_plans).
    2. Proposal/rate-schedule 'Tier [Subs] Current Renewal' tables populate Col T (Census Monthly Premium)
       and Summary Current Invoice Premium in Scenario 2 (have_invoice=False, renewal_required=False)
       without populating Renewal Premium or Cols K-S.
    3. Dependent Col O (Comparison Result) stays blank when have_invoice=False.
    4. check_claims_required scans full document text (>3,000 chars), emits Claims Documents when <24 months
       of claims are submitted (and omits it when >=24 months + large claimant report are present),
       and deduplicates overlapping SBC & missing-invoice bullets.
    """
    import openpyxl
    import pandas as pd
    from census_builder import build_census, refine_non_enrolled_statuses
    from comparator import run_comparison
    from models import Findings, Prospect
    from readers import RawDoc, RawTable
    from renewal_parser import parse_renewal
    from router import build_missing_information_email_parts, check_claims_required, determine_routing
    import census_config as C
    from workbook_writer import write_marsh_sheet

    # 1. Benefit report with export date 11/16/2026 + Coverage Termination Date + generic 'Level' column
    rows = [
        ["Created By: Admin, Test on 11/16/2026 06:21 PM", None, None, None, None, None, None, None, None, None, None, None],
        ["Records Listed: 10", None, None, None, None, None, None, None, None, None, None, None],
        ["Record Type", "Dependent Relationship", "First Name", "Last Name", "Birthdate", "Gender", "Zip", "State", "Coverage Termination Date", "Benefit", "Level", "Plan"],
        # Active EE + Child (blank term date)
        ["employee", None, "Alex", "Rivera", "05/28/1982", "M", "84119", "UT", None, "Medical", "Employee + Child(ren)", "HSA $6000 Plan"],
        ["dependent", "Child", "Sam", "Rivera", "10/25/2012", "M", None, None, None, "Medical", "Employee + Child(ren)", "HSA $6000 Plan"],
        # Terminated dependent (01/31/2026 < 11/16/2026) -> excluded
        ["dependent", "Child", "OldDep", "Rivera", "04/01/2010", "M", None, None, "01/31/2026", "Medical", "Employee Only", "HSA $6000 Plan"],
        # Employee with past medical Coverage Termination Date (02/28/2026 < 11/16/2026) -> Coverage Not Determined
        ["employee", None, "Pat", "Gomez", "12/13/1978", "F", "84115", "UT", "02/28/2026", "Medical", "Employee Only", "HSA $6000 Plan"],
        ["employee", None, "Pat", "Gomez", "12/13/1978", "F", "84115", "UT", "02/28/2025", "Dental", "Decline", "Decline"],
        # Employee with scheduled year-end Coverage Termination Date (12/31/2026 > 11/16/2026) -> stays ACTIVE
        ["employee", None, "Jordan", "Lee", "01/14/1988", "F", "84103", "UT", "12/31/2026", "Medical", "Employee Only", "HSA $6000 Plan"],
        # Employee with old termed medical row followed by newer active medical row -> active row wins
        ["employee", None, "Taylor", "Kim", "06/06/1990", "M", "84101", "UT", "01/31/2026", "Medical", "Employee Only", "HSA $6000 Plan"],
        ["employee", None, "Taylor", "Kim", "06/06/1990", "M", "84101", "UT", None, "Medical", "Employee Only", "HSA $6000 Plan"],
        # Declined employee across Medical + Dental + Vision -> WO (not blank!)
        ["employee", None, "Chris", "Vega", "11/06/1965", "M", "84115", "UT", "01/31/2023", "Medical", "Decline", "Decline"],
        ["employee", None, "Chris", "Vega", "11/06/1965", "M", "84115", "UT", "01/31/2023", "Dental", "Decline", "Decline"],
    ]
    c_doc = RawDoc(path=Path("Alpha_Medical_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Benefit Report", df=pd.DataFrame(rows))])
    census, meta = build_census([c_doc])
    refine_non_enrolled_statuses(census)

    by_emp = {e.display: e for e in census.employees}
    assert by_emp["Alex Rivera"].coverage == "EC"
    assert [d.display for d in by_emp["Alex Rivera"].dependents] == ["Sam Rivera"]
    assert by_emp["Pat Gomez"].coverage == "" and by_emp["Pat Gomez"].plan == ""
    assert any("medical coverage termination 02/28/2026" in n[0].lower() for n in by_emp["Pat Gomez"].notes)
    assert by_emp["Jordan Lee"].coverage == "EE" and by_emp["Jordan Lee"].plan == "HSA $6000 Plan"
    assert by_emp["Taylor Kim"].coverage == "EE" and not any("medical coverage termination" in n[0].lower() for n in by_emp["Taylor Kim"].notes)
    assert by_emp["Chris Vega"].coverage in ("WO", "RC")

    # 2. Proposal PDF with Current vs Renewal tier table + 'Level Funded' past char 3,000
    prop_text = (
        ("Plan overview boilerplate text. " * 140)
        + "\nFunding Details\n"
        + "HSA 6000\n"
        + "AlphaHealth Network\n"
        + "Tier Subs Current Renewal\n"
        + "Employee 62 $279.99 $309.00\n"
        + "Emp + Spouse 3 $603.01 $665.48\n"
        + "Emp + Child(ren) 3 $470.49 $519.23\n"
        + "Emp + Family 3 $839.48 $926.45\n"
        + "Monthly Cost $23,098 $25,491\n"
        + "General Terms: AlphaHealth is pleased to present this Proposal for a Level Funded Health plan.\n"
    )
    prop_doc = RawDoc(path=Path("Proposal_Alpha.pdf"), ext=".pdf", text=prop_text)
    rd = parse_renewal(prop_doc)
    assert rd.current_rates[("HSA 6000", "EE")] == 279.99
    assert rd.current_rates[("HSA 6000", "EC")] == 470.49
    assert rd.rates[("HSA 6000", "EE")] == 309.00

    # Scenario 2 comparison: have_invoice=False, renewal_required=False
    meta["proposal_current_rate_docs"] = [rd]
    F = Findings()
    results = run_comparison(census, [], renewal=None, meta=meta, F=F, have_invoice=False, renewal_required=False)
    assert by_emp["Alex Rivera"].premium == 470.49
    assert by_emp["Jordan Lee"].premium == 279.99
    assert by_emp["Pat Gomez"].premium is None
    assert results[id(by_emp["Alex Rivera"])].renewal_premium is None
    assert F.plan_rates[("HSA $6000 Plan", "EE")] == 279.99
    assert F.plan_rates[("HSA $6000 Plan", "EC")] == 470.49

    # 3. Marsh workbook: Col T has Census Monthly Premium, Cols K-S blank, dependent Col O blank
    out_xlsx = tmp_path / "Alpha_Marsh.xlsx"
    prospect = Prospect(company="Alpha Co", state="UT")
    wb_m = openpyxl.load_workbook(C.MARSH_TEMPLATE_PATH)
    write_marsh_sheet(wb_m["Group Info + Census"], census, prospect, results)
    wb_m.save(out_xlsx)
    wb_m.close()
    wb = openpyxl.load_workbook(out_xlsx, data_only=True)
    ws = wb["Group Info + Census"]
    rows_out = {f"{ws.cell(r, 2).value} {ws.cell(r, 3).value}": r for r in range(14, ws.max_row + 1) if ws.cell(r, 2).value}
    r_alex = rows_out["Alex Rivera"]
    r_sam = rows_out["Sam Rivera"]
    r_pat = rows_out["Pat Gomez"]
    assert ws.cell(r_alex, 20).value == 470.49  # Col T Census Monthly Premium
    assert ws.cell(r_alex, 15).value is None    # Col O Comparison Result blank in Scenario 2
    assert ws.cell(r_alex, 19).value is None    # Col S Renewal Premium blank (non-PEO)
    assert ws.cell(r_sam, 15).value is None     # Dependent Col O blank when have_invoice=False
    assert ws.cell(r_pat, 8).value is None and ws.cell(r_pat, 10).value is None
    wb.close()

    # 4. Claims Documents detection (>3000 chars) + 12-month vs 24-month logic + SBC/invoice bullet dedup
    req, _ = check_claims_required(prospect, enrolled_medical_count=70, docs=[prop_doc])
    assert req is True
    claims_12_df = pd.DataFrame([["Year", "Month", "Total Claim Spend"]] + [["2026", m, "$1,000.00"] for m in [
        "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"
    ]])
    claims_12_doc = RawDoc(path=Path("paid_claims_by_month.csv"), ext=".csv", text="", tables=[RawTable(name="paid", df=claims_12_df)])
    large_doc = RawDoc(path=Path("large_claimant_paid.csv"), ext=".csv", text="Large Claimants", tables=[])
    F.notes.append("No member-level carrier invoice or Benefit Enrollment Register was submitted. Please provide the most recent invoice.")
    F.notes.append("Please provide the official AlphaHealth SBC for the HSA $6000 Plan. The proposal PDF is a plan summary and rate proposal, not a CMS SBC.")
    routing = determine_routing(prospect)
    _, secs_12 = build_missing_information_email_parts(
        prospect=prospect, routing=routing, findings=F, census=census,
        have_census=True, have_invoice=False, have_renewal=False,
        renewal_required=False, claims_required=True, ghq_present=False, ghq_partial=False,
        roles={"claims": [claims_12_doc, large_doc], "plan_design": []}, docs=[prop_doc, claims_12_doc, large_doc],
    )
    sec_map = dict(secs_12)
    assert "Claims Documents" in sec_map
    assert "12 month" in sec_map["Claims Documents"][0]
    # Duplicate missing-invoice & carrier-qualified SBC bullets were deduplicated out of Comparison
    comp_joined = " ".join(sec_map.get("Census vs. Invoice Comparison", [])).lower()
    assert "not a cms sbc" not in comp_joined
    assert comp_joined.count("benefit enrollment register") == 1

    # Full 24 months + large claimant report -> Claims Documents omitted (zero false positive!)
    claims_24_df = pd.DataFrame(
        [["Year", "Month", "Total Claim Spend"]]
        + [[yr, m, "$1,000.00"] for yr in ("2025", "2026") for m in [
            "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"
        ]]
    )
    claims_24_doc = RawDoc(path=Path("paid_claims_by_month.csv"), ext=".csv", text="", tables=[RawTable(name="paid", df=claims_24_df)])
    _, secs_24 = build_missing_information_email_parts(
        prospect=prospect, routing=routing, findings=Findings(), census=census,
        have_census=True, have_invoice=False, have_renewal=False,
        renewal_required=False, claims_required=True, ghq_present=False, ghq_partial=False,
        roles={"claims": [claims_24_doc, large_doc], "plan_design": []}, docs=[prop_doc, claims_24_doc, large_doc],
    )
    assert "Claims Documents" not in dict(secs_24)


def test_member_type_ft_pt_guard_unnamed_dependents_ztotal_and_cigna_level_funded_bill():
    """Verify generic fixes for:
    1. Column titled 'Member Type' containing 'Full Time'/'Part Time' (with Spouse/Child in Job Title)
       is remapped from relationship -> worker_category (offline) AND safely handled if a Blueprint maps
       it to relationship (live), preserving FT employees and excluding PT employees.
    2. 'zTotal' footer row is excluded from person ingestion.
    3. Multiple dependents with placeholder first name '(name not provided)' and distinct DOBs
       are preserved as separate dependents (never merged by identical placeholder name).
    4. Group Billing Detail level-funded statement parser extracts Total (Medical + Claims Funding),
       attaches Adjustments retro row to matching subscriber (no duplicate subscriber), parses
       Bill Start/End Dates, decodes EEO/E+FAM/COBRA prefix, and matches printed control totals.
    """
    import pandas as pd
    from census_builder import build_census, refine_non_enrolled_statuses
    from comparator import run_comparison
    from invoice_parser import combine_records, parse_invoice, select_invoices
    from models import Findings
    from readers import RawDoc, RawTable
    from submission_blueprint import verify_invoice_control_totals

    rows = [
        ["Group Identification Key Data", None, None, None, None, None, None, None, None, None],
        ["Employee Last Name", "Employee First Name", "Coverage Level", "Gender", "DOB", "Home Zip", "Job Title", "Healthcare", "Member Type", "Annual Pay"],
        ["Alpha", "John", "F", "M", "01/10/1974", "98115", "CTO", "Cigna Open Access Plus (MOAP0001)", "Full Time", 200000],
        ["Alpha", "(name not provided)", None, "F", "05/07/1983", None, "Spouse", None, None, None],
        ["Alpha", "(name not provided)", None, "M", "08/26/2014", None, "Child", None, None, None],
        ["Alpha", "(name not provided)", None, "M", "11/17/2016", None, "Child", None, None, None],
        ["Beta", "Alex", "E", "F", "04/09/1991", "11385", "Engineer", "Cigna Open Access Plus (MOAP0001)", "Full Time", 120000],
        ["Gamma", "Sam", None, "M", "10/09/1989", "94040", "Manager", None, "Full Time", 110000],
        ["Delta", "Casey", None, "F", "10/18/1997", "71112", "Assistant", None, "Part Time", 45000],
        ["zTotal", "zTotal", None, None, None, None, None, None, None, None],
    ]
    c_doc = RawDoc(path=Path("Alpha_Census_2026.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(rows))])
    census, meta = build_census([c_doc])
    refine_non_enrolled_statuses(census)

    active_emps = [e for e in census.employees if not str(getattr(e, "disposition", "")).startswith("EXCLUDE_")]
    assert sorted(e.display for e in active_emps) == ["Alex Beta", "John Alpha", "Sam Gamma"]
    assert [e.display for e in census.excluded_employees] == ["Casey Delta"]
    john = next(e for e in active_emps if e.display == "John Alpha")
    assert len(john.dependents) == 3
    assert sorted((d.role, str(d.dob)) for d in john.dependents) == [
        ("CH", "2014-08-26"),
        ("CH", "2016-11-17"),
        ("SP", "1983-05-07"),
    ]

    # Cigna Group Premium Statement (Level-Funded: Fixed + Claims Funding = Total + Page 5 retro adjustment)
    inv_text = (
        "TRANSFER SUMMARY\n"
        "Premium and Claims Funding for the Month of November 2026\n"
        "Group: 00650001 Alpha Corp\n"
        "Current Month Claims Funding $1,990.11\n"
        "Total Transfer(3) $5,440.06\n"
        "INVOICE STATEMENT BY GROUP\n"
        "Bill Start Date: 11/01/2026\n"
        "Bill End Date: 11/30/2026\n"
        "Current Month Premium and/or Fees: $1,577.15\n"
        "PLAN SUMMARY BY GROUP\n"
        "MOAP0001 Open Access Plus Employee 1 $394.29 $394.29 $0.00 $394.29\n"
        "MOAP0001 Open Access Plus Employee + Family 1 $1,182.86 $1,182.86 $0.00 $1,182.86\n"
        "BILLING DETAIL BY GROUP\n"
        "100000001 Alpha, John 0001 A001 MOAP0001 E+FAM $1,182.86 $1,182.86 $1,492.58 $2,675.44\n"
        "100000002 Beta, Alex 0001 A001 MOAP0001 EEO $394.29 $394.29 $497.53 $891.82\n"
        "Totals: $1,577.15 $1,577.15 $1,990.11 $3,567.26\n"
        "BILLING DETAIL ADJUSTMENTS BY GROUP\n"
        "Additions 100000001 Alpha, John 10/01/26 E+FAM MOAP0001 $828.00 $828.00 $1,044.80 $1,872.80\n"
    )
    inv_doc = parse_invoice(RawDoc(path=Path("GroupPremiumStatementRpt.pdf"), ext=".pdf", text=inv_text))
    assert len(inv_doc.records) == 2
    assert str(inv_doc.period_start) == "2026-11-01" and str(inv_doc.period_end) == "2026-11-30"
    assert inv_doc.current_charges == 3567.26
    assert inv_doc.total_due == 5440.06
    selected, _, period = select_invoices([inv_doc])
    assert period == "NOV 2026"
    gate = verify_invoice_control_totals(selected)
    assert gate["passed"] is True and gate["issues"] == []
    combined = combine_records(selected)
    john_inv = next(r for r in combined if r.sub_id == "100000001")
    assert john_inv.tier == "FAM" and john_inv.premium == 2675.44 and john_inv.retro_amount == 1872.80

    F = Findings()
    results = run_comparison(census, combined, renewal=None, meta=meta, F=F, have_invoice=True, renewal_required=False)
    assert results[id(john)].result == "Match" and results[id(john)].match_pct == 100
    alex = next(e for e in active_emps if e.display == "Alex Beta")
    assert results[id(alex)].result == "Match" and results[id(alex)].inv_premium == 891.82
    sam = next(e for e in active_emps if e.display == "Sam Gamma")
    assert sam.coverage == ""  # Coverage Not Determined, NOT fabricated WO


def test_s16_fam_dependent_structure_blank_dep_col_o_and_email_checks(tmp_path):
    """Verify generic S16 + Missing Information Email upgrades:
    1. §17.3 FAM/EF with children-only (no spouse) or spouse-only (no child) sets
       Comparison Result = 'Tier Does Not Match Dependent Structure' (red) and adds email bullet.
    2. Marsh & RAPT dependent Col O stays blank even when have_invoice=True.
    3. Stale invoice (2+ months prior to submission date) is flagged, while 1-month-prior current
       invoice is NOT flagged.
    4. Missing FEIN, Expected Close Date > Proposed Effective Date conflict, and identical
       dependent DOBs (twins confirmation) are surfaced cleanly in the Missing Information Email.
    """
    from datetime import date
    import openpyxl
    import pandas as pd
    import census_config as C
    from census_builder import build_census, refine_non_enrolled_statuses
    from comparator import run_comparison
    from models import Findings, InvoiceDoc, InvoiceRecord, Prospect
    from readers import RawDoc, RawTable
    from router import build_missing_information_email_parts, determine_routing
    from workbook_writer import write_marsh_sheet

    rows = [
        ["Employee Last Name", "Employee First Name", "Coverage Level", "Gender", "DOB", "Home Zip", "Job Title", "Healthcare", "Member Type"],
        ["Alpha", "Mark", "F", "M", "08/27/1965", "29466", "Director", "HSA 3500", "Full Time"],
        ["Alpha", "KidOne", None, "M", "01/24/2002", None, "Child", None, None],
        ["Alpha", "KidTwo", None, "F", "01/24/2002", None, "Child", None, None],
        ["Beta", "Alex", None, "F", "07/04/1979", "29418", "Staff", None, "Full Time"],
    ]
    c_doc = RawDoc(path=Path("Alpha_Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Census", df=pd.DataFrame(rows))])
    census, meta = build_census([c_doc])
    refine_non_enrolled_statuses(census)

    invs = [
        InvoiceRecord(first="Mark", last="Alpha", raw_name="Alpha, Mark", tier="FAM", plan="HSA 3500",
                      raw_plan="HSA 3500", premium=1445.10, current_premium=1445.10, status="Active", source="inv.pdf")
    ]
    F = Findings()
    results = run_comparison(census, invs, renewal=None, meta=meta, F=F, have_invoice=True, renewal_required=False)
    mark = next(e for e in census.employees if e.display == "Mark Alpha")
    alex = next(e for e in census.employees if e.display == "Alex Beta")

    assert results[id(mark)].result == "Tier Does Not Match Dependent Structure"
    assert results[id(mark)].result_red is True
    assert results[id(alex)].result == "Coverage Not Determined"

    # Marsh workbook: dependent Col O must be blank even when have_invoice=True
    out_xlsx = tmp_path / "Alpha_Marsh_S16.xlsx"
    prospect = Prospect(company="Alpha Therapy LLC", state="SC", effective_date=date(2027, 1, 1))
    wb_m = openpyxl.load_workbook(C.MARSH_TEMPLATE_PATH)
    write_marsh_sheet(wb_m["Group Info + Census"], census, prospect, results)
    wb_m.save(out_xlsx)
    wb_m.close()
    wb = openpyxl.load_workbook(out_xlsx, data_only=True)
    ws = wb["Group Info + Census"]
    rows_out = {f"{ws.cell(r, 2).value} {ws.cell(r, 3).value}": r for r in range(14, ws.max_row + 1) if ws.cell(r, 2).value}
    assert ws.cell(rows_out["Mark Alpha"], 15).value == "Tier Does Not Match Dependent Structure"
    assert ws.cell(rows_out["KidOne Alpha"], 15).value is None
    assert ws.cell(rows_out["KidTwo Alpha"], 15).value is None
    wb.close()

    # Email checks: stale Oct invoice vs Dec 8 submission, missing FEIN, Close 03/01/2027 > Eff 01/01/2027, twin DOBs, missing spouse
    email_doc = RawDoc(
        path=Path("Original_Email.pdf"), ext=".pdf",
        text="Date: Tue, Dec 8, 2026\nCompany: Alpha Therapy LLC\nExpected Close Date: 03/01/2027\n",
    )
    oct_inv = InvoiceDoc(path="2026-10-Alpha.pdf", records=invs, period_start=date(2026, 10, 1), period_end=date(2026, 10, 31))
    nov_inv = InvoiceDoc(path="2026-11-Alpha.pdf", records=invs, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))

    routing = determine_routing(prospect)
    _, secs_oct = build_missing_information_email_parts(
        prospect=prospect, routing=routing, findings=F, census=census,
        have_census=True, have_invoice=True, have_renewal=False,
        renewal_required=False, claims_required=False, ghq_present=False, ghq_partial=False,
        roles={"rfp": [email_doc]}, selected_invoices=[oct_inv], invoice_records=invs, results=results, docs=[email_doc],
    )
    comp_txt = "\n".join(dict(secs_oct).get("Census vs. Invoice Comparison", [])).lower()
    assert "no spouse listed" in comp_txt
    assert "share the same date of birth" in comp_txt and "01/24/2002" in comp_txt
    assert "fein" in comp_txt
    assert "effective date conflict" in comp_txt
    assert "invoice recency" in comp_txt and "october 2026" in comp_txt

    # November invoice submitted Dec 8 (only 1 month prior) -> NOT flagged as stale
    _, secs_nov = build_missing_information_email_parts(
        prospect=prospect, routing=routing, findings=F, census=census,
        have_census=True, have_invoice=True, have_renewal=False,
        renewal_required=False, claims_required=False, ghq_present=False, ghq_partial=False,
        roles={"rfp": [email_doc]}, selected_invoices=[nov_inv], invoice_records=invs, results=results, docs=[email_doc],
    )
    comp_nov = "\n".join(dict(secs_nov).get("Census vs. Invoice Comparison", [])).lower()
    assert "invoice recency" not in comp_nov


def test_multifile_email_merge_dep_guard_strict_wp_retro_credit_and_wo_col_o(tmp_path):
    """Verify 5 universal, format-agnostic upgrades (zero hardcoding):
    1. Multi-file merge preserves Email from primary census even when a Dependent Census also lists the employee.
    2. Supplemental Dependent-only spreadsheet does not inject stray unmatched 'Self' rows as extra employees
       (logs confirmation note for email instead).
    3. Strict §21 WP: without a documented waiting-period rule, only future hires (hire_date > ref_date)
       get WP; already-hired employees stay Coverage Not Determined (never fabricated 30-day default).
    4. Zero-current-month / net-credit-only invoice lines are excluded from active invoice-only rows;
       PT employees on invoice get an email confirmation note.
    5. Marsh Col O is blank on routine unbilled WO rows (while rr.result stays 'Expected - Not Enrolled'),
       expired effective dates (< submission date) are flagged, and 3+ identical DOBs use 'all dates of birth'.
    """
    from datetime import date
    import openpyxl
    import pandas as pd
    import census_config as C
    from census_builder import build_census, refine_non_enrolled_statuses
    from comparator import run_comparison
    from models import Findings, InvoiceRecord, Prospect
    from readers import RawDoc, RawTable
    from router import build_missing_information_email_parts, determine_routing
    from workbook_writer import write_marsh_sheet

    # Primary census (6 FT + 1 PT, with Emails + Hire Dates + Waived)
    pri_rows = [
        ["First Name", "Last Name", "Email", "Dependent Type", "Zipcode", "Gender", "Date of Birth", "Employment Type", "Hire Date", "Medical Tier", "Medical Plan Name"],
        ["Justin", "Alpha", "jalpha@example.com", "Self", "28205", "Male", "05/23/1987", "Full-time", "01/01/2020", "EF", "Gold 2500"],
        ["Alex", "Beta", "abeta@example.com", "Self", "28205", "Female", "06/08/1993", "Full-time", "11/16/2026", None, None],   # Hired before 12/01 -> CND (NOT WP!)
        ["Maira", "Gamma", "mgamma@example.com", "Self", "28205", "Female", "10/30/1993", "Full-time", "12/14/2026", None, None], # Future hire > 12/01 -> WP!
        ["Taylor", "Delta", "tdelta@example.com", "Self", "28205", "Female", "04/27/1993", "Full-time", "07/21/2025", "WO", None],
        ["Sam", "Epsilon", "seps@example.com", "Self", "28205", "Male", "02/02/1980", "Full-time", "01/01/2021", "WO", None],
        ["Casey", "Zeta", "czeta@example.com", "Self", "28205", "Female", "02/04/1999", "Part-time", "01/22/2019", "EE", "HSA 8300"],
    ]
    # Supplemental Dependent Census (no hire_date/salary/coverage/plan; includes triplets + stray 'Self' Alisha Stray)
    dep_rows = [
        ["First Name", "Last Name", "Relationship", "DOB", "Zip Code", "Gender"],
        ["Justin", "Alpha", "Employee", "05/23/1987", "28205", "Male"],
        ["Spouse", "Alpha", "Spouse", "07/02/1987", "28205", "Female"],
        ["TripOne", "Alpha", "Child", "12/11/2019", "28205", "Male"],
        ["TripTwo", "Alpha", "Child", "12/11/2019", "28205", "Female"],
        ["TripThree", "Alpha", "Child", "12/11/2019", "28205", "Female"],
        ["Alisha", "Stray", "Self", "11/30/1992", "28097", "Female"],
    ]
    d_pri = RawDoc(path=Path("Copy of Health insurance.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Main", df=pd.DataFrame(pri_rows))])
    d_dep = RawDoc(path=Path("Alpha Dependent Census.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Sheet1", df=pd.DataFrame(dep_rows))])

    # Pass dependent doc FIRST to verify sort ordering + non-destructive merge regardless of input order
    census, meta = build_census([d_dep, d_pri])
    refine_non_enrolled_statuses(census, reference_date=date(2026, 12, 1), waiting_days=None, waiting_rule=None)

    active_emps = [e for e in census.employees if not str(getattr(e, "disposition", "")).startswith("EXCLUDE_")]
    by_name = {e.display: e for e in active_emps}
    assert "Alisha Stray" not in by_name  # Stray Self-only row NOT injected as active/NE employee
    assert any("Alisha Stray" in n and "Please confirm" in n for n in census.census_notes)
    assert by_name["Justin Alpha"].raw_data.get("email") == "jalpha@example.com" or any(
        "jalpha@example.com" in str(v) for v in (by_name["Justin Alpha"].raw_data.get("row") or {}).values()
    )
    assert by_name["Alex Beta"].coverage == ""      # Already hired 11/16/2026, no waiting rule -> CND
    assert by_name["Maira Gamma"].coverage == "WP"  # Future hire 12/14/2026 > 12/01/2026 -> WP

    # Invoice has Justin Alpha (active), Casey Zeta (PT billed), and Fantasia Credit ($0 current / -$335.05 net retro credit)
    invs = [
        InvoiceRecord(first="Justin", last="Alpha", raw_name="ALPHA, JUSTIN", tier="FAM", plan="Gold 2500",
                      raw_plan="Gold 2500", premium=2000.0, current_premium=2000.0, total_amount=2000.0, status="Active", source="bill.pdf"),
        InvoiceRecord(first="Casey", last="Zeta", raw_name="ZETA, CASEY", tier="EE", plan="HSA 8300",
                      raw_plan="HSA 8300", premium=558.41, current_premium=558.41, total_amount=558.41, status="Active", source="bill.pdf"),
        InvoiceRecord(first="Fantasia", last="Credit", raw_name="CREDIT, FANTASIA", tier="EE", plan="HSA 8300",
                      raw_plan="HSA 8300", premium=0.0, current_premium=0.0, total_amount=-335.05, status="Active", source="bill.pdf"),
    ]
    F = Findings()
    results = run_comparison(census, invs, renewal=None, meta=meta, F=F, have_invoice=True, renewal_required=False)

    # Fantasia Credit must NOT be added as an invoice-only employee; Casey Zeta PT gets confirmation note
    assert not any(p.invoice_only and p.last == "Credit" for p in census.people)
    assert any("ZETA, CASEY" in n and "Please confirm" in n for n in F.notes)
    # Internal rr.result preserved for WO, but Marsh Col O stays clean/blank
    assert results[id(by_name["Taylor Delta"])].result == "Expected - Not Enrolled"
    out_xlsx = tmp_path / "Alpha_Marsh_WO.xlsx"
    prospect = Prospect(company="Alpha Dental", state="NC", effective_date=date(2026, 2, 1))
    wb_m = openpyxl.load_workbook(C.MARSH_TEMPLATE_PATH)
    write_marsh_sheet(wb_m["Group Info + Census"], census, prospect, results)
    wb_m.save(out_xlsx)
    wb_m.close()
    wb = openpyxl.load_workbook(out_xlsx, data_only=True)
    ws = wb["Group Info + Census"]
    rows_out = {f"{ws.cell(r, 2).value} {ws.cell(r, 3).value}": r for r in range(14, ws.max_row + 1) if ws.cell(r, 2).value}
    assert ws.cell(rows_out["Taylor Delta"], 15).value is None  # Routine unbilled WO Col O blank
    wb.close()

    # Email checks: triplets use 'all dates of birth', expired effective date (02/01/2026 < 12/09/2026), PT on invoice, Alisha Stray
    email_doc = RawDoc(path=Path("Original_Email.pdf"), ext=".pdf", text="Date: Wed, Dec 9, 2026\nCompany: Alpha Dental\n")
    routing = determine_routing(prospect)
    _, secs = build_missing_information_email_parts(
        prospect=prospect, routing=routing, findings=F, census=census,
        have_census=True, have_invoice=True, have_renewal=False,
        renewal_required=False, claims_required=False, ghq_present=False, ghq_partial=False,
        roles={"rfp": [email_doc]}, selected_invoices=[], invoice_records=invs, results=results, docs=[email_doc],
    )
    comp_txt = "\n".join(dict(secs).get("Census vs. Invoice Comparison", [])).lower()
    assert "all dates of birth are accurate" in comp_txt
    assert "already passed" in comp_txt
    assert "zeta, casey" in comp_txt
    assert "alisha stray" in comp_txt
    assert "credit, fantasia" not in comp_txt


def test_peo_dp_mar_plan_linking_waived_and_fillable_rfp_fein(tmp_path):
    """Verify generic PEO + BER + MAR + Fillable RFP upgrades (zero hardcoding):
    1. Wide-format 'Domestic Partner' preserves role='DP' (Marsh 'DP', SBU 'Partner') and matches ES cleanly.
    2. 'UHC Health FSA' / 'Educational Assistance' / 'Adoption Assistance' are filtered as non-medical;
       multi-benefit BER ancillary-only employees and Schedule A 'W' employees resolve to WO, while
       Schedule A 'I' (Seasonal) vs Full Time census stays Coverage Not Determined with a conflict note.
    3. Fillable RFP AcroForm fields past char 20,000 (With PEO / PEO Renewal Date / FEIN) are parsed
       by check_peo_status(), check_renewal_required(), and missing_fein_and_effective_date_items(),
       and an undated renewal rate schedule triggers a Renewal confirmation bullet in the email.
    4. Abbreviated MAR plan labels ('500 Deductible', 'BCA HMO South') link dynamically to full BER
       medical plans, backfilling Invoice Monthly Premium (Col R) and Renewal Premium (Col S) while
       leaving Census Monthly Premium (Col T) blank when the BER only carries $0.00 EE contribution.
    """
    from datetime import date
    import openpyxl
    import pandas as pd
    import census_config as C
    from census_builder import _is_non_medical, build_census, refine_non_enrolled_statuses
    from clarifications import missing_fein_and_effective_date_items
    from comparator import run_comparison
    from models import Findings, InvoiceRecord, Prospect, RenewalDoc
    from plan_linker import _match_plan_against_renewal
    from readers import RawDoc, RawTable
    from router import build_missing_information_email_parts, check_peo_status, check_renewal_required, determine_routing
    from workbook_writer import write_marsh_sheet, write_sbu_sheets

    # 1. Non-medical filter catches Health FSA & assistance programs
    assert _is_non_medical("UHC Health FSA", "FSA") is True
    assert _is_non_medical("Educational Assistance", "") is True
    assert _is_non_medical("Adoption Assistance", "") is True
    assert _is_non_medical("UHC Choice Plus PPO 500 (90%)", "Medical") is False

    # 2. Primary FT census + multi-benefit wide-dep BER + PEO Schedule A
    census_rows = [
        ["Employee Name", "DOB", "Gender", "Home Zip", "Work Status"],
        ["Alpha, Jordan", "04/10/1988", "M", "93065", "Full Time"],
        ["Beta, Morgan", "06/15/1990", "F", "93065", "Full Time"],
        ["Gamma, Casey", "09/20/1985", "M", "93065", "Full Time"],
        ["Delta, Riley", "11/12/1992", "F", "93065", "Full Time"],
        ["Epsilon, Quinn", "02/03/2001", "F", "93065", "Full Time"],
    ]
    ber_rows = [
        [
            "Employee Name", "Benefit Type", "Plan Name", "Coverage Tier", "Employee Contribution",
            "Dependent 1 Name", "Dependent 1 Relationship", "Dependent 1 DOB", "Dependent 1 Gender",
        ],
        ["Alpha, Jordan", "Medical", "UHC Choice Plus PPO 500 (90%)", "ES", 0.0,
         "Alpha, Taylor", "Domestic Partner", "05/12/1989", "F"],
        ["Beta, Morgan", "Medical", "Blue Shield of California HMO South", "EE", 0.0,
         None, None, None, None],
        ["Gamma, Casey", "Dental", "MetLife Dental PPO", "ES", 15.0,
         None, None, None, None],
        ["Gamma, Casey", "FSA", "UHC Health FSA", "EE", 50.0,
         None, None, None, None],
        ["Epsilon, Quinn", "Basic Life", "Group Basic Life", "EE", 0.0,
         None, None, None, None],
    ]
    sched_a_text = (
        "Schedule A\n"
        "  00 10 ALPHA, JORDAN CA 93065 38 M 10 MANAGER 8810 CA F Y 40 S $5,000.00 $5,000.00 $5,000.00 B N S 0.0 51,57\n"
        "  00 11 DELTA, RILEY CA 93065 34 F 10 ANALYST 8810 CA F Y 40 S $4,000.00 $4,000.00 $4,000.00 B N W 0.0 57,58\n"
        "  01 12 EPSILON, QUINN CA 93065 25 F 10 SEASONAL 8810 CA S N 35 H $20.00 $2,500.00 $2,500.00 B N I 0.0\n"
        "  Coverage Level: E - Employee S - Spouse C - Child K - Children F - Family I - Ineligible W - Waived\n"
    )
    rfp_tail_text = (
        ("Padding line for multi-page fillable RFP PDF form.\n" * 500)
        + "With PEO: Checked (/Yes_2)\n"
        + "If yes which PEO and time frame: Insperity 15+ years\n"
        + "PEO Renewal Date: 1/1/2027\n"
        + "FEIN Federal Employee Identification Number_2: 12-3456789\n"
    )

    c_doc = RawDoc(path=Path("Employee_Census_Report.xlsx"), ext=".xlsx", text="", tables=[RawTable(name="Detail", df=pd.DataFrame(census_rows))])
    ber_doc = RawDoc(path=Path("Benefit_Enrollment_Report.xlsx"), ext=".xlsx", text="Reported by Insperity on: 12/01/2026", tables=[RawTable(name="Detail", df=pd.DataFrame(ber_rows))])
    sa_doc = RawDoc(path=Path("Schedule A.pdf"), ext=".pdf", text=sched_a_text, tables=[])
    rfp_doc = RawDoc(path=Path("PEO_RFP_Fillable.pdf"), ext=".pdf", text=rfp_tail_text, tables=[])

    census, meta = build_census([c_doc, ber_doc])
    refine_non_enrolled_statuses(census, docs=[c_doc, ber_doc, sa_doc, rfp_doc])

    alpha = next(e for e in census.employees if e.last == "Alpha")
    gamma = next(e for e in census.employees if e.last == "Gamma")
    delta = next(e for e in census.employees if e.last == "Delta")
    epsilon = next(e for e in census.employees if e.last == "Epsilon")

    # DP preserved on wide dependent
    assert len(alpha.dependents) == 1 and alpha.dependents[0].role == "DP"
    # Ancillary-only BER (Gamma) and Schedule A W (Delta) -> WO; Schedule A I conflict (Epsilon) -> blank
    assert gamma.coverage == "WO"
    assert delta.coverage == "WO"
    assert epsilon.coverage == ""
    assert any("Coverage Level I" in str(n) for n, _ in epsilon.notes)

    # 3. PEO detection + 90-day renewal + fillable FEIN past char 20,000
    prospect = Prospect(company="Synthetic Foundation Inc", state="CA")
    is_peo, peo_name = check_peo_status(prospect, [rfp_doc, ber_doc])
    assert is_peo is True and peo_name.lower() == "insperity"

    mar = RenewalDoc(
        path="MAR_Report.xlsx",
        effective=None,
        plans=["250 Deductible", "500 Deductible", "1700 Deductible - HDHP", "50 Deductible Dental and Vision", "BCA HMO North", "BCA HMO South", "Kaiser HMO CA South"],
        current_rates={("500 Deductible", "ES"): 2168.56, ("BCA HMO South", "EE"): 742.10},
        rates={("500 Deductible", "ES"): 2471.30, ("BCA HMO South", "EE"): 815.40},
    )
    assert _match_plan_against_renewal("UHC Choice Plus PPO 500 (90%)", mar) == "500 Deductible"
    assert _match_plan_against_renewal("Blue Shield of California HMO South", mar) == "BCA HMO South"

    ren_req, ren_reason = check_renewal_required(prospect, renewal_doc=mar, docs=[rfp_doc, ber_doc])
    assert ren_req is True and "Insperity" in ren_reason
    assert not any(it.category == "MISSING_FEIN" for it in missing_fein_and_effective_date_items(prospect, docs=[rfp_doc]))

    # 4. Comparison: MAR current rate -> Col R, renewal rate -> Col S, Col T stays blank, ES+DP -> Match
    invs = [
        InvoiceRecord(first="Jordan", last="Alpha", raw_name="Alpha, Jordan", tier="ES",
                      plan="UHC Choice Plus PPO 500 (90%)", raw_plan="UHC Choice Plus PPO 500 (90%)",
                      premium=0.0, status="Active", source="Benefit_Enrollment_Report.xlsx"),
        InvoiceRecord(first="Morgan", last="Beta", raw_name="Beta, Morgan", tier="EE",
                      plan="Blue Shield of California HMO South", raw_plan="Blue Shield of California HMO South",
                      premium=0.0, status="Active", source="Benefit_Enrollment_Report.xlsx"),
    ]
    F = Findings()
    F.renewal_effective = mar.effective
    F.renewal_reason = ren_reason
    results = run_comparison(census, invs, renewal=mar, meta=meta, F=F, have_invoice=True, renewal_required=True)

    assert results[id(alpha)].result == "Match"
    assert results[id(alpha)].inv_premium == 2168.56
    assert results[id(alpha)].renewal_premium == 2471.30
    beta = next(e for e in census.employees if e.last == "Beta")
    assert results[id(beta)].inv_premium == 742.10
    assert results[id(beta)].renewal_premium == 815.40
    assert results[id(epsilon)].result == "Coverage Not Determined"

    # Marsh & SBU workbooks: DP -> 'DP' on Marsh, 'Partner' on SBU, Col T blank on $0 BER
    marsh_out = tmp_path / "Synth_Marsh.xlsx"
    wb_m = openpyxl.load_workbook(C.MARSH_TEMPLATE_PATH)
    write_marsh_sheet(wb_m["Group Info + Census"], census, prospect, results)
    wb_m.save(marsh_out)
    wb_m.close()
    wb_chk = openpyxl.load_workbook(marsh_out, data_only=True)
    ws_m = wb_chk["Group Info + Census"]
    m_rows = {f"{ws_m.cell(r, 2).value} {ws_m.cell(r, 3).value}": r for r in range(14, ws_m.max_row + 1) if ws_m.cell(r, 2).value}
    assert ws_m.cell(m_rows["Taylor Alpha"], 7).value == "DP"
    assert ws_m.cell(m_rows["Jordan Alpha"], 18).value == 2168.56
    assert ws_m.cell(m_rows["Jordan Alpha"], 19).value == 2471.30
    assert ws_m.cell(m_rows["Jordan Alpha"], 20).value is None
    wb_chk.close()

    sbu_out = tmp_path / "Synth_SBU.xlsx"
    wb_s = openpyxl.load_workbook(C.SBU_TEMPLATE_PATH)
    write_sbu_sheets(wb_s, census, prospect)
    wb_s.save(sbu_out)
    wb_s.close()
    wb_s_chk = openpyxl.load_workbook(sbu_out, data_only=True)
    ws_s = wb_s_chk["Census"]
    s_rows = {f"{ws_s.cell(r, 1).value} {ws_s.cell(r, 2).value}": r for r in range(5, ws_s.max_row + 1) if ws_s.cell(r, 1).value}
    assert ws_s.cell(s_rows["Taylor Alpha"], 3).value == "Partner"
    wb_s_chk.close()

    # Email: Renewal section present for undated MAR, Schedule A conflict present, no false Missing FEIN
    routing = determine_routing(prospect)
    _, secs = build_missing_information_email_parts(
        prospect=prospect, routing=routing, findings=F, census=census,
        have_census=True, have_invoice=True, have_renewal=True,
        renewal_required=True, claims_required=False, ghq_present=False, ghq_partial=False,
        roles={"rfp": [rfp_doc]}, selected_invoices=[], invoice_records=invs, results=results, docs=[rfp_doc, sa_doc],
    )
    sec_map = dict(secs)
    assert "Renewal" in sec_map
    assert "01/01/2027" in "\n".join(sec_map["Renewal"])
    comp_txt = "\n".join(sec_map.get("Census vs. Invoice Comparison", [])).lower()
    assert "fein" not in comp_txt
    assert "quinn epsilon" in comp_txt and "seasonal / ineligible" in comp_txt

    # 5. Live Agent-Python-First parity: simulate a census built directly by Python Sandbox
    #    (skipping build_census & refine_non_enrolled_statuses) where DP was mis-tagged as CH,
    #    ancillary-only / Schedule A 'W' employees were left blank, Schedule A 'I' had no conflict note,
    #    and py_first_invoices carried 'UHC Health FSA' + 'Client ID - 99999'.
    from models import Census, Person
    from rules.s09_s21_status_precedence import reconcile_wide_dependents_and_non_medical_plans

    live_alpha = Person("EE", "Jordan", "Alpha", dob=date(1988, 4, 10), gender="M", zip="93065",
                        coverage="ES", plan="UHC Choice Plus PPO 500 (90%)", worker_category="Full Time")
    live_dp_wrong = Person("CH", "Taylor", "Alpha", dob=date(1989, 5, 12), gender="F", zip="93065",
                           coverage="ES", plan="UHC Choice Plus PPO 500 (90%)", rel_raw="Child")
    live_dp_wrong.employee = live_alpha
    live_alpha.dependents = [live_dp_wrong]
    live_gamma = Person("EE", "Casey", "Gamma", dob=date(1985, 9, 20), gender="M", zip="93065",
                        coverage="", plan="UHC Health FSA", worker_category="Full Time")
    live_delta = Person("EE", "Riley", "Delta", dob=date(1992, 11, 12), gender="F", zip="93065",
                        coverage="", plan="", worker_category="Full Time")
    live_eps = Person("EE", "Quinn", "Epsilon", dob=date(2001, 2, 3), gender="F", zip="93065",
                      coverage="", plan="", worker_category="Full Time")
    live_census = Census(people=[live_alpha, live_dp_wrong, live_gamma, live_delta, live_eps])
    live_invs = [
        InvoiceRecord(first="Jordan", last="Alpha", raw_name="Alpha, Jordan", tier="ES",
                      plan="UHC Choice Plus PPO 500 (90%)", premium=0.0, status="Active"),
        InvoiceRecord(first="Casey", last="Gamma", raw_name="Gamma, Casey", tier="EE",
                      plan="UHC Health FSA", premium=50.0, status="Active"),
        InvoiceRecord(first="Client", last="ID - 99999", raw_name="Client ID - 99999", tier="EE",
                      plan="UHC Choice Plus PPO 500 (90%)", premium=0.0, status="Active"),
    ]
    # Add a 2nd wide dependent slot to ber_doc so Stage 4.1B treats it as multi-slot wide BER (just like Insperity BER)
    ber_rows_2 = [r + ([None, None, None, None] if i > 0 else ["Dependent 2 Name", "Dependent 2 Relationship", "Dependent 2 DOB", "Dependent 2 Gender"]) for i, r in enumerate(ber_rows)]
    ber_doc_2 = RawDoc(path=Path("Benefit_Enrollment_Report.xlsx"), ext=".xlsx", text="Reported by Insperity on: 12/01/2026", tables=[RawTable(name="Detail", df=pd.DataFrame(ber_rows_2))])

    live_stats = reconcile_wide_dependents_and_non_medical_plans(live_census, [c_doc, ber_doc_2, sa_doc], live_invs)
    assert live_dp_wrong.role == "DP"
    assert live_stats["dp_roles_synced"] == 1
    assert live_stats["inv_non_med_removed"] == 2
    assert len(live_invs) == 1 and live_invs[0].last == "Alpha"
    assert live_gamma.coverage == "WO"
    assert live_delta.coverage == "WO"
    assert live_eps.coverage == ""
    assert any("Coverage Level I" in str(n) for n, _ in live_eps.notes)
    assert any("Quinn Epsilon" in cn and "Coverage Level I" in cn for cn in live_census.census_notes)











