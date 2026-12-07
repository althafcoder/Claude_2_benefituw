"""Deterministic rules for Section 28 (Missing Information Email) & Section 29 (False-Positive Prevention)."""
from .rule import (
    AUTHORIZED_EMAIL_SECTIONS,
    audit_email_compliance,
    filter_and_normalize_email_sections,
    is_virgin_group_submission,
    passes_false_positive_test,
)

__all__ = [
    "AUTHORIZED_EMAIL_SECTIONS",
    "audit_email_compliance",
    "filter_and_normalize_email_sections",
    "is_virgin_group_submission",
    "passes_false_positive_test",
]
