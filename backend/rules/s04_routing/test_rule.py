"""Unit & golden-case regression tests for Section 4 Prospect State & Routing."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s04_routing import extract_state_from_acroform_and_text


def test_karvid_extracts_wa_state_from_acroform_after_blank_template_lines():
    """Golden case s2_02_karvid_partners: blank template 'State: _______' followed by AcroForm 'State: WA'."""
    rfp_text = (
        "City: ________________________ State: ___________ Zip: ____________\n"
        "© 2025 Centerstone Insurance and Financial Services, LLC. California License No. 0639679.\n"
        "--- [ACROFORM FILLABLE FIELDS] ---\n"
        "Company Name: Karvid Partners II, LLC\n"
        "City: Kingston\n"
        "State: WA\n"
        "Zip: 98346\n"
    )
    doc = SimpleNamespace(name="CRC_PEO_RFP_Karvid_Partners_II_DRAFT (1).pdf", text=rfp_text)
    st, csz = extract_state_from_acroform_and_text([doc])
    assert st == "WA"
    assert csz == "Kingston, WA 98346"


def test_ignores_blank_underscores_and_extracts_full_state_name():
    doc = SimpleNamespace(
        name="Prospect_RFP.pdf",
        text="State: _________\nBusiness State: Washington\n",
    )
    st, _ = extract_state_from_acroform_and_text([doc])
    assert st == "WA"
