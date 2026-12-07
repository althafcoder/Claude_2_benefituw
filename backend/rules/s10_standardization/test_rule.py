"""Unit & golden-case regression tests for Section 10 Standardization."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s10_standardization import extract_employee_email, populate_sbu_optional_fields


def test_buffalo_society_employee_email_preserved_for_sbu():
    """Golden case 04_buffalo_society: CSV Email column populates emp.raw_data['email']."""
    headers = ["Family Identifier", "Username", "First Name", "Last Name", "Email", "Dependent Type"]
    raw_row = {0: "amirhabdallah@gmail.com", 2: "Amir", 3: "Abdallah", 4: "amirhabdallah@gmail.com", 5: "Self"}
    assert extract_employee_email(raw_row, headers) == "amirhabdallah@gmail.com"

    emp = SimpleNamespace(role="EE", raw_data={"row": raw_row, "headers": headers})
    populate_sbu_optional_fields(emp)
    assert emp.raw_data["email"] == "amirhabdallah@gmail.com"

    # Dependents must NOT receive employee email
    dep = SimpleNamespace(role="SP", raw_data={"row": raw_row, "headers": headers})
    populate_sbu_optional_fields(dep)
    assert "email" not in dep.raw_data


def test_dependent_or_broker_email_column_ignored():
    headers = ["First Name", "Broker Email", "Dependent Email", "Email"]
    raw_row = {1: "broker@agency.com", 2: "spouse@home.com", 3: "emp@company.com"}
    assert extract_employee_email(raw_row, headers) == "emp@company.com"


def test_work_email_preferred_over_personal_email():
    """Golden Set 2 case s2_04_united_community: PERSONAL E-MAIL precedes WORK E-MAIL."""
    headers = ["NAME", "PERSONAL E-MAIL", "WORK E-MAIL", "HOME PHONE", "WORK PHONE"]
    raw_row = {1: "dcac912@gmail.com", 2: "daniela.arboleda@uccnewark.org"}
    assert extract_employee_email(raw_row, headers) == "daniela.arboleda@uccnewark.org"

    # Fallback to Personal Email when Work Email is blank
    raw_row_no_work = {1: "personal@gmail.com", 2: ""}
    assert extract_employee_email(raw_row_no_work, headers) == "personal@gmail.com"


def test_split_full_name_handles_double_comma_suffix():
    from utils import split_full_name
    assert split_full_name("RYAN, JR., FREDERICK J.") == ("FREDERICK J.", "RYAN JR.")
    assert split_full_name("SMITH, JOHN A") == ("JOHN A", "SMITH")
