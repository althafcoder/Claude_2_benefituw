"""Single declarative manifest of all 33 instruction sections and pipeline stage scopes.

The 33 `.md` files in `backend/instructions/<newest section folder>/` are the
business-rule single source of truth. This manifest maps every section to:
- its execution mode (`code`, `llm`, or `hybrid`),
- the pipeline stages that need it,
- its deterministic Python module path (once converted to `backend/rules/sNN_*/`),
- and tight stage -> section-number slices so no LLM call ever receives all 269 KB.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SectionSpec:
    section_id: int
    slug: str
    title: str
    mode: str  # "code" | "llm" | "hybrid"
    module: str | None = None
    depends_on: tuple[int, ...] = ()


# Complete 1..33 section registry matching `New instructions section wise-04-12-2026/`.
SECTIONS: dict[int, SectionSpec] = {
    1:  SectionSpec(1,  "precedence",         "Controlling Precedence and Dynamic Rule Engine", "hybrid"),
    2:  SectionSpec(2,  "workflow",           "Unified Workflow and Deliverables",              "code"),
    3:  SectionSpec(3,  "isolation",          "Current Prospect Isolation and Reset Logic",     "code"),
    4:  SectionSpec(4,  "routing",            "Prospect State, Carrier, and Template Routing",  "code",
                    module="rules.s04_routing", depends_on=(1,)),
    5:  SectionSpec(5,  "group_type",         "Group Type and Document Applicability",          "hybrid", depends_on=(4,)),
    6:  SectionSpec(6,  "doc_review",         "Complete Document Review and Source Use",        "llm"),
    7:  SectionSpec(7,  "ghq",                "GHQ Rules",                                      "llm",    depends_on=(5,)),
    8:  SectionSpec(8,  "census_source",      "Census Source Review, Creation, and Template",   "hybrid", depends_on=(4, 6)),
    9:  SectionSpec(9,  "census_population",  "Census Population, Medical Filtering, Status",   "code",
                    module="rules.s09_s21_status_precedence", depends_on=(1, 8)),
    10: SectionSpec(10, "standardization",    "Census Standardization and Required Fields",     "code",
                    module="rules.s10_standardization", depends_on=(8, 9)),
    11: SectionSpec(11, "invoice_selection",  "Invoice - BER Selection, Acceptability, Recency","hybrid", depends_on=(6,)),
    12: SectionSpec(12, "sbc_review",         "SBC Requirement and Review",                     "llm",    depends_on=(5, 6)),
    13: SectionSpec(13, "renewal_handling",   "Renewal Applicability and Handling",             "code",
                    module="rules.s19_premiums", depends_on=(5, 11)),
    14: SectionSpec(14, "rate_sheet",         "Rate Sheet Requirement",                         "hybrid", depends_on=(5, 13)),
    15: SectionSpec(15, "claims_review",      "Claims Requirement and Claims Review",           "hybrid", depends_on=(5, 6)),
    16: SectionSpec(16, "census_vs_invoice",  "Census Versus Invoice - BER Comparison",         "code",
                    module="rules.s16_census_vs_invoice", depends_on=(9, 11, 21)),
    17: SectionSpec(17, "tier_dependent",     "Coverage Tier and Dependent Validation",         "code",   depends_on=(9, 10)),
    18: SectionSpec(18, "match_pct",          "Match Percentage and Critical Formatting",       "code",   depends_on=(16,)),
    19: SectionSpec(19, "premiums",           "Current and Renewal Premium Population",         "code",
                    module="rules.s19_premiums", depends_on=(13, 16, 20, 21)),
    20: SectionSpec(20, "plan_logic",         "Most Used Plan Logic",                           "code",
                    module="rules.s20_plan_resolution", depends_on=(12, 16, 21)),
    21: SectionSpec(21, "wp_ne_wo_rc",        "WP, NE, WO, and RC Status Handling",             "code",
                    module="rules.s09_s21_status_precedence", depends_on=(1, 9)),
    22: SectionSpec(22, "prospect_info",      "Prospect Information Population in the Census",  "code",
                    module="rules.s22_prospect_info", depends_on=(4, 7)),
    23: SectionSpec(23, "summary_sheet",      "Summary Sheet and Workbook Management Review",   "code",   depends_on=(16, 19, 21)),
    24: SectionSpec(24, "marsh_to_sbu",       "Cigna Marsh-to-SBU Reconciliation",              "code",   depends_on=(9, 10, 21)),
    25: SectionSpec(25, "missing_docs",       "Missing-Document Scenarios",                     "code",   depends_on=(5, 11, 12, 13, 14, 15)),
    26: SectionSpec(26, "cross_doc",          "Cross-Document Validation",                      "code",   depends_on=(11, 13, 16)),
    27: SectionSpec(27, "uw_readiness",       "Internal Underwriting Readiness Classification", "code",   depends_on=(25, 26)),
    28: SectionSpec(28, "missing_email",      "Missing Information Email",                      "hybrid",
                    module="rules.s28_s29_missing_email", depends_on=(25, 27, 29)),
    29: SectionSpec(29, "false_positive",     "False-Positive Prevention Test for Email Items", "code",
                    module="rules.s28_s29_missing_email", depends_on=(25, 26)),
    30: SectionSpec(30, "release_gate",       "Unified Pre-Output Audit and Release Gate",      "code",   depends_on=(16, 19, 21, 23, 29)),
    31: SectionSpec(31, "final_output",       "Final Output Behavior",                          "code",   depends_on=(30,)),
    32: SectionSpec(32, "reconciliation_ext", "Cross-Document Ingestion & Reconciliation",      "hybrid", depends_on=(1, 6, 16)),
    33: SectionSpec(33, "copilot_controls",   "Operational Automation and Delivery Controls",   "hybrid", depends_on=(1, 30)),
}


# Tight, minimal stage -> section slices so every LLM call receives ONLY its required sections.
# No stage loads all 33 files (~269 KB).
STAGE_SECTIONS: dict[str, tuple[int, ...]] = {
    # Document classification (~35 KB vs 269 KB -> -87%)
    "classify": (5, 6, 11, 12, 13, 14, 15),
    # Whole-submission intake blueprint (~125 KB vs 269 KB -> -54%)
    "blueprint": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 21, 32),
    # Post-generation workbook & email audit (~130 KB vs 269 KB -> -52%)
    "audit": (1, 2, 3, 4, 11, 13, 14, 18, 21, 23, 25, 28, 29, 30, 32),
    # Focused extraction stages (no redundant §30/§31 bloat)
    "prospect": (1, 2, 3, 4, 5, 7, 22, 28, 29),
    "census": (1, 6, 8, 9, 10, 17, 21, 24, 32),
    "invoice": (1, 5, 11, 12, 16, 18, 19, 20, 32),
    "renewal": (1, 13, 14, 19, 20, 25, 26),
}


def get_stage_section_ids(stage: str) -> tuple[int, ...]:
    """Return the exact tuple of section numbers required for a pipeline stage."""
    return STAGE_SECTIONS.get((stage or "").strip().lower(), ())


def get_section_spec(section_id: int) -> SectionSpec | None:
    return SECTIONS.get(section_id)


def list_code_sections() -> list[SectionSpec]:
    """Return all sections that currently have a deterministic Python module implemented."""
    return [spec for spec in SECTIONS.values() if spec.module]


def get_stage_files(stage: str, section_files: dict[int, Path]) -> list[Path]:
    """Resolve the ordered list of section `.md` files for a given stage."""
    target = set(get_stage_section_ids(stage))
    if not target:
        return [section_files[n] for n in sorted(section_files)]
    return [section_files[n] for n in sorted(section_files) if n in target]
