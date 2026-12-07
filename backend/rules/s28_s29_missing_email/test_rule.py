"""Unit & golden-case regression tests for Section 28 & Section 29 Missing Information Email."""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s28_s29_missing_email import (
    AUTHORIZED_EMAIL_SECTIONS,
    audit_email_compliance,
    filter_and_normalize_email_sections,
)


def test_removes_unauthorized_census_clarification_heading_and_duplicates():
    """Golden cases 07_inspired_beauty, 06_mechanical_comfort, 10_york_ie."""
    raw = [
        ("SBC", ["Please provide complete SBCs for each currently enrolled medical plan:", "AETNA EPO 0-100 45-65 NE"]),
        ("Census Clarification", [
            "Please provide the carrier SBCs for AETNA EPO 0-100 45-65 NE.",
            "Legal Entity Mismatch: The submission identifies the prospect legal entity as York IE Inc, whereas the submitted census list Headquarters Adress.",
            "Missing SIC Code: The 4-digit Standard Industrial Classification (SIC) code was not provided.",
            "SIC/NAICS code is not provided. Please provide the SIC or NAICS code.",
            "Headcount: the GHQ shows 48 full-time employees, but the census lists 45. Please confirm the eligible employee count.",
            "Headcount check: the census lists 45 employees while GHQ shows 48. Please confirm eligible employee count.",
        ]),
    ]
    cleaned = filter_and_normalize_email_sections(raw, is_florida=False)
    headings = [h for h, _ in cleaned]
    assert all(h in AUTHORIZED_EMAIL_SECTIONS for h in headings)
    assert "Census Clarification" not in headings
    assert headings == ["SBC", "Census vs. Invoice Comparison"]

    comp_items = dict(cleaned)["Census vs. Invoice Comparison"]
    # Bogus Headquarters Adress dropped, duplicate SBC dropped, duplicate SIC & headcount deduped -> exactly 2 items!
    assert len(comp_items) == 2
    assert any("SIC" in x for x in comp_items)
    assert any("Headcount" in x for x in comp_items)
    assert audit_email_compliance("Medical Submission Missing Information - York IE Inc", cleaned, is_florida=False) == []


def test_vaneesa_locked_file_not_duplicated_as_missing():
    """Golden case 09_vaneesa: §28.3 Document Access & §29 Rule #3."""
    raw = [
        ("Document Access", ["Password required to open 381 Bam Bam-Team Oney Companies November 2026.xls was not found in submission sources."]),
        ("Census Clarification", [
            "Please provide the '381 Bam Bam-Team Oney Companies November 2026.xls' invoice listed as attachment 10 in the submission email. It was not included in the folder.",
            "Please provide the gender and home ZIP code for Chris Ramkalawan.",
        ]),
    ]
    cleaned = filter_and_normalize_email_sections(raw, is_florida=True)
    comp = dict(cleaned)["Census vs. Invoice Comparison"]
    assert len(comp) == 1
    assert "Chris Ramkalawan" in comp[0]


def test_buffalo_and_blueprint_suppress_wp_ne_and_bogus_ef_noise():
    """Golden cases 04_buffalo_society & 05_blueprint."""
    raw = [
        ("Census vs. Invoice Comparison", [
            "Lauren Barnett: She is not billed for medical on the November 2026 Benefit Invoice.",
            "Patrick Braun (hired 10/21/2026): No medical election is on file. Please confirm whether he will enroll (plan and tier) or waive when he becomes eligible on 11/01/2026.",
            "Elyssa Garcia: There are no benefit eligibility or enrollment records for this employee. Please confirm whether they are part-time or otherwise not eligible for medical coverage.",
        ]),
        ("Census Clarification", [
            "Kathryn Leacock: census Medical Tier code 'EF (family; FAM in RAPT)' is not a standard coverage option.",
            "Elizabeth Anderson: census Medical Tier was left blank (coverage type not provided).",
        ]),
    ]
    cleaned = filter_and_normalize_email_sections(raw, is_florida=False)
    comp = dict(cleaned)["Census vs. Invoice Comparison"]
    assert len(comp) == 2
    assert any("Lauren Barnett" in x for x in comp)
    assert any("Elizabeth Anderson" in x for x in comp)


def test_virgin_group_suppresses_missing_invoice_boilerplate_and_cigna_omits_ghq():
    """Golden cases 06_mechanical_comfort & 08_southwest_env."""
    raw = [
        ("GHQ", ["GHQ is incomplete."]),
        ("Census vs. Invoice Comparison", [
            "Current medical invoice or Benefit Enrollment Register was not provided. Full census versus invoice comparison could not be completed.",
            "Proposed effective date conflict: GHQ shows 2027-01-01, RFP says February.",
        ]),
    ]
    cleaned = filter_and_normalize_email_sections(raw, is_florida=False, is_virgin=True)
    assert "GHQ" not in dict(cleaned)
    comp = dict(cleaned)["Census vs. Invoice Comparison"]
    assert len(comp) == 1
    assert "effective date" in comp[0].lower()
