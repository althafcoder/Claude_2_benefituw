"""Final Deliverable Artifact Verification and Release Gating.

Performs openpyxl inspection of saved workbooks:
- Confirms required sheets, template structure, formulas, dropdowns, and formatting.
- Verifies cell data types and detects row-shift or skipped-row writer defects.
- Cigna Marsh-to-SBU reconciliation: compares every transferable subscriber and
  dependent field and relationship between finalized Marsh and SBU deliverables.
- Enforces release gating so invalid or corrupt files are never released.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
import openpyxl

import census_config as C
from .contracts import CheckResult, CheckStatus, EngineStatus, Issue, IssueSeverity, IssueType

log = logging.getLogger("census.learning_engine.output_audit")


class OutputAuditor:
    """Independent auditor for generated Excel workbooks and deliverables."""

    def __init__(self, run_id: str):
        self.run_id = run_id

    def audit_workbook(
        self,
        xlsx_path: Path,
        expected_template_type: str,  # "RAPT", "MARSH", or "SBU"
        canonical_census: Any,
    ) -> tuple[bool, list[str]]:
        """Verify saved workbook against canonical in-memory census and Section 30.15 delivery gate using openpyxl."""
        if not xlsx_path.exists():
            return False, [f"Workbook file does not exist: {xlsx_path.name}"]

        errors: list[str] = []
        try:
            from workbook_auditor import run_saved_workbook_delivery_gate
            gate_ok, gate_findings = run_saved_workbook_delivery_gate(
                xlsx_path,
                expected_template_kind=expected_template_type,
            )
            for gf in gate_findings:
                if gf.severity == "critical":
                    errors.append(f"[{gf.code or gf.category}] {gf.summary}")
        except Exception as gate_exc:
            errors.append(f"Saved-workbook delivery gate exception in {xlsx_path.name}: {gate_exc}")

        # Verify canonical included record count matches populated census rows dynamically
        try:
            wb = openpyxl.load_workbook(xlsx_path, data_only=False)
            layout = C.resolve_template_layout(wb, expected_template_type)
            ws = wb[layout["census_sheet"]]
            first_data = layout["first_data_row"]
            cc = layout["census_cols"]
            canonical_included = [
                p for p in (getattr(canonical_census, "people", None) or [])
                if not getattr(p, "is_duplicate", False)
                and not getattr(p, "invoice_only", False)
                and not str(getattr(p, "disposition", "") or "").startswith("EXCLUDE_")
            ]
            if canonical_included:
                data_rows_found = 0
                for r in range(first_data, ws.max_row + 1):
                    a_txt = str(ws.cell(r, 1).value or "").strip().lower()
                    if a_txt.startswith("instructions:"):
                        break
                    fn = str(ws.cell(r, cc["first"]).value or "").strip()
                    ln = str(ws.cell(r, cc["last"]).value or "").strip()
                    if fn or ln:
                        data_rows_found += 1
                if data_rows_found != len(canonical_included):
                    errors.append(
                        f"Row count mismatch in {xlsx_path.name}: expected {len(canonical_included)} included records, found {data_rows_found}"
                    )
            wb.close()
        except Exception as exc:
            errors.append(f"Audit exception in {xlsx_path.name}: {exc}")

        return (len(errors) == 0), errors

    def reconcile_marsh_to_sbu(
        self,
        marsh_path: Path,
        sbu_path: Path,
    ) -> tuple[bool, list[str]]:
        """Verify 100% 1-to-1 population and Section 30.15 transfer from Marsh to SBU."""
        if not marsh_path.exists():
            return False, [f"Marsh workbook does not exist: {marsh_path.name}"]
        if not sbu_path.exists():
            return False, [f"SBU workbook does not exist: {sbu_path.name}"]

        try:
            from workbook_auditor import run_saved_workbook_delivery_gate
            gate_ok, gate_findings = run_saved_workbook_delivery_gate(
                marsh_path,
                expected_template_kind="MARSH",
                sbu_path=sbu_path,
            )
            errors = [f"[{gf.code or gf.category}] {gf.summary}" for gf in gate_findings if gf.severity == "critical"]
            return (len(errors) == 0), errors
        except Exception as e:
            return False, [f"Failed reconciling Marsh to SBU: {e}"]

    def diff_against_reference(self, census: Any, reference_doc: Any) -> dict[str, Any]:
        """Compare canonical census counts/names against a reference comparison workbook
        without ingesting the reference workbook into the pipeline."""
        from classifier import detect_header
        from utils import clean

        ref_emps: set[tuple[str, str]] = set()
        ref_deps: set[tuple[str, str]] = set()
        for tbl in getattr(reference_doc, "tables", []) or []:
            df = getattr(tbl, "df", None)
            if df is None or df.empty:
                continue
            hdr = detect_header(df)
            if not hdr or "relationship" not in hdr.columns:
                continue
            fn_idx = hdr.columns.get("first_name")
            ln_idx = hdr.columns.get("last_name")
            rel_idx = hdr.columns.get("relationship")
            if fn_idx is None or ln_idx is None or rel_idx is None:
                continue
            for r_i in range(hdr.row_idx + 1, len(df)):
                row = df.iloc[r_i]
                fn = clean(row.iloc[fn_idx]).lower()
                ln = clean(row.iloc[ln_idx]).lower()
                rel = clean(row.iloc[rel_idx]).upper()
                if not (fn or ln) or rel not in {"EE", "SP", "CH", "DP"}:
                    continue
                if rel == "EE":
                    ref_emps.add((fn, ln))
                else:
                    ref_deps.add((fn, ln))

        got_emps = {
            ((getattr(e, "first", "") or "").strip().lower(), (getattr(e, "last", "") or "").strip().lower())
            for e in getattr(census, "canonical_census_employees", [])
        }
        got_deps = {
            ((getattr(d, "first", "") or "").strip().lower(), (getattr(d, "last", "") or "").strip().lower())
            for d in getattr(census, "dependents", [])
        }
        return {
            "expected_employees": len(ref_emps),
            "actual_employees": len(got_emps),
            "expected_dependents": len(ref_deps),
            "actual_dependents": len(got_deps),
            "missing_dependents": sorted(ref_deps - got_deps),
            "extra_dependents": sorted(got_deps - ref_deps),
            "match": (ref_emps == got_emps and ref_deps == got_deps),
        }

