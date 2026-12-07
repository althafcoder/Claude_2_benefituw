"""Deterministic rules for Section 10 (Census Standardization & SBU Optional Fields)."""
from .rule import (
    extract_employee_email,
    extract_employee_phone,
    populate_sbu_optional_fields,
)

__all__ = [
    "extract_employee_email",
    "extract_employee_phone",
    "populate_sbu_optional_fields",
]
