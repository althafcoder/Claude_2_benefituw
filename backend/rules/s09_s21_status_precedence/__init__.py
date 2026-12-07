"""Deterministic rules for Section 9 (Population/Status Precedence) & Section 21 (WP/NE/WO/RC)."""
from .rule import (
    ACTIVE_TIER_CODES,
    NON_ENROLLED_CODES,
    deduplicate_employees_by_name_dob,
    detect_explicit_non_enrollment,
    enforce_non_enrolled_workbook_fields,
    filter_absent_from_authoritative_ft_pt_roster,
    is_non_enrollment_plan_text,
    is_non_person_legend_name,
    is_sbu_waived,
    resolve_blank_coverage_status,
    resolve_dependent_display_coverage,
    should_block_sparse_pdf_new_employee,
    sync_dependent_coverage_tiers,
)

__all__ = [
    "ACTIVE_TIER_CODES",
    "NON_ENROLLED_CODES",
    "deduplicate_employees_by_name_dob",
    "detect_explicit_non_enrollment",
    "enforce_non_enrolled_workbook_fields",
    "filter_absent_from_authoritative_ft_pt_roster",
    "is_non_enrollment_plan_text",
    "is_non_person_legend_name",
    "is_sbu_waived",
    "resolve_blank_coverage_status",
    "resolve_dependent_display_coverage",
    "should_block_sparse_pdf_new_employee",
    "sync_dependent_coverage_tiers",
]
