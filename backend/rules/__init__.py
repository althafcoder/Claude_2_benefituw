"""Modular section-wise business rules engine.

Each instruction section converted from LLM-only interpretation to deterministic
Python lives in its own sub-package `backend/rules/sNN_<name>/` with:
  - `rule.py`      : pure, deterministic rule implementation
  - `test_rule.py` : unit + golden-case regression tests

`manifest.py` is the single declarative registry tying Sections 1..33 to their
`.md` instruction files, pipeline stages, and Python modules.
"""
from .manifest import (
    SECTIONS,
    STAGE_SECTIONS,
    SectionSpec,
    get_section_spec,
    get_stage_files,
    get_stage_section_ids,
    list_code_sections,
)

__all__ = [
    "SECTIONS",
    "STAGE_SECTIONS",
    "SectionSpec",
    "get_section_spec",
    "get_stage_files",
    "get_stage_section_ids",
    "list_code_sections",
]
