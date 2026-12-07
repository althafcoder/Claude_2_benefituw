"""Deterministic rules for Section 22 (Prospect Information Population & Sanitization)."""
from .rule import (
    format_zip5,
    is_form_label_artifact,
    is_toll_free_or_carrier_phone,
    sanitize_prospect_info,
)

__all__ = [
    "format_zip5",
    "is_form_label_artifact",
    "is_toll_free_or_carrier_phone",
    "sanitize_prospect_info",
]
