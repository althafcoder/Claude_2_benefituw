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



