"""Tests for Fix #3: Dynamic Pre-Comparison Population Sanity Gate.

Verifies:
1. RFP/GHQ state-breakdown table headcount extraction ('# of Employees' + 'Totals' row).
2. Email narrative headcount extraction (ignoring invoice/renewal/payroll docs).
3. Clean census passes with zero issues (using Vikta 42 EE / 26 dep structure).
4. Broken census scenarios trip the gate dynamically (unassigned-dependent explosion,
   stated-headcount divergence like 103 vs 42, dependent ratio anomaly, invoice subscriber
   divergence, demographics collapse).
5. Normal minor HR variance (e.g. 42 stated vs 40 parsed) does NOT block the gate.
6. End-to-end: when a broken census is fed into `run_pipeline`, the gate blocks workbook
   generation unless LLM schema remap fixes it.
"""
from datetime import date
from pathlib import Path
import sys

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from models import Census, InvoiceRecord, Person, Prospect  # noqa: E402
from population_sanity import evaluate_population_sanity, extract_stated_headcount  # noqa: E402
from prospect import _stated_total_employees  # noqa: E402
from readers import RawDoc, RawTable  # noqa: E402


def _make_person(role="EE", first="Jane", last="Doe", dob=date(1990, 1, 1), cov="EE"):
    p = Person(role, first, last)
    p.dob = dob
    p.coverage = cov if role == "EE" else ""
    return p


def test_rfp_table_stated_total_employees_extraction():
    df = pd.DataFrame([
        ["State", "Code", "# of Employees", "Gross Annual Payroll"],
        ["Texas", "", 28, 0],
        ["California", "", 7, ""],
        ["Kentucky", "", 2, ""],
        ["Nevada", "", 2, ""],
        ["Arizona", "", 3, ""],
        ["Totals", "", 42, 0],
    ])
    doc = RawDoc(path=Path("PEO_RFP.xlsx"), ext=".xlsx", tables=[RawTable("Summary", df)])
    hit = _stated_total_employees([doc])
    assert hit == (42, "PEO_RFP.xlsx")


def test_email_headcount_extraction_ignores_non_stated_roles():
    inv_doc = RawDoc(path=Path("invoice.pdf"), ext=".pdf", text="Total of 999 employees billed.")
    email_doc = RawDoc(path=Path("Original_Email.pdf"), ext=".pdf", text="Client currently has 42 full-time employees.")
    hc, src = extract_stated_headcount(
        prospect=Prospect(),
        roles={"invoice": [inv_doc], "rfp": [email_doc]},
    )
    assert hc == 42
    assert src == "Original_Email.pdf"


def test_clean_census_passes_sanity_gate():
    c = Census()
    for i in range(42):
        c.people.append(_make_person("EE", f"Emp{i}", "Smith", cov="EE" if i < 34 else "WO"))
    for i in range(26):
        c.people.append(_make_person("CH", f"Dep{i}", "Smith"))
    pr = Prospect(stated_total_employees=42, stated_total_source="PEO_RFP.xlsx")
    invs = [InvoiceRecord(first=f"Emp{i}", last="Smith") for i in range(34)]
    rep = evaluate_population_sanity(c, prospect=pr, invoice_records=invs)
    assert rep.passed and not rep.blocked
    assert rep.critical_count == 0


def test_minor_hr_variance_does_not_block_gate():
    c = Census()
    for i in range(40):
        c.people.append(_make_person("EE", f"Emp{i}", "Smith"))
    pr = Prospect(ft_employees=42, ft_employees_source="GHQ.pdf")
    rep = evaluate_population_sanity(c, prospect=pr)
    assert rep.passed and not rep.blocked


def test_vikta_failure_signature_blocks_gate():
    """103 employees + 62 unassigned dependents against 42 stated in RFP must be blocked."""
    c = Census()
    for i in range(103):
        c.people.append(_make_person("EE", f"Emp{i}", "Smith"))
    for i in range(62):
        c.unassigned_dependents.append(_make_person("CH", f"Dep{i}", "Smith"))
    pr = Prospect(stated_total_employees=42, stated_total_source="PEO_RFP.xlsx")
    rep = evaluate_population_sanity(c, prospect=pr)
    assert rep.blocked and not rep.passed
    codes = {i.code for i in rep.issues if i.severity == "critical"}
    assert "UNASSIGNED_DEPENDENTS_SPIKE" in codes
    assert "STATED_HEADCOUNT_DIVERGENCE" in codes


def test_dependent_ratio_and_invoice_divergence_block_gate():
    c = Census()
    for i in range(6):
        c.people.append(_make_person("EE", f"Emp{i}", "Smith"))
    for i in range(25):
        c.people.append(_make_person("CH", f"Dep{i}", "Smith"))
    invs = [InvoiceRecord(first=f"Emp{i}", last="Smith") for i in range(20)]
    rep = evaluate_population_sanity(c, invoice_records=invs)
    assert rep.blocked
    codes = {i.code for i in rep.issues if i.severity == "critical"}
    assert "DEPENDENT_RATIO_ANOMALY" in codes
    assert "INVOICE_SUBSCRIBER_DIVERGENCE" in codes


def test_demographics_collapse_blocks_gate():
    c = Census()
    for i in range(10):
        c.people.append(Person("EE", "", f"Last{i}", dob=None))
    rep = evaluate_population_sanity(c)
    assert rep.blocked
    assert any(i.code == "DEMOGRAPHICS_COLLAPSE" for i in rep.issues)


def test_validator_enforces_population_sanity_gate():
    from learning_engine.validator import UnderwritingValidator
    from learning_engine.contracts import CheckStatus
    from models import Findings
    from router import RoutingDecision

    val = UnderwritingValidator("test_hash")
    bad = Census()
    for i in range(103):
        bad.people.append(_make_person("EE", f"Emp{i}", "Smith"))
    for i in range(62):
        bad.unassigned_dependents.append(_make_person("CH", f"Dep{i}", "Smith"))
    pr = Prospect(stated_total_employees=42, stated_total_source="PEO_RFP.xlsx")
    bad.population_sanity = evaluate_population_sanity(bad, prospect=pr)
    routing = RoutingDecision(carrier="Cigna", state="TX", is_florida=False)
    report = val.validate_full_pipeline(
        prospect=pr, routing=routing, census=bad, selected_invoices=[],
        renewal=None, ren_required=False, claims_required=False,
        findings=Findings(), results={}, roles={},
    )
    gate_checks = [ch for ch in report.checks if ch.rule_id == "RULE_POPULATION_SANITY_GATE"]
    assert len(gate_checks) == 1
    assert gate_checks[0].status == CheckStatus.BLOCKED
    assert any(iss.issue_id == "ISSUE_POPULATION_SANITY_BLOCKED" for iss in report.issues)


def test_ft_only_census_confirmed_by_invoice_or_declared_pt_is_not_blocked():
    # Case A: GHQ states 64 total payroll (4 FT + 60 PT), census lists 4 FT, invoice bills 5 subscribers
    census = Census(people=[_make_person("EE", f"Emp{i}", "Smith", cov="EE") for i in range(4)])
    pr = Prospect(stated_total_employees=64, stated_total_source="Submission Blueprint (GHQ/RFP/Email)")
    invs = [InvoiceRecord(first=f"Emp{i}", last="Smith", plan="FL Blue", tier="EE") for i in range(5)]
    rep = evaluate_population_sanity(census, prospect=pr, invoice_records=invs)
    assert not rep.blocked
    assert any(i.code == "STATED_HEADCOUNT_DIVERGENCE" and i.severity == "warning" for i in rep.issues)

    # Case B: GHQ also explicitly states pt_employees=60 -> total 4 + 60 = 64 matches stated_total_employees
    pr2 = Prospect(stated_total_employees=64, pt_employees=60, stated_total_source="GHQ")
    rep2 = evaluate_population_sanity(census, prospect=pr2, invoice_records=[])
    assert not rep2.blocked


def test_clean_small_census_vs_stale_pivot_headcount_warns_without_blocking():
    """Live regression (Brown Insurance Group): 4 demographically clean employees with 0 unassigned
    dependents vs stale template pivot figure (45) must emit a warning, NOT withhold Excel."""
    from prospect import _text_fill
    import pandas as pd

    # 1. Verify Fix #1: AcroForm 'Total  EE: 4' wins and stale census .xlsm pivot '45' is ignored
    rfp_doc = RawDoc(
        path=Path("Integrity RFP-Brown Insurance Group.pdf"),
        ext=".pdf",
        tables=[],
        text="--- [INTERACTIVE FORM FIELDS] ---\nLegal Company Name: Brown Insurance Group, Inc.\nTotal  EE: 4\n",
    )
    stale_pivot = pd.DataFrame([["Full-time Employees", "", 45]])
    census_xlsm = RawDoc(
        path=Path("Updated IntegrityPEO Census.xlsm"),
        ext=".xlsm",
        tables=[RawTable("Summary", stale_pivot)],
        text="",
    )
    merged: dict = {}
    _text_fill(merged, primary_docs=[rfp_doc], fallback_docs=[census_xlsm])
    assert merged.get("ft_employees") == 4
    assert merged.get("ft_employees_source") == "Integrity RFP-Brown Insurance Group.pdf"

    # Even if RFP lacked Total EE, stale pivot inside census .xlsm must NOT set ft_employees=45
    merged2: dict = {}
    _text_fill(merged2, primary_docs=[], fallback_docs=[census_xlsm])
    assert merged2.get("ft_employees") is None

    # 2. Verify Fix #2: Structurally clean 4-EE census vs 45 stated headcount -> warning, not blocked
    emps = [_make_person("EE", f"Emp{i}", "Brown", cov="EE") for i in range(4)]
    for e in emps:
        e.gender = "M"
    census = Census(people=emps)
    pr_stale = Prospect(ft_employees=45, ft_employees_source="Stale_Pivot.xlsm")
    rep = evaluate_population_sanity(census, prospect=pr_stale, invoice_records=[])
    assert not rep.blocked
    assert any(i.code == "STATED_HEADCOUNT_DIVERGENCE" and i.severity == "warning" for i in rep.issues)



