"""Unit & golden-case regression tests for Section 22 Prospect Information Sanitization."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rules.s22_prospect_info import (
    format_zip5,
    is_form_label_artifact,
    is_toll_free_or_carrier_phone,
    sanitize_prospect_info,
)


def test_vaneesa_rejects_fl_blue_800_phone_and_normalizes_zip():
    p = SimpleNamespace(
        contact_phone="1-800-352-2583",
        contact_name="TITLE:",
        contact_title="",
        city="Windermere",
        address="4750 The Grove Drive Suite 290",
        zip_code="34786-8427",
    )
    sanitize_prospect_info(p)
    assert p.contact_phone == ""
    assert p.contact_name == ""
    assert p.zip_code == "34786"


def test_rejects_headquarters_adress_and_blueprint_digit_artifact():
    assert is_form_label_artifact("Headquarters Adress") is True
    assert is_form_label_artifact("TITLE:") is True
    assert is_form_label_artifact("E-MAIL:") is True
    assert is_form_label_artifact("6") is True
    assert is_form_label_artifact("York IE Inc") is False
    assert is_toll_free_or_carrier_phone("1-800-352-2583") is True
    assert is_toll_free_or_carrier_phone("(407) 555-1234") is False
    assert format_zip5("33770-3763") == "33770"
