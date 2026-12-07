"""
Post-Generation Workbook Auditor (Deterministic Cross-Check + Scoped LLM Semantic Review).

Architecture (closing the final accuracy gap vs. end-to-end reasoning agents):
  1. **Output Snapshot Builder (`build_workbook_audit_snapshot`)**:
     Reads the ALREADY-SAVED Excel deliverable(s) (Marsh or RAPT, plus SBU if present) and
     Missing Information Email, extracting:
       - Group Info / Prospect header block (every label -> value pair)
       - Every column's header, non-empty count, distinct count, and representative sample values
       - Representative rows + ALL edge-case rows (waived/WP/NE, invoice-only, mismatched, noted)
       - Complete Summary Sheet (all sections, formulas, numbers, notes, audit counts, exceptions)
       - SBU deliverable counts & Company Info block
       - Source submission ground-truth digest (document roles, printed invoice totals/group #,
         PEO/renewal metadata, Blueprint facts)
  2. **Deterministic Pre-Audit Checks (`run_deterministic_output_audit`)**:
     Runs always (even offline, <10ms, zero false positives) to catch structural output defects:
       - Group Info PEO vs Summary renewal-explanation contradictions
       - Column header vs value semantic mismatch (e.g. Subscriber IDs under "Invoice Group #")
       - Blank medical plan names when a single medical SBC / Benefit Highlights PDF exists
       - Blank Marsh dependent coverage when subscriber has active coverage
       - Summary Census Audit counts vs actual rows written on the Census worksheet
       - Invoice-only rows leaking into Census underwriting columns (A-J) or SBU workbook
       - Reconciliation total math vs printed invoice Total Amount Due
  3. **Scoped LLM Semantic Audit (`run_llm_workbook_audit`)**:
     One compact, cached, Anthropic-strict JSON Schema LLM call comparing the generated output
     snapshot against source facts to catch any subtle, previously unseen semantic contradiction,
     missing available source detail, ancillary leakage/erasure, or false Missing Info request.
     Every finding must be grounded with both `output_location` and `source_evidence`.
  4. **Safe Non-Destructive Summary Patching (`apply_safe_workbook_patches`)**:
     Never touches underwriting columns (A-L). Applies only provably safe Summary-sheet text
     repairs (e.g., fixing a contradicted PEO/renewal explanation) and appends a concise
     `Post-Generation QA Audit` section to `Summary` only when unresolved critical/high issues exist.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
from typing import Any, Optional

import openpyxl

from utils import clean

log = logging.getLogger("census.workbook_auditor")

VALID_SEVERITIES = ("critical", "high", "medium", "low")
VALID_CATEGORIES = (
    "internal_contradiction",
    "column_heading_mismatch",
    "missing_source_detail",
    "non_medical_leakage_or_erasure",
    "financial_reconciliation",
    "population_or_dependent_integrity",
    "missing_info_email_accuracy",
    "other",
)

# Anthropic-strict JSON Schema (additionalProperties=False on every object, explicit required keys, anyOf for nullables)
AUDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["overall_status", "confidence_summary", "findings", "safe_summary_patches", "repair_actions"],
    "properties": {
        "overall_status": {"type": "string", "enum": ["passed", "warnings", "failed"]},
        "confidence_summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "severity", "category", "output_location",
                    "source_evidence", "summary", "recommended_fix",
                ],
                "properties": {
                    "severity": {"type": "string", "enum": list(VALID_SEVERITIES)},
                    "category": {"type": "string", "enum": list(VALID_CATEGORIES)},
                    "output_location": {"type": "string"},
                    "source_evidence": {"type": "string"},
                    "summary": {"type": "string"},
                    "recommended_fix": {"type": "string"},
                },
            },
        },
        "safe_summary_patches": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["summary_row", "old_substring", "new_text", "reason"],
                "properties": {
                    "summary_row": {"type": "integer"},
                    "old_substring": {"type": "string"},
                    "new_text": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
        "repair_actions": {
            "type": "object",
            "additionalProperties": False,
            "required": ["exclude_employees", "status_overrides", "dependent_links", "field_fixes"],
            "properties": {
                "exclude_employees": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["person_name", "reason"],
                        "properties": {
                            "person_name": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                    },
                },
                "status_overrides": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["person_name", "coverage", "cobra", "reason"],
                        "properties": {
                            "person_name": {"type": "string"},
                            "coverage": {
                                "type": "string",
                                "enum": ["EE", "ES", "EC", "FAM", "WO", "WP", "NE", "RC"],
                            },
                            "cobra": {"type": "string", "enum": ["", "Y", "N"]},
                            "reason": {"type": "string"},
                        },
                    },
                },
                "dependent_links": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["dependent_name", "subscriber_name", "reason"],
                        "properties": {
                            "dependent_name": {"type": "string"},
                            "subscriber_name": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                    },
                },
                "field_fixes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["person_name", "gender", "dob", "zip", "cobra", "reason"],
                        "properties": {
                            "person_name": {"type": "string"},
                            "gender": {"type": "string", "enum": ["", "M", "F"]},
                            "dob": {"type": "string"},
                            "zip": {"type": "string"},
                            "cobra": {"type": "string", "enum": ["", "Y", "N"]},
                            "reason": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}


@dataclass
class AuditFinding:
    severity: str
    category: str
    output_location: str
    source_evidence: str
    summary: str
    recommended_fix: str = ""
    source: str = "deterministic"  # "deterministic" | "llm"
    code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "category": self.category,
            "output_location": self.output_location,
            "source_evidence": self.source_evidence,
            "summary": self.summary,
            "recommended_fix": self.recommended_fix,
            "source": self.source,
            "code": self.code,
        }


@dataclass
class SafeSummaryPatch:
    summary_row: int
    old_substring: str
    new_text: str
    reason: str
    applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary_row": self.summary_row,
            "old_substring": self.old_substring,
            "new_text": self.new_text,
            "reason": self.reason,
            "applied": self.applied,
        }


@dataclass
class WorkbookAuditReport:
    overall_status: str = "passed"  # "passed" | "warnings" | "failed"
    llm_executed: bool = False
    confidence_summary: str = ""
    findings: list[AuditFinding] = field(default_factory=list)
    patches_applied: list[SafeSummaryPatch] = field(default_factory=list)
    repair_actions: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    repair_pass_applied: bool = False

    @property
    def critical_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "critical")

    @property
    def high_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "high")

    @property
    def passed(self) -> bool:
        return self.critical_count == 0 and self.high_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "passed": self.passed,
            "llm_executed": self.llm_executed,
            "confidence_summary": self.confidence_summary,
            "critical_count": self.critical_count,
            "high_count": self.high_count,
            "total_findings": len(self.findings),
            "findings": [f.to_dict() for f in self.findings],
            "patches_applied": [p.to_dict() for p in self.patches_applied],
            "repair_actions": self.repair_actions,
            "repair_pass_applied": self.repair_pass_applied,
        }

    def format_text(self) -> str:
        header = (
            f"POST-GENERATION WORKBOOK AUDIT | Status={self.overall_status.upper()} | "
            f"Findings={len(self.findings)} (Critical={self.critical_count}, High={self.high_count}) | "
            f"LLM_Audit={'YES' if self.llm_executed else 'OFFLINE_DETERMINISTIC_ONLY'}"
        )
        lines = [header]
        if self.confidence_summary:
            lines.append(f"  Summary: {self.confidence_summary}")
        if not self.findings:
            lines.append("  - No post-generation defects detected.")
        for f in self.findings:
            lines.append(
                f"  - [{f.severity.upper()}/{f.source}] ({f.category}) @ {f.output_location}: {f.summary}"
            )
            if f.source_evidence:
                lines.append(f"      Evidence: {f.source_evidence}")
            if f.recommended_fix:
                lines.append(f"      Fix: {f.recommended_fix}")
        for p in self.patches_applied:
            if p.applied:
                lines.append(f"  * [AUTO-PATCH APPLIED] Summary Row {p.summary_row}: {p.reason}")
        return "\n".join(lines)


# ------------------------------------------------------ Snapshot Extraction -
_NON_MED_DOC_RE = re.compile(
    r"(?:^|[^a-z0-9])(dental|vision|vsp|eyemed|life|ad&?d|std|ltd|accident|critical|hospital|ancillary)(?:$|[^a-z0-9])",
    re.I,
)


def _cell_str(v: Any) -> str:
    if v is None:
        return ""
    if hasattr(v, "strftime"):
        try:
            return v.strftime("%Y-%m-%d")
        except Exception:
            pass
    return clean(v)


def _read_workbook_structure(workbook_path: Path) -> dict[str, Any]:
    """Read the saved Marsh or RAPT workbook dynamically into a compact structured dictionary."""
    import census_config as C

    wb = openpyxl.load_workbook(workbook_path, data_only=False)
    sheet_names = list(wb.sheetnames)
    layout = C.resolve_template_layout(wb)
    is_marsh = layout["template_kind"] == "MARSH"
    ws_census = wb[layout["census_sheet"]]
    sum_name = layout.get("summary_sheet")
    ws_sum = wb[sum_name] if (sum_name and sum_name in sheet_names) else None

    header_row = layout["header_row"]
    first_data_row = layout["first_data_row"]
    cc = layout["census_cols"]
    comp_cols = layout["comp_cols"]

    # 1. Group Info / Prospect block (rows above header_row)
    group_info: dict[str, str] = {}
    if is_marsh:
        for r in range(1, min(header_row, 12)):
            for lc, vc in ((1, 2), (4, 5), (7, 8)):
                lbl = _cell_str(ws_census.cell(r, lc).value).rstrip(":")
                val = _cell_str(ws_census.cell(r, vc).value)
                if lbl:
                    group_info[lbl] = val
    else:
        from openpyxl.cell.cell import MergedCell
        for r in range(1, header_row):
            for c_i in range(1, 11):
                cell = ws_census.cell(r, c_i)
                if isinstance(cell, MergedCell):
                    continue
                lbl = _cell_str(cell.value)
                if lbl and (lbl.endswith(":") or lbl.lower() in {
                    "company", "group name", "proposed effective date", "sic", "address",
                    "city/state/zip", "referral", "sales person",
                }):
                    nc = c_i + 1
                    while nc <= 12 and isinstance(ws_census.cell(r, nc), MergedCell):
                        nc += 1
                    val = _cell_str(ws_census.cell(r, nc).value)
                    group_info[lbl.rstrip(":")] = val

    # 2. Column headers
    max_col = min(max(ws_census.max_column, layout["last_col"]), 30)
    headers: dict[int, str] = {}
    for col in range(1, max_col + 1):
        hv = _cell_str(ws_census.cell(header_row, col).value)
        if not hv and header_row > 1:
            hv = _cell_str(ws_census.cell(header_row - 1, col).value)
        if hv:
            headers[col] = hv

    # 3. Scan census & comparison rows (stopping at RAPT instruction row or blank streak)
    data_rows: list[dict[str, Any]] = []
    blank_streak = 0
    for r in range(first_data_row, ws_census.max_row + 1):
        first_col_txt = _cell_str(ws_census.cell(r, 1).value).lower()
        if first_col_txt.startswith("instructions:"):
            break
        vals = {col: ws_census.cell(r, col).value for col in headers}
        non_a = [v for c_i, v in vals.items() if c_i != 1 and _cell_str(v) != ""]
        if not non_a:
            blank_streak += 1
            if blank_streak >= 5:
                break
            continue
        blank_streak = 0
        data_rows.append({"row": r, "vals": vals})

    # 4. Build column profiles (non-empty count, distinct count, top samples)
    col_profiles: list[dict[str, Any]] = []
    for col, hname in sorted(headers.items()):
        non_empty = [_cell_str(dr["vals"].get(col)) for dr in data_rows if _cell_str(dr["vals"].get(col)) != ""]
        distinct = list(dict.fromkeys(non_empty))
        col_profiles.append({
            "col_idx": col,
            "col_letter": openpyxl.utils.get_column_letter(col),
            "header": hname,
            "non_empty": len(non_empty),
            "distinct_count": len(distinct),
            "samples": distinct[:6],
        })

    # 5. Classify rows (census EEs, census Deps, invoice-only)
    role_col = cc.get("relationship", 7)
    cov_col = cc.get("coverage", 8 if is_marsh else 9)
    plan_col = cc.get("plan", 10 if is_marsh else 11)
    comp_start = layout["comp_start_col"]
    res_col = comp_cols.get("result", comp_start + 4)
    notes_col = comp_cols.get("notes", comp_start + 5)

    ee_rows = []
    dep_rows = []
    inv_only_rows = []
    for dr in data_rows:
        v = dr["vals"]
        has_census_identity = bool(_cell_str(v.get(cc.get("first", 2))) or _cell_str(v.get(cc.get("last", 3))))
        has_inv_name = bool(_cell_str(v.get(comp_cols.get("inv_name", comp_start))))
        role_val = _cell_str(v.get(role_col)).upper()
        res_val = _cell_str(v.get(res_col))
        if (not has_census_identity and has_inv_name) or "not found in census" in res_val.lower():
            inv_only_rows.append(dr)
        elif role_val in ("SP", "CH", "DP", "SPOUSE", "CHILD"):
            dep_rows.append(dr)
        elif has_census_identity:
            ee_rows.append(dr)

    # 6. Summary sheet lines
    summary_rows: list[dict[str, Any]] = []
    if ws_sum is not None:
        for r in range(1, ws_sum.max_row + 1):
            row_vals = [ws_sum.cell(r, c_i).value for c_i in range(1, min(ws_sum.max_column, 7) + 1)]
            if any(v is not None and str(v).strip() != "" for v in row_vals):
                summary_rows.append({
                    "row": r,
                    "cells": [v if isinstance(v, (int, float)) else _cell_str(v) for v in row_vals],
                })

    wb.close()
    return {
        "workbook_name": workbook_path.name,
        "template_kind": "Marsh" if is_marsh else "RAPT",
        "sheet_names": sheet_names,
        "summary_sheet_name": sum_name,
        "header_row": header_row,
        "first_data_row": first_data_row,
        "group_info": group_info,
        "headers": headers,
        "col_profiles": col_profiles,
        "role_col": role_col,
        "cov_col": cov_col,
        "plan_col": plan_col,
        "comp_start": comp_start,
        "comp_cols": comp_cols,
        "res_col": res_col,
        "notes_col": notes_col,
        "data_rows": data_rows,
        "ee_rows": ee_rows,
        "dep_rows": dep_rows,
        "inv_only_rows": inv_only_rows,
        "summary_rows": summary_rows,
    }


def _read_sbu_structure(sbu_path: Path) -> dict[str, Any]:
    import census_config as C

    wb = openpyxl.load_workbook(sbu_path, data_only=False)
    layout = C.resolve_template_layout(wb, "SBU")
    sc = layout["census_cols"]
    first_data = layout["first_data_row"]
    out: dict[str, Any] = {
        "workbook_name": sbu_path.name,
        "sheet_names": list(wb.sheetnames),
        "census_rows": 0,
        "ee_rows": 0,
        "dep_rows": 0,
        "role_counts": {},
        "gender_counts": {},
        "waived_counts": {},
        "company_info": {},
    }
    if layout["census_sheet"] in wb.sheetnames:
        ws = wb[layout["census_sheet"]]
        roles = Counter()
        genders = Counter()
        waived = Counter()
        cnt = ee_cnt = dep_cnt = 0
        for r in range(first_data, ws.max_row + 1):
            fn = _cell_str(ws.cell(r, sc["first"]).value)
            ln = _cell_str(ws.cell(r, sc["last"]).value)
            if not (fn or ln):
                continue
            cnt += 1
            rv = _cell_str(ws.cell(r, sc["type"]).value) or "(blank)"
            roles[rv] += 1
            if rv.lower() == "employee":
                ee_cnt += 1
            else:
                dep_cnt += 1
            genders[_cell_str(ws.cell(r, sc["gender"]).value) or "(blank)"] += 1
            waived[_cell_str(ws.cell(r, sc["waived"]).value) or "(blank)"] += 1
        out["census_rows"] = cnt
        out["ee_rows"] = ee_cnt
        out["dep_rows"] = dep_cnt
        out["role_counts"] = dict(roles)
        out["gender_counts"] = dict(genders)
        out["waived_counts"] = dict(waived)
    co_name = layout.get("company_sheet") or C.SBU_COMPANY_SHEET
    if co_name and co_name in wb.sheetnames:
        ws_c = wb[co_name]
        for r in range(1, ws_c.max_row + 1):
            k = _cell_str(ws_c.cell(r, 1).value).rstrip(":")
            v = _cell_str(ws_c.cell(r, 2).value)
            if k and v:
                out["company_info"][k] = v
    wb.close()
    return out


def build_workbook_audit_snapshot(
    workbook_path: Path,
    *,
    sbu_path: Optional[Path] = None,
    email_text: str = "",
    docs: list[Any] | None = None,
    roles: dict[str, list[Any]] | None = None,
    blueprint: Any = None,
    prospect: Any = None,
    selected_invoices: list[Any] | None = None,
    findings: Any = None,
) -> dict[str, Any]:
    """Build both structured data (for deterministic audit) and compact text digest (for LLM audit)."""
    wb_struct = _read_workbook_structure(workbook_path)
    sbu_struct = _read_sbu_structure(sbu_path) if (sbu_path and sbu_path.exists()) else None

    # Build compact text representation for the LLM auditor (zero truncation of key facts)
    lines: list[str] = []
    lines.append(f"=== GENERATED WORKBOOK: {wb_struct['workbook_name']} ({wb_struct['template_kind']}) ===")
    lines.append("GROUP INFO / PROSPECT HEADER:")
    for k, v in wb_struct["group_info"].items():
        lines.append(f"  - {k}: {v or '(blank)'}")

    lines.append("\nCENSUS SHEET COLUMN PROFILES:")
    for cp in wb_struct["col_profiles"]:
        lines.append(
            f"  - Col {cp['col_letter']} ({cp['header']}): {cp['non_empty']} non-empty, "
            f"{cp['distinct_count']} distinct -> samples={cp['samples']}"
        )

    lines.append(
        f"\nROW COUNTS ON CENSUS SHEET: Employees={len(wb_struct['ee_rows'])}, "
        f"Dependents={len(wb_struct['dep_rows'])}, Invoice-Only={len(wb_struct['inv_only_rows'])}"
    )

    # Select representative + ALL edge-case rows so LLM sees every anomaly/waiver/invoice-only row
    cov_col = wb_struct["cov_col"]
    res_col = wb_struct["res_col"]
    notes_col = wb_struct["notes_col"]
    sample_rows: list[dict[str, Any]] = []
    seen_r: set[int] = set()

    def _add_row(dr: dict[str, Any]) -> None:
        if dr["row"] not in seen_r and len(sample_rows) < 28:
            seen_r.add(dr["row"])
            sample_rows.append(dr)

    for dr in wb_struct["ee_rows"][:3]:
        _add_row(dr)
    for dr in wb_struct["dep_rows"][:2]:
        _add_row(dr)
    # Include ALL non-enrolled (WO/WP/NE), ALL mismatched/noted rows, and ALL invoice-only rows
    for dr in wb_struct["ee_rows"]:
        cov_v = _cell_str(dr["vals"].get(cov_col)).upper()
        res_v = _cell_str(dr["vals"].get(res_col)).lower()
        note_v = _cell_str(dr["vals"].get(notes_col))
        if cov_v in ("WO", "WP", "NE", "RC") or (res_v and res_v != "match") or note_v:
            _add_row(dr)
    for dr in wb_struct["inv_only_rows"]:
        _add_row(dr)

    lines.append("\nREPRESENTATIVE & EDGE-CASE ROWS:")
    hdrs = wb_struct["headers"]
    for dr in sample_rows:
        kv = [f"{hdrs[c_i]}={_cell_str(dr['vals'].get(c_i))}" for c_i in sorted(hdrs) if _cell_str(dr["vals"].get(c_i))]
        lines.append(f"  Row {dr['row']}: " + " | ".join(kv))

    lines.append("\nSUMMARY SHEET (ALL ROWS):")
    for sr in wb_struct["summary_rows"]:
        non_empty_cells = [str(x) for x in sr["cells"] if x != "" and x is not None]
        lines.append(f"  R{sr['row']}: " + " | ".join(non_empty_cells))

    if sbu_struct:
        lines.append(
            f"\nSBU WORKBOOK ({sbu_struct['workbook_name']}): rows={sbu_struct['census_rows']}, "
            f"roles={sbu_struct['role_counts']}, waived={sbu_struct['waived_counts']}, "
            f"company_info={sbu_struct['company_info']}"
        )

    if email_text:
        lines.append("\nMISSING INFORMATION EMAIL:")
        lines.append(email_text[:3000])

    # Source submission ground truth block
    lines.append("\n=== SOURCE SUBMISSION GROUND TRUTH ===")
    if roles:
        for role_name, d_list in roles.items():
            if d_list:
                lines.append(f"  Role '{role_name}': {[getattr(d, 'name', str(d)) for d in d_list]}")
    elif docs:
        lines.append(f"  Files: {[getattr(d, 'name', str(d)) for d in docs]}")
    if prospect is not None:
        lines.append(
            f"  Prospect: company={getattr(prospect, 'company', '')!r}, state={getattr(prospect, 'state', '')!r}, "
            f"eff={getattr(prospect, 'effective_date', None)}, renewal_date={getattr(prospect, 'renewal_date', None)}, "
            f"is_peo={getattr(prospect, 'is_peo', False)}, peo_name={getattr(prospect, 'peo_name', '')!r}, "
            f"carrier={getattr(prospect, 'current_carrier', '')!r}, stated_total={getattr(prospect, 'stated_total_employees', None)}"
        )
    for inv_d in (selected_invoices or []):
        lines.append(
            f"  Invoice '{getattr(inv_d, 'path', '')}': group_no={getattr(inv_d, 'group_number', '')!r}, "
            f"medical_recs={len(getattr(inv_d, 'records', []) or [])}, "
            f"ancillary_only_recs={len(getattr(inv_d, 'non_medical_records', []) or [])}, "
            f"current_charges={getattr(inv_d, 'current_charges', None)}, "
            f"non_med_charges={getattr(inv_d, 'non_medical_charges', None)} ({getattr(inv_d, 'non_medical_breakdown', {})}), "
            f"gross_total={getattr(inv_d, 'gross_total_premium', None)}, "
            f"printed_total_due={getattr(inv_d, 'total_due', None)}"
        )
        for nm in (getattr(inv_d, "non_medical_records", None) or []):
            lines.append(
                f"    Ancillary-Only Subscriber: {nm.raw_name} (SubID={nm.sub_id}, $0.00 medical, {nm.ancillary_detail or nm.ancillary_premium})"
            )
    if blueprint is not None and getattr(blueprint, "email_facts", None):
        lines.append(f"  Blueprint Email Facts: {blueprint.email_facts[:10]}")

    return {
        "workbook": wb_struct,
        "sbu": sbu_struct,
        "digest_text": "\n".join(lines),
    }


# -------------------------------------------- Deterministic Pre-Audit Gates -
def run_deterministic_output_audit(
    snapshot: dict[str, Any],
    *,
    docs: list[Any] | None = None,
    roles: dict[str, list[Any]] | None = None,
    prospect: Any = None,
    selected_invoices: list[Any] | None = None,
    findings: Any = None,
) -> tuple[list[AuditFinding], list[SafeSummaryPatch]]:
    """Run deterministic, zero-hallucination structural audits on the actual saved workbook."""
    wb = snapshot["workbook"]
    sbu = snapshot["sbu"]
    audit_findings: list[AuditFinding] = []
    safe_patches: list[SafeSummaryPatch] = []

    gi = wb["group_info"]
    sum_rows = wb["summary_rows"]
    ee_rows = wb["ee_rows"]
    dep_rows = wb["dep_rows"]
    inv_only_rows = wb["inv_only_rows"]

    # Check A: Group Info Current PEO vs Summary "not currently with a PEO" contradiction
    peo_val = ""
    for k, v in gi.items():
        if "peo" in k.lower() and "sales" not in k.lower() and v:
            peo_val = v.strip()
            break
    if not peo_val and prospect is not None:
        peo_val = (getattr(prospect, "peo_name", "") or "").strip()
    has_peo = bool(peo_val and peo_val.lower() not in {"no", "none", "n/a", "direct"})
    if has_peo:
        for sr in sum_rows:
            txt = str(sr["cells"][0] or "")
            if "prospect not currently with a peo" in txt.lower():
                ren_dt = getattr(prospect, "renewal_date", None) if prospect is not None else None
                dt_part = f"renewal date {ren_dt:%m/%d/%Y} is more than 90 days out" if hasattr(ren_dt, "strftime") else "renewal date is more than 90 days out"
                fixed_txt = re.sub(
                    r"prospect not currently with a peo",
                    f"current PEO {peo_val}; {dt_part}",
                    txt,
                    flags=re.I,
                )
                audit_findings.append(AuditFinding(
                    severity="critical",
                    category="internal_contradiction",
                    output_location=f"Summary!A{sr['row']}",
                    source_evidence=f"Group Info lists Current PEO = '{peo_val}'",
                    summary=f"Summary!A{sr['row']} states 'prospect not currently with a PEO', contradicting Group Info Current PEO '{peo_val}'.",
                    recommended_fix=f"Replace explanation with: '{fixed_txt}'",
                    source="deterministic",
                    code="PEO_RENEWAL_CONTRADICTION",
                ))
                safe_patches.append(SafeSummaryPatch(
                    summary_row=sr["row"],
                    old_substring="prospect not currently with a PEO",
                    new_text=fixed_txt,
                    reason=f"Align Summary!A{sr['row']} renewal reason with Group Info Current PEO '{peo_val}'",
                ))

    # Check B: "Invoice Group #" column populated with individual Subscriber IDs instead of a shared group #
    inv_group_nos = {
        clean(getattr(inv_d, "group_number", ""))
        for inv_d in (selected_invoices or [])
        if clean(getattr(inv_d, "group_number", ""))
    }
    for cp in wb["col_profiles"]:
        if "invoice group" in cp["header"].lower() and cp["non_empty"] >= 5:
            ratio = cp["distinct_count"] / max(1, cp["non_empty"])
            if ratio >= 0.70 and cp["distinct_count"] >= 5:
                ev = (
                    f"Invoice Group Number in source = {sorted(inv_group_nos)}"
                    if inv_group_nos
                    else f"{cp['distinct_count']} distinct values across {cp['non_empty']} rows (samples: {cp['samples'][:4]})"
                )
                audit_findings.append(AuditFinding(
                    severity="high",
                    category="column_heading_mismatch",
                    output_location=f"Census Col {cp['col_letter']} ('{cp['header']}')",
                    source_evidence=ev,
                    summary=(
                        f"Column {cp['col_letter']} is headed '{cp['header']}' but contains {cp['distinct_count']} distinct "
                        f"values across {cp['non_empty']} rows — appears to hold individual Subscriber IDs instead of Group #."
                    ),
                    recommended_fix="Populate the shared Invoice Group # in this column and place individual Subscriber IDs under 'Invoice Subscriber ID'.",
                    source="deterministic",
                    code="GROUP_NO_VS_SUB_ID_MISMATCH",
                ))

    # Check C: Blank Medical Plan Names on enrolled employees when exactly 1 medical SBC exists
    cov_col = wb["cov_col"]
    plan_col = wb["plan_col"]
    enrolled_ees = [dr for dr in ee_rows if _cell_str(dr["vals"].get(cov_col)).upper() in ("EE", "ES", "EC", "EF", "FAM")]
    enrolled_with_plan = [dr for dr in enrolled_ees if _cell_str(dr["vals"].get(plan_col))]
    if enrolled_ees and not enrolled_with_plan:
        plan_docs = (roles.get("plan_design", []) if roles else []) or []
        med_sbcs = [
            d for d in plan_docs
            if not _NON_MED_DOC_RE.search(getattr(d, "name", "") or "")
            and not re.search(r"\b(benefits?\s+booklet|benefits?\s+guide|enrollment\s+guide|employee\s+guide)\b", f"{getattr(d, 'name', '')} {(getattr(d, 'text', '') or '')[:1200]}", re.I)
        ]
        if len(med_sbcs) == 1:
            audit_findings.append(AuditFinding(
                severity="high",
                category="missing_source_detail",
                output_location=f"Census Col {openpyxl.utils.get_column_letter(plan_col)} (Medical Plan Name)",
                source_evidence=f"Single medical plan design document provided: '{med_sbcs[0].name}'",
                summary=(
                    f"All {len(enrolled_ees)} enrolled employees have blank Medical Plan Name despite single "
                    f"medical plan document '{med_sbcs[0].name}' in the submission."
                ),
                recommended_fix=f"Populate medical plan name derived from '{med_sbcs[0].name}' for enrolled employees and covered dependents.",
                source="deterministic",
                code="BLANK_MEDICAL_PLAN_WITH_SINGLE_SBC",
            ))

    # Check D: Marsh dependents missing Coverage in Col H
    if wb["template_kind"] == "Marsh" and dep_rows:
        blank_dep_cov = [dr["row"] for dr in dep_rows if not _cell_str(dr["vals"].get(cov_col))]
        if blank_dep_cov:
            audit_findings.append(AuditFinding(
                severity="high",
                category="population_or_dependent_integrity",
                output_location=f"Group Info + Census Col H (Rows {blank_dep_cov[:6]})",
                source_evidence=f"{len(blank_dep_cov)}/{len(dep_rows)} dependent rows have blank Medical Coverage",
                summary=f"{len(blank_dep_cov)} dependent row(s) in Marsh have blank Coverage instead of carrying their subscriber's tier.",
                recommended_fix="Propagate subscriber's Medical Coverage (ES/EC/EF), COBRA, and Plan Name to linked dependent rows.",
                source="deterministic",
                code="BLANK_DEPENDENT_COVERAGE_MARSH",
            ))

    # Check E: Invoice-only employees leaking into Marsh Census underwriting columns A-J or SBU
    if wb["template_kind"] == "Marsh":
        leaked_rows = []
        for dr in inv_only_rows:
            non_blank_aj = [c_i for c_i in range(1, 11) if _cell_str(dr["vals"].get(c_i))]
            if non_blank_aj:
                leaked_rows.append((dr["row"], non_blank_aj))
        if leaked_rows:
            audit_findings.append(AuditFinding(
                severity="critical",
                category="population_or_dependent_integrity",
                output_location=f"Group Info + Census Cols A-J (Rows {[r for r, _ in leaked_rows]})",
                source_evidence="Invoice-only discrepancies must not be added to confirmed census underwriting columns A-J",
                summary=f"{len(leaked_rows)} invoice-only discrepancy row(s) have non-blank values in Census columns A-J.",
                recommended_fix="Clear Columns A-J on invoice-only discrepancy rows.",
                source="deterministic",
                code="INVOICE_ONLY_LEAKED_INTO_CENSUS_COLS",
            ))

    if sbu is not None:
        expected_sbu = len(ee_rows) + len(dep_rows)
        if sbu["census_rows"] != expected_sbu:
            audit_findings.append(AuditFinding(
                severity="high",
                category="population_or_dependent_integrity",
                output_location=f"SBU '{sbu['workbook_name']}' Census sheet",
                source_evidence=f"Confirmed census has {len(ee_rows)} EEs + {len(dep_rows)} Deps = {expected_sbu} rows",
                summary=f"SBU Census has {sbu['census_rows']} rows, disagreeing with confirmed census population ({expected_sbu}).",
                recommended_fix="Ensure SBU contains only confirmed census employees and dependents (no invoice-only rows).",
                source="deterministic",
                code="SBU_POPULATION_MISMATCH",
            ))

    # Check F: Summary Audit counts vs actual rows written on Census sheet
    sum_kv: dict[str, Any] = {}
    for sr in sum_rows:
        k_s = str(sr["cells"][0] or "").strip()
        v_s = sr["cells"][1] if len(sr["cells"]) > 1 else None
        if k_s:
            sum_kv[k_s] = (sr["row"], v_s)

    added_inv = sum_kv.get("Added Invoice Employees")
    if added_inv and isinstance(added_inv[1], (int, float)) and added_inv[1] > 0:
        # Verify whether invoice-only rows were actually added into A-J
        if wb["template_kind"] == "Marsh" and all(
            not any(_cell_str(dr["vals"].get(c_i)) for c_i in range(1, 11)) for dr in inv_only_rows
        ):
            audit_findings.append(AuditFinding(
                severity="high",
                category="internal_contradiction",
                output_location=f"Summary!B{added_inv[0]} ('Added Invoice Employees')",
                source_evidence=f"0 invoice-only rows appear in Census underwriting columns A-J ({len(inv_only_rows)} listed as invoice-only discrepancies)",
                summary=f"Summary reports 'Added Invoice Employees: {int(added_inv[1])}' even though invoice-only rows were not added to Census A-J.",
                recommended_fix="Report 'Added Invoice Employees: 0' and track invoice-only rows under 'Invoice-Only Discrepancies (Not Added to Census)'.",
                source="deterministic",
                code="STALE_ADDED_INVOICE_AUDIT_COUNT",
            ))

    # Check G: Printed invoice Total Amount Due vs Findings.invoice_total_balance_due
    if selected_invoices and len(selected_invoices) == 1 and findings is not None:
        printed_due = getattr(selected_invoices[0], "total_due", None)
        calc_due = getattr(findings, "invoice_total_balance_due", None)
        if printed_due is not None and calc_due is not None and abs(float(printed_due) - float(calc_due)) > 0.05:
            audit_findings.append(AuditFinding(
                severity="high",
                category="financial_reconciliation",
                output_location="Summary (Premium Reconciliation -> Invoice total balance due)",
                source_evidence=f"Invoice printed Total Amount Due = ${float(printed_due):,.2f}",
                summary=f"Reconciled balance due (${float(calc_due):,.2f}) differs from printed invoice Total Amount Due (${float(printed_due):,.2f}).",
                recommended_fix="Reconcile non-medical charges and invoice-level credits/adjustments to the printed Total Amount Due.",
                source="deterministic",
                code="BALANCE_DUE_VARIANCE",
            ))

    return audit_findings, safe_patches


# ------------------------------------ Section 30.15 Saved-Workbook Gate -----
def _cell_is_bold(cell) -> bool:
    """Return True if cell or any rich-text run inside cell has bold=True."""
    from openpyxl.cell.cell import MergedCell
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    if isinstance(cell, MergedCell):
        return False
    if cell.font and cell.font.bold:
        return True
    if isinstance(cell.value, CellRichText):
        for item in cell.value:
            if isinstance(item, TextBlock) and item.font and item.font.b:
                return True
    return False


def _cell_or_merge_bordered(ws, r: int, c: int, merge_map: dict[tuple[int, int], tuple[int, int, int, int]]) -> bool:
    """Validate displayed borders accurately, checking outer boundaries for merged ranges."""
    rng = merge_map.get((r, c))
    if rng is not None:
        r1, c1, r2, c2 = rng
        # Verify displayed outer border on the top-left / bottom-right corners of the merged box
        tl = ws.cell(r1, c1).border
        tr = ws.cell(r1, c2).border
        bl = ws.cell(r2, c1).border
        br = ws.cell(r2, c2).border
        has_top = bool(tl and tl.top and tl.top.style)
        has_left = bool(tl and tl.left and tl.left.style)
        has_right = bool(tr and tr.right and tr.right.style)
        has_bottom = bool(bl and bl.bottom and bl.bottom.style) or bool(br and br.bottom and br.bottom.style)
        return has_top and has_left and has_right and has_bottom
    b = ws.cell(r, c).border
    return bool(
        b
        and b.left and b.left.style
        and b.right and b.right.style
        and b.top and b.top.style
        and b.bottom and b.bottom.style
    )


def _build_merge_map(ws) -> dict[tuple[int, int], tuple[int, int, int, int]]:
    m: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    for rng in ws.merged_cells.ranges:
        box = (rng.min_row, rng.min_col, rng.max_row, rng.max_col)
        for rr in range(rng.min_row, rng.max_row + 1):
            for cc in range(rng.min_col, rng.max_col + 1):
                m[(rr, cc)] = box
    return m


def _check_saved_sbu_workbook(sbu_path: Path) -> tuple[list[AuditFinding], dict[str, Any]]:
    """Run Section 30.15 saved-file delivery checks on an SBU workbook."""
    import census_config as C
    from utils import norm_key

    findings: list[AuditFinding] = []
    meta: dict[str, Any] = {"ee_count": 0, "dep_count": 0, "ft_company_info": None}
    if not sbu_path.exists():
        findings.append(AuditFinding(
            severity="critical", category="other", output_location=str(sbu_path.name),
            source_evidence="Expected SBU workbook missing on disk",
            summary=f"SBU workbook does not exist: {sbu_path.name}",
            code="SBU_FILE_MISSING",
        ))
        return findings, meta

    wb = openpyxl.load_workbook(sbu_path, data_only=False)
    try:
        # 1. Exact worksheets & order
        if tuple(wb.sheetnames) != C.SBU_EXPECTED_SHEETS:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=sbu_path.name,
                source_evidence=f"Expected sheets {list(C.SBU_EXPECTED_SHEETS)}",
                summary=f"SBU workbook has unauthorized sheets {wb.sheetnames} instead of {list(C.SBU_EXPECTED_SHEETS)}.",
                code="SBU_WRONG_SHEETS",
            ))
            return findings, meta

        ws = wb[C.SBU_CENSUS_SHEET]
        layout = C.resolve_template_layout(wb, "SBU")
        sc = layout["census_cols"]
        hdr_row = layout["header_row"]
        first_data = layout["first_data_row"]
        last_col = layout["last_col"]

        if hdr_row != C.SBU_HEADER_ROW or first_data != C.SBU_FIRST_DATA_ROW:
            findings.append(AuditFinding(
                severity="critical", category="column_heading_mismatch", output_location=f"{sbu_path.name}!Census",
                source_evidence=f"Expected header Row {C.SBU_HEADER_ROW}, data Row {C.SBU_FIRST_DATA_ROW}",
                summary=f"SBU header/data rows shifted (found header={hdr_row}, data={first_data}).",
                code="SBU_HEADER_SHIFT",
            ))

        # Freeze pane must stay A5
        if ws.freeze_panes != C.SBU_FREEZE_PANE:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{sbu_path.name}!Census",
                source_evidence=f"Section 24.1 requires freeze pane at {C.SBU_FREEZE_PANE}",
                summary=f"SBU Census freeze pane is {ws.freeze_panes!r} instead of {C.SBU_FREEZE_PANE!r}.",
                code="SBU_FREEZE_PANE",
            ))

        # No comparison headers added after Col M
        extra_hdrs = [_cell_str(ws.cell(hdr_row, c).value) for c in range(last_col + 1, min(ws.max_column + 1, 26)) if _cell_str(ws.cell(hdr_row, c).value)]
        if extra_hdrs:
            findings.append(AuditFinding(
                severity="critical", category="column_heading_mismatch", output_location=f"{sbu_path.name}!Census",
                source_evidence="Section 24.1 forbids comparison/extra columns in SBU",
                summary=f"Unauthorized columns found past Col M in SBU: {extra_hdrs}.",
                code="SBU_EXTRA_COLUMNS",
            ))

        bold_cells: list[str] = []
        unbordered_cells: list[str] = []
        bad_gender: list[str] = []
        bad_waived: list[str] = []
        bad_ssn: list[str] = []
        bad_zip: list[str] = []
        bad_date: list[str] = []
        merge_map = _build_merge_map(ws)

        last_data_row = first_data - 1
        for r in range(first_data, ws.max_row + 1):
            fn = _cell_str(ws.cell(r, sc["first"]).value)
            ln = _cell_str(ws.cell(r, sc["last"]).value)
            if not (fn or ln):
                continue
            last_data_row = r
            role_v = _cell_str(ws.cell(r, sc["type"]).value)
            is_ee = role_v.lower() == "employee"
            if is_ee:
                meta["ee_count"] += 1
            else:
                meta["dep_count"] += 1

            g_v = _cell_str(ws.cell(r, sc["gender"]).value)
            if g_v and g_v not in ("M", "F"):
                bad_gender.append(f"E{r}={g_v!r}")

            w_v = _cell_str(ws.cell(r, sc["waived"]).value)
            if is_ee and w_v not in ("Y", "N"):
                bad_waived.append(f"G{r}={w_v!r}(EE)")
            elif not is_ee and w_v != "":
                bad_waived.append(f"G{r}={w_v!r}(Dep)")

            if "ssn" in sc and _cell_str(ws.cell(r, sc["ssn"]).value):
                bad_ssn.append(f"I{r}")

            z_v = _cell_str(ws.cell(r, sc["zip"]).value)
            if z_v and not re.fullmatch(r"\d{5}", z_v):
                bad_zip.append(f"F{r}={z_v!r}")

            dob_c = ws.cell(r, sc["dob"])
            if dob_c.value is not None and hasattr(dob_c.value, "strftime"):
                nf = str(dob_c.number_format or "").lower()
                if "yyyy" not in nf:
                    bad_date.append(f"D{r}({nf})")

            for c in range(1, last_col + 1):
                cell = ws.cell(r, c)
                if cell.value is not None and _cell_is_bold(cell):
                    bold_cells.append(f"{openpyxl.utils.get_column_letter(c)}{r}")
                if not _cell_or_merge_bordered(ws, r, c, merge_map):
                    unbordered_cells.append(f"{openpyxl.utils.get_column_letter(c)}{r}")

        # Check header & hint row borders
        for r_hdr in range(hdr_row, first_data):
            for c in range(1, last_col + 1):
                if not _cell_or_merge_bordered(ws, r_hdr, c, merge_map):
                    unbordered_cells.append(f"{openpyxl.utils.get_column_letter(c)}{r_hdr}")

        if bold_cells:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{sbu_path.name}!Census",
                source_evidence="Section 30.15 requires zero bold data cells in SBU A:M Row 5+",
                summary=f"Found {len(bold_cells)} bold data cell(s) in SBU Census: {bold_cells[:8]}.",
                code="SBU_BOLD_DATA_CELLS",
            ))
        if unbordered_cells:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{sbu_path.name}!Census",
                source_evidence="Section 30.15 requires full thin borders over SBU A3:M(last_data_row)",
                summary=f"Found {len(unbordered_cells)} unbordered cell(s) in SBU Census: {unbordered_cells[:8]}.",
                code="SBU_UNBORDERED_CELLS",
            ))
        if bad_gender:
            findings.append(AuditFinding(
                severity="critical", category="population_or_dependent_integrity", output_location=f"{sbu_path.name}!Census Col E",
                source_evidence="Section 24.1 requires M or F dropdown values in SBU Biological Sex",
                summary=f"Invalid SBU Biological Sex value(s): {bad_gender[:8]}.",
                code="SBU_INVALID_GENDER",
            ))
        if bad_waived:
            findings.append(AuditFinding(
                severity="critical", category="population_or_dependent_integrity", output_location=f"{sbu_path.name}!Census Col G",
                source_evidence="Section 24.1 requires Y/N on employee rows only and blank on dependent rows",
                summary=f"Invalid SBU Waived value(s): {bad_waived[:8]}.",
                code="SBU_INVALID_WAIVED",
            ))
        if bad_ssn:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{sbu_path.name}!Census Col I",
                source_evidence="Section 24.1 requires SSN column always blank",
                summary=f"SBU SSN column populated at {bad_ssn[:8]}.",
                code="SBU_SSN_POPULATED",
            ))
        if bad_zip:
            findings.append(AuditFinding(
                severity="high", category="other", output_location=f"{sbu_path.name}!Census Col F",
                source_evidence="Section 24.1 requires 5-digit ZIP codes",
                summary=f"Invalid ZIP format(s) in SBU: {bad_zip[:8]}.",
                code="SBU_INVALID_ZIP",
            ))
        if bad_date:
            findings.append(AuditFinding(
                severity="high", category="other", output_location=f"{sbu_path.name}!Census Col D",
                source_evidence="Section 30.15 requires 4-digit year date format",
                summary=f"Non-4-digit-year DOB format(s) in SBU: {bad_date[:8]}.",
                code="SBU_BAD_DATE_FORMAT",
            ))

        # Company Info Full-Time Employee count
        ws_co = wb[C.SBU_COMPANY_SHEET]
        for r in range(1, ws_co.max_row + 1):
            k = norm_key(_cell_str(ws_co.cell(r, 1).value).rstrip(":"))
            if k == "numberoffulltimeemployees":
                v = ws_co.cell(r, 2).value
                if isinstance(v, (int, float)):
                    meta["ft_company_info"] = int(v)
                elif isinstance(v, str) and v.strip().isdigit():
                    meta["ft_company_info"] = int(v.strip())
    finally:
        wb.close()
    return findings, meta


def run_saved_workbook_delivery_gate(
    workbook_path: Path,
    *,
    expected_template_kind: str,  # "RAPT" | "MARSH" | "SBU"
    sbu_path: Optional[Path] = None,
) -> tuple[bool, list[AuditFinding]]:
    """Section 30.15 Saved-Workbook Formatting & Reconciliation Delivery Gate.

    Reads the ALREADY-SAVED Excel file(s) from disk and verifies every required structural,
    formatting, value, Summary Sheet, and Marsh-to-SBU reconciliation invariant.
    Returns `(passed, findings)` where `passed` is True iff zero critical findings exist.
    """
    import census_config as C
    from utils import norm_key

    kind = expected_template_kind.strip().upper()
    if kind == "SBU":
        sbu_findings, _ = _check_saved_sbu_workbook(workbook_path)
        crit = [f for f in sbu_findings if f.severity == "critical"]
        return (len(crit) == 0), sbu_findings

    findings: list[AuditFinding] = []
    if not workbook_path.exists():
        findings.append(AuditFinding(
            severity="critical", category="other", output_location=str(workbook_path.name),
            source_evidence="Saved primary workbook missing on disk",
            summary=f"Primary workbook does not exist: {workbook_path.name}",
            code="WORKBOOK_FILE_MISSING",
        ))
        return False, findings

    wb = openpyxl.load_workbook(workbook_path, data_only=False)
    try:
        expected_sheets = C.MARSH_EXPECTED_SHEETS if kind == "MARSH" else C.RAPT_EXPECTED_SHEETS
        if tuple(wb.sheetnames) != expected_sheets:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=workbook_path.name,
                source_evidence=f"Section 30.15 requires exact worksheets {list(expected_sheets)}",
                summary=f"Workbook has sheets {wb.sheetnames} instead of approved {list(expected_sheets)} (no Sheet1/Summary/extra sheets allowed).",
                code="WRONG_WORKSHEET_NAMES",
            ))
            return False, findings

        layout = C.resolve_template_layout(wb, kind)
        ws = wb[layout["census_sheet"]]
        ws_sum = wb[layout["summary_sheet"]]
        hdr_row = layout["header_row"]
        hint_row = layout.get("hint_row")
        first_data = layout["first_data_row"]
        cc = layout["census_cols"]
        comp_cols = layout["comp_cols"]
        last_col = layout["last_col"]

        exp_hdr_row = C.MARSH_HEADER_ROW if kind == "MARSH" else C.HEADER_ROW
        exp_first_data = C.MARSH_FIRST_DATA_ROW if kind == "MARSH" else C.FIRST_DATA_ROW
        exp_comp_hdrs = C.MARSH_COMPARISON_HEADERS if kind == "MARSH" else C.COMPARISON_HEADERS
        exp_comp_start = C.MARSH_COMPARISON_START_COL if kind == "MARSH" else C.COMPARISON_START_COL

        if hdr_row != exp_hdr_row or first_data != exp_first_data:
            findings.append(AuditFinding(
                severity="critical", category="column_heading_mismatch", output_location=f"{workbook_path.name}!{ws.title}",
                source_evidence=f"Expected header Row {exp_hdr_row}, data Row {exp_first_data}",
                summary=f"Header/data row mismatch on '{ws.title}' (found header={hdr_row}, data={first_data}).",
                code="HEADER_ROW_MISMATCH",
            ))

        # Verify exact unchanged comparison headers in exact order
        actual_comp_hdrs = [_cell_str(ws.cell(hdr_row, exp_comp_start + i).value) for i in range(len(exp_comp_hdrs))]
        if [C._norm_hdr(h) for h in actual_comp_hdrs] != [C._norm_hdr(h) for h in exp_comp_hdrs]:
            findings.append(AuditFinding(
                severity="critical", category="column_heading_mismatch", output_location=f"{workbook_path.name}!{ws.title} Row {hdr_row}",
                source_evidence=f"Expected comparison headers {exp_comp_hdrs}",
                summary=f"Comparison headers altered/reordered: found {actual_comp_hdrs}.",
                code="COMPARISON_HEADERS_MISMATCH",
            ))

        # Marsh Row 13 comparison cells must remain blank
        if kind == "MARSH" and hint_row:
            dirty_hint = [
                f"{openpyxl.utils.get_column_letter(c)}{hint_row}"
                for c in range(exp_comp_start, exp_comp_start + len(exp_comp_hdrs))
                if _cell_str(ws.cell(hint_row, c).value)
            ]
            if dirty_hint:
                findings.append(AuditFinding(
                    severity="critical", category="other", output_location=f"{workbook_path.name}!{ws.title} Row {hint_row}",
                    source_evidence="Section 8.6 requires Marsh K13:U13 blank",
                    summary=f"Marsh hint row comparison cells not blank: {dirty_hint}.",
                    code="MARSH_HINT_ROW_POLLUTED",
                ))

        # Scan populated census rows
        merge_map = _build_merge_map(ws)
        bold_cells: list[str] = []
        unbordered_cells: list[str] = []
        bad_match_fmt: list[str] = []
        bad_date_fmt: list[str] = []
        bad_plan_fmt: list[str] = []
        bad_cov_codes: list[str] = []
        bad_dep_links: list[str] = []
        bad_zip_codes: list[str] = []

        ee_row_ids: set[int] = set()
        ee_count = 0
        dep_count = 0
        last_data_row = first_data - 1
        found_rapt_instr = False

        for r in range(first_data, ws.max_row + 1):
            a_txt = _cell_str(ws.cell(r, 1).value).lower()
            if a_txt.startswith("instructions:"):
                found_rapt_instr = True
                break
            fn = _cell_str(ws.cell(r, cc["first"]).value)
            ln = _cell_str(ws.cell(r, cc["last"]).value)
            inv_n = _cell_str(ws.cell(r, comp_cols.get("inv_name", exp_comp_start)).value)
            if not (fn or ln or inv_n):
                continue
            last_data_row = r
            role_v = _cell_str(ws.cell(r, cc["relationship"]).value).upper()
            if role_v == "EE":
                ee_count += 1
                rn_val = ws.cell(r, cc.get("data_row", cc.get("row_no", 1))).value
                if isinstance(rn_val, (int, float)):
                    ee_row_ids.add(int(rn_val))
            elif role_v in ("SP", "CH", "DP"):
                dep_count += 1
                if kind == "RAPT" and "dep_of" in cc:
                    dep_of_v = ws.cell(r, cc["dep_of"]).value
                    if not isinstance(dep_of_v, (int, float)) or int(dep_of_v) not in ee_row_ids:
                        bad_dep_links.append(f"H{r}={dep_of_v!r}")

            # Approved coverage codes
            cov_v = _cell_str(ws.cell(r, cc["coverage"]).value).upper()
            allowed_cov = set(C.MARSH_APPROVED_COVERAGE if kind == "MARSH" else C.APPROVED_COVERAGE)
            if cov_v and cov_v not in allowed_cov:
                bad_cov_codes.append(f"{openpyxl.utils.get_column_letter(cc['coverage'])}{r}={cov_v!r}")

            # ZIP 5-digit check
            z_v = _cell_str(ws.cell(r, cc["zip"]).value)
            if z_v and not re.fullmatch(r"\d{5}", z_v):
                bad_zip_codes.append(f"{openpyxl.utils.get_column_letter(cc['zip'])}{r}={z_v!r}")

            # DOB 4-digit year check
            dob_c = ws.cell(r, cc["dob"])
            if dob_c.value is not None and hasattr(dob_c.value, "strftime"):
                nf = str(dob_c.number_format or "").lower()
                if "yyyy" not in nf:
                    bad_date_fmt.append(f"{openpyxl.utils.get_column_letter(cc['dob'])}{r}({nf})")

            # Marsh Col J Medical Plan Name must NOT have date format
            if kind == "MARSH":
                pl_c = ws.cell(r, cc["plan"])
                pl_nf = str(pl_c.number_format or "").lower()
                if pl_c.value is not None and any(tok in pl_nf for tok in ("yy", "mm-dd", "dd/mm")):
                    bad_plan_fmt.append(f"J{r}({pl_nf})")

            # Match % format must be percentage, never currency
            mp_col = comp_cols.get("match_pct")
            if mp_col:
                mp_c = ws.cell(r, mp_col)
                if mp_c.value is not None:
                    mp_nf = str(mp_c.number_format or "")
                    if "$" in mp_nf or "%" not in mp_nf:
                        bad_match_fmt.append(f"{openpyxl.utils.get_column_letter(mp_col)}{r}({mp_nf})")

            for c in range(1, last_col + 1):
                cell = ws.cell(r, c)
                if cell.value is not None and _cell_is_bold(cell):
                    bold_cells.append(f"{openpyxl.utils.get_column_letter(c)}{r}")
                if not _cell_or_merge_bordered(ws, r, c, merge_map):
                    unbordered_cells.append(f"{openpyxl.utils.get_column_letter(c)}{r}")

        # Verify header + hint row borders
        for r_h in range(hdr_row, first_data):
            for c in range(1, last_col + 1):
                if not _cell_or_merge_bordered(ws, r_h, c, merge_map):
                    unbordered_cells.append(f"{openpyxl.utils.get_column_letter(c)}{r_h}")

        if kind == "RAPT" and not found_rapt_instr:
            # Check remaining rows below last_data_row in case max_row was larger
            for r_i in range(max(first_data, last_data_row + 1), ws.max_row + 1):
                if _cell_str(ws.cell(r_i, 1).value).lower().startswith("instructions:"):
                    found_rapt_instr = True
                    break
            if not found_rapt_instr:
                findings.append(AuditFinding(
                    severity="critical", category="other", output_location=f"{workbook_path.name}!{ws.title}",
                    source_evidence="Section 8.5 requires preserving the RAPT template Instructions row",
                    summary="RAPT template 'Instructions:' row is missing or was overwritten.",
                    code="RAPT_INSTRUCTION_ROW_MISSING",
                ))

        if bold_cells:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!{ws.title}",
                source_evidence="Section 30.15 requires zero bold data cells",
                summary=f"Found {len(bold_cells)} bold data cell(s) on '{ws.title}': {bold_cells[:10]}.",
                code="BOLD_DATA_CELLS",
            ))
        if unbordered_cells:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!{ws.title}",
                source_evidence="Section 30.15 requires zero unbordered cells in populated census/comparison range",
                summary=f"Found {len(unbordered_cells)} unbordered cell(s) on '{ws.title}': {unbordered_cells[:10]}.",
                code="UNBORDERED_CELLS",
            ))
        if bad_match_fmt:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!{ws.title}",
                source_evidence="Section 30.15 requires Match % formatted as percentage, never currency",
                summary=f"Invalid Match % number format(s): {bad_match_fmt[:8]}.",
                code="BAD_MATCH_PCT_FORMAT",
            ))
        if bad_date_fmt:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!{ws.title}",
                source_evidence="Section 30.15 requires 4-digit year date format",
                summary=f"Non-4-digit-year date format(s): {bad_date_fmt[:8]}.",
                code="BAD_DATE_FORMAT",
            ))
        if bad_plan_fmt:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!{ws.title} Col J",
                source_evidence="Section 8.6 requires Marsh Medical Plan Name in text/General format, not date format",
                summary=f"Marsh Medical Plan Name cells still carry date format: {bad_plan_fmt[:8]}.",
                code="MARSH_PLAN_DATE_FORMAT",
            ))
        if bad_cov_codes:
            findings.append(AuditFinding(
                severity="critical", category="population_or_dependent_integrity", output_location=f"{workbook_path.name}!{ws.title}",
                source_evidence=f"Allowed coverage codes for {kind}: {sorted(allowed_cov)}",
                summary=f"Unapproved coverage code(s) found: {bad_cov_codes[:8]}.",
                code="UNAPPROVED_COVERAGE_CODE",
            ))
        if bad_dep_links:
            findings.append(AuditFinding(
                severity="critical", category="population_or_dependent_integrity", output_location=f"{workbook_path.name}!{ws.title} Col H",
                source_evidence="Section 8.5 requires every RAPT dependent Col H to reference an included employee's Col A Data Row",
                summary=f"Invalid RAPT dependent-of-row link(s): {bad_dep_links[:8]}.",
                code="INVALID_RAPT_DEP_LINK",
            ))
        if bad_zip_codes:
            findings.append(AuditFinding(
                severity="high", category="other", output_location=f"{workbook_path.name}!{ws.title}",
                source_evidence="Section 30.15 requires 5-digit ZIP codes",
                summary=f"Non-5-digit ZIP value(s): {bad_zip_codes[:8]}.",
                code="INVALID_ZIP_FORMAT",
            ))

        # ---- Summary Sheet Section 23 / 30.15 validation ----
        if ws_sum.views.sheetView and ws_sum.views.sheetView[0].showGridLines is not False:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence="Section 23 requires hidden gridlines on Summary Sheet",
                summary="Summary Sheet gridlines are not hidden.",
                code="SUMMARY_GRIDLINES_VISIBLE",
            ))
        if ws_sum.freeze_panes is not None:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence="Section 23 requires no freeze panes on Summary Sheet",
                summary=f"Summary Sheet has unauthorized freeze_panes={ws_sum.freeze_panes!r}.",
                code="SUMMARY_FREEZE_PANES",
            ))

        # Check unauthorized legacy sections & bold data cells on Summary Sheet
        forbidden_headings = {
            "findings summary", "findings notes", "premium change analysis",
            "premium reconciliation", "census audit", "dependent audit",
            "waiting period employees", "exception report", "post-generation qa audit flags",
        }
        sum_kv: dict[str, Any] = {}
        sum_bold_data: list[str] = []
        sum_merge_map = _build_merge_map(ws_sum)
        sec4_plan_enrollment_sum = 0
        in_sec4 = False
        in_sec5_or_6 = False
        valid_tiers = {"EE", "ES", "EC", "FAM", "EF"}

        for r in range(1, ws_sum.max_row + 1):
            a_val = _cell_str(ws_sum.cell(r, 1).value)
            a_low = a_val.lower()
            if a_low in forbidden_headings:
                findings.append(AuditFinding(
                    severity="critical", category="other", output_location=f"{workbook_path.name}!Summary Sheet R{r}",
                    source_evidence="Section 23 forbids legacy/extra sections on Summary Sheet",
                    summary=f"Unauthorized section '{a_val}' found on Summary Sheet at row {r}.",
                    code="SUMMARY_UNAUTHORIZED_SECTION",
                ))
            if a_low == "current plan enrollment and rate tables":
                in_sec4 = True
                in_sec5_or_6 = False
            elif a_low in ("renewal plan tables", "discrepancy summary"):
                in_sec4 = False
                in_sec5_or_6 = True

            # Rows 4..21 label/value block
            if 4 <= r <= 21 and a_val.endswith(":"):
                lk = norm_key(a_val.rstrip(":"))
                b_cell = ws_sum.cell(r, 2)
                sum_kv[lk] = b_cell.value
                if b_cell.value is not None and _cell_is_bold(b_cell):
                    sum_bold_data.append(f"B{r}")
                if not _cell_or_merge_bordered(ws_sum, r, 1, sum_merge_map) or not _cell_or_merge_bordered(ws_sum, r, 2, sum_merge_map):
                    findings.append(AuditFinding(
                        severity="critical", category="other", output_location=f"{workbook_path.name}!Summary Sheet R{r}",
                        source_evidence="Section 23 requires borders on all Summary label/value rows",
                        summary=f"Unbordered Summary Sheet label/value cell at Row {r}.",
                        code="SUMMARY_UNBORDERED_CELL",
                    ))
            elif r >= 24 and a_val:
                # Check if data row (not a merged section/table title or column-header row)
                fill_rgb = str(ws_sum.cell(r, 1).fill.fgColor.rgb if (ws_sum.cell(r, 1).fill and ws_sum.cell(r, 1).fill.fill_type) else "")
                is_header_or_title = fill_rgb.upper().endswith(("1F4E78", "D9E1F2", "F2F2F2"))
                if not is_header_or_title:
                    if in_sec4 and a_val.upper() in valid_tiers:
                        cnt_v = ws_sum.cell(r, 2).value
                        if isinstance(cnt_v, (int, float)):
                            sec4_plan_enrollment_sum += int(cnt_v)
                    for ci in range(1, 5):
                        c_obj = ws_sum.cell(r, ci)
                        if c_obj.value is not None and _cell_is_bold(c_obj):
                            sum_bold_data.append(f"{openpyxl.utils.get_column_letter(ci)}{r}")

        if sum_bold_data:
            findings.append(AuditFinding(
                severity="critical", category="other", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence="Section 23 requires regular weight on Summary values and table data rows",
                summary=f"Bold data cell(s) found on Summary Sheet: {sum_bold_data[:8]}.",
                code="SUMMARY_BOLD_DATA_CELLS",
            ))

        # Mathematical reconciliation controls on Summary Sheet (Section 23 / 30.15)
        def _int_kv(key: str) -> Optional[int]:
            v = sum_kv.get(key)
            return int(v) if isinstance(v, (int, float)) else None

        tot_s = _int_kv("totalemployees")
        enr_s = _int_kv("enrolledemployees")
        oth_s = _int_kv("otheremployeesnotenrolled")
        wp_s = _int_kv("waitingperiodwp")
        wo_s = _int_kv("waivedwo")
        ne_s = _int_kv("noteligiblene")
        rc_s = _int_kv("refusedcoveragerc")
        und_s = _int_kv("coveragenotdetermined")
        wp_el = _int_kv("wpemployeeswithelectedplan")
        wp_ms = _int_kv("wpemployeesmissingplanelection")

        if tot_s is not None and tot_s != ee_count:
            findings.append(AuditFinding(
                severity="critical", category="population_or_dependent_integrity", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence=f"Census sheet has {ee_count} employee rows",
                summary=f"Summary Total Employees ({tot_s}) != Census sheet employee count ({ee_count}).",
                code="SUMMARY_TOTAL_MISMATCH",
            ))
        if None not in (tot_s, enr_s, oth_s) and (enr_s + oth_s) != tot_s:
            findings.append(AuditFinding(
                severity="critical", category="internal_contradiction", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence="Section 23 control: Enrolled + Other Not Enrolled = Total Employees",
                summary=f"Summary math mismatch: Enrolled ({enr_s}) + Other ({oth_s}) != Total ({tot_s}).",
                code="SUMMARY_ENROLLED_MATH_MISMATCH",
            ))
        if None not in (oth_s, wp_s, wo_s, ne_s, rc_s, und_s) and (wp_s + wo_s + ne_s + rc_s + und_s) != oth_s:
            findings.append(AuditFinding(
                severity="critical", category="internal_contradiction", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence="Section 23 control: WP + WO + NE + RC + Undetermined = Other Not Enrolled",
                summary=f"Summary non-enrolled breakdown ({wp_s}+{wo_s}+{ne_s}+{rc_s}+{und_s}) != Other Not Enrolled ({oth_s}).",
                code="SUMMARY_NON_ENROLLED_MATH_MISMATCH",
            ))
        if None not in (wp_s, wp_el, wp_ms) and (wp_el + wp_ms) != wp_s:
            findings.append(AuditFinding(
                severity="critical", category="internal_contradiction", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence="Section 23 control: WP With Plan + WP Missing Plan = WP",
                summary=f"Summary WP subcounts ({wp_el} + {wp_ms}) != WP ({wp_s}).",
                code="SUMMARY_WP_MATH_MISMATCH",
            ))
        if enr_s is not None and sec4_plan_enrollment_sum != enr_s:
            findings.append(AuditFinding(
                severity="critical", category="internal_contradiction", output_location=f"{workbook_path.name}!Summary Sheet",
                source_evidence="Section 23 control: sum of Section 4 plan Enrollment Counts = Enrolled Employees",
                summary=f"Sum of Section 4 plan enrollment counts ({sec4_plan_enrollment_sum}) != Enrolled Employees ({enr_s}).",
                code="SUMMARY_PLAN_ENROLLMENT_MISMATCH",
            ))

        # Marsh Group Info E5 Total Employees check
        if kind == "MARSH" and tot_s is not None:
            e5_val = ws["E5"].value
            if isinstance(e5_val, (int, float)) and int(e5_val) != tot_s:
                findings.append(AuditFinding(
                    severity="critical", category="internal_contradiction", output_location=f"{workbook_path.name}!Group Info + Census!E5",
                    source_evidence=f"Section 8.6 requires E5 Total Employees == Summary Sheet Total Employees ({tot_s})",
                    summary=f"Marsh E5 Total Employees ({int(e5_val)}) != Summary Sheet Total Employees ({tot_s}).",
                    code="MARSH_E5_TOTAL_MISMATCH",
                ))
    finally:
        wb.close()

    # Marsh-to-SBU reconciliation gate (Section 24.3 & 30.15)
    if kind == "MARSH" and sbu_path is not None:
        sbu_findings, sbu_meta = _check_saved_sbu_workbook(sbu_path)
        findings.extend(sbu_findings)
        if sbu_meta["ee_count"] != ee_count or sbu_meta["dep_count"] != dep_count:
            findings.append(AuditFinding(
                severity="critical", category="population_or_dependent_integrity",
                output_location=f"{sbu_path.name}!Census",
                source_evidence=f"Marsh finalized population: {ee_count} EEs, {dep_count} Deps",
                summary=(
                    f"Marsh-to-SBU population mismatch: SBU has {sbu_meta['ee_count']} EEs / {sbu_meta['dep_count']} Deps "
                    f"vs. Marsh {ee_count} EEs / {dep_count} Deps."
                ),
                code="MARSH_SBU_POPULATION_MISMATCH",
            ))
        if sbu_meta["ft_company_info"] is not None and sbu_meta["ft_company_info"] != ee_count:
            findings.append(AuditFinding(
                severity="critical", category="internal_contradiction",
                output_location=f"{sbu_path.name}!Company Info",
                source_evidence=f"Section 24.1 requires Company Info Full-Time Employees == Marsh Summary Total Employees ({ee_count})",
                summary=f"SBU Company Info Full-Time Employees ({sbu_meta['ft_company_info']}) != Marsh Total Employees ({ee_count}).",
                code="SBU_COMPANY_INFO_FT_MISMATCH",
            ))

    crit = [f for f in findings if f.severity == "critical"]
    return (len(crit) == 0), findings


# ---------------------------------------------- Scoped LLM Semantic Auditor -
def _auditor_llm_enabled() -> bool:
    if os.getenv("CENSUS_DISABLE_WORKBOOK_AUDITOR", "").strip().lower() in ("1", "true", "yes"):
        return False
    from census_config import ANTHROPIC_API_KEY, USE_LLM_FALLBACK
    return bool(USE_LLM_FALLBACK and ANTHROPIC_API_KEY and not ANTHROPIC_API_KEY.startswith("sk-ant-test"))


def _validate_audit_dict(raw: Any) -> dict[str, Any]:
    """Deterministically validate & filter LLM audit output to eliminate ungrounded hallucinations."""
    if not isinstance(raw, dict):
        return {"overall_status": "passed", "confidence_summary": "", "findings": [], "safe_summary_patches": []}
    status = str(raw.get("overall_status") or "passed").strip().lower()
    if status not in ("passed", "warnings", "failed"):
        status = "warnings"

    clean_findings: list[dict[str, Any]] = []
    for item in (raw.get("findings") or []):
        if not isinstance(item, dict):
            continue
        loc = clean(item.get("output_location", ""))
        ev = clean(item.get("source_evidence", ""))
        summ = clean(item.get("summary", ""))
        # Grounding gate: reject vague/ungrounded findings lacking concrete location, evidence, or summary
        if not (loc and ev and summ):
            continue
        sev = str(item.get("severity") or "medium").strip().lower()
        if sev not in VALID_SEVERITIES:
            sev = "medium"
        cat = str(item.get("category") or "other").strip().lower()
        if cat not in VALID_CATEGORIES:
            cat = "other"
        clean_findings.append({
            "severity": sev,
            "category": cat,
            "output_location": loc,
            "source_evidence": ev,
            "summary": summ,
            "recommended_fix": clean(item.get("recommended_fix", "")),
        })

    clean_patches: list[dict[str, Any]] = []
    for p in (raw.get("safe_summary_patches") or []):
        if not isinstance(p, dict):
            continue
        try:
            row_i = int(p.get("summary_row", 0))
        except Exception:
            continue
        old_s = str(p.get("old_substring") or "").strip()
        new_t = str(p.get("new_text") or "").strip()
        rsn = clean(p.get("reason", ""))
        if row_i >= 1 and old_s and new_t and old_s != new_t:
            clean_patches.append({
                "summary_row": row_i,
                "old_substring": old_s,
                "new_text": new_t,
                "reason": rsn,
            })

    clean_repairs: dict[str, list[dict[str, str]]] = {
        "exclude_employees": [],
        "status_overrides": [],
        "dependent_links": [],
        "field_fixes": [],
    }
    raw_repairs = raw.get("repair_actions")
    if isinstance(raw_repairs, dict):
        for ex in (raw_repairs.get("exclude_employees") or []):
            if isinstance(ex, dict) and clean(ex.get("person_name", "")):
                clean_repairs["exclude_employees"].append({
                    "person_name": clean(ex.get("person_name", "")),
                    "reason": clean(ex.get("reason", "")) or "Post-Generation Auditor exclusion",
                })
        for ov in (raw_repairs.get("status_overrides") or []):
            if isinstance(ov, dict) and clean(ov.get("person_name", "")) and clean(ov.get("coverage", "")):
                cov_u = clean(ov.get("coverage", "")).upper()
                if cov_u in ("EE", "ES", "EC", "FAM", "WO", "WP", "NE", "RC"):
                    clean_repairs["status_overrides"].append({
                        "person_name": clean(ov.get("person_name", "")),
                        "coverage": cov_u,
                        "cobra": clean(ov.get("cobra", "")).upper(),
                        "reason": clean(ov.get("reason", "")) or "Post-Generation Auditor status fix",
                    })
        for dl in (raw_repairs.get("dependent_links") or []):
            if isinstance(dl, dict) and clean(dl.get("dependent_name", "")) and clean(dl.get("subscriber_name", "")):
                clean_repairs["dependent_links"].append({
                    "dependent_name": clean(dl.get("dependent_name", "")),
                    "subscriber_name": clean(dl.get("subscriber_name", "")),
                    "reason": clean(dl.get("reason", "")) or "Post-Generation Auditor dependent link",
                })
        for ff in (raw_repairs.get("field_fixes") or []):
            if isinstance(ff, dict) and clean(ff.get("person_name", "")):
                g_u = clean(ff.get("gender", "")).upper()
                c_u = clean(ff.get("cobra", "")).upper()
                dob_s = clean(ff.get("dob", ""))
                zip_s = clean(ff.get("zip", ""))
                if any((g_u in ("M", "F"), dob_s, zip_s, c_u in ("Y", "N"))):
                    clean_repairs["field_fixes"].append({
                        "person_name": clean(ff.get("person_name", "")),
                        "gender": g_u if g_u in ("M", "F") else "",
                        "dob": dob_s,
                        "zip": zip_s,
                        "cobra": c_u if c_u in ("Y", "N") else "",
                        "reason": clean(ff.get("reason", "")) or "Adversarial Verifier field fix",
                    })

    return {
        "overall_status": status,
        "confidence_summary": clean(raw.get("confidence_summary", "")),
        "findings": clean_findings,
        "safe_summary_patches": clean_patches,
        "repair_actions": clean_repairs,
    }


def run_llm_workbook_audit(
    snapshot: dict[str, Any],
    *,
    docs: Optional[list[Any]] = None,
    extra_files: Optional[dict[str, str]] = None,
    repair_actions_out: Optional[dict[str, Any]] = None,
) -> tuple[bool, str, list[AuditFinding], list[SafeSummaryPatch]]:
    """Execute one compact, schema-validated LLM QA review of the generated deliverables.

    Prefers native Anthropic Tool Use (`run_python` + `submit_workbook_audit` via `agent_orchestrator`) so
    Claude can verify exact counts on the saved workbooks and return structured dicts without truncation;
    falls back cleanly to `llm_client.extract_json` when needed.
    """
    if not _auditor_llm_enabled():
        return False, "", [], []

    # 1. Preferred path: Native Anthropic Tool Use (only when real API key is active, not monkeypatched unit tests)
    try:
        from census_config import ANTHROPIC_API_KEY
        if ANTHROPIC_API_KEY and not ANTHROPIC_API_KEY.startswith("sk-ant-test") and os.getenv("PYTEST_CURRENT_TEST", "") == "":
            from agent_orchestrator import run_tool_based_workbook_audit
            ok, conf_s, f_dicts, p_dicts = run_tool_based_workbook_audit(
                snapshot, docs=docs, extra_files=extra_files, repair_actions_out=repair_actions_out,
            )
            if ok:
                return (
                    True,
                    conf_s,
                    [AuditFinding(**f, source="llm") for f in f_dicts],
                    [SafeSummaryPatch(**p) for p in p_dicts],
                )
    except Exception as _tool_exc:
        log.warning("Tool-based workbook audit skipped (%s); falling back to JSON extraction.", _tool_exc)

    from llm_client import (
        extract_json,
        get_instruction_doc_name,
        get_scoped_instructions,
        set_current_tracking,
    )

    wb_name = snapshot["workbook"]["workbook_name"]
    set_current_tracking(file_name=wb_name, step_name="workbook_auditor")
    doc_name = get_instruction_doc_name()
    scoped_rules = get_scoped_instructions("audit")

    prompt = f"""You are the Post-Generation Underwriting QA Auditor operating under {doc_name}.

SCOPED GOVERNING RULES:
{scoped_rules}

TASK:
Review the ALREADY-GENERATED Excel deliverable snapshot, Summary Sheet, SBU summary, and Missing Information Email
against the Source Submission Ground Truth below.
Flag ONLY real, concrete, evidence-backed defects across these 7 dimensions:
1. Internal contradictions (e.g. Group Info Current PEO = 'Paychex' while Summary says 'not currently with a PEO').
2. Column heading vs value semantics (e.g. individual Subscriber IDs placed under 'Invoice Group #').
3. Missing available source details (e.g. blank plan names when a single medical SBC exists; blank IDs/tiers/renewal date).
4. Non-medical leakage or ancillary-only erasure (e.g. dental/vision included in medical premiums, or a waived employee billed for dental/vision marked 'Not on invoice').
5. Financial reconciliation gaps or unexplained variances between medical, non-medical, credits, and Total Amount Due.
6. Dependent/population/audit-count integrity (e.g. dependents classified as employees, blank dependent coverage, invoice-only rows leaking into Census A-J or SBU, stale audit counts).
7. Missing Information Email accuracy (false SBC or Renewal requests when already provided or not required under the PEO 90-day rule).

RULES FOR OUTPUT:
- If the workbook is accurate and internally consistent, return overall_status="passed" and findings=[] (DO NOT invent nitpicks).
- Every finding MUST cite an exact output_location AND concrete source_evidence.
- Only propose safe_summary_patches for clear prose contradictions on the Summary sheet (never alter numbers or census rows).

Return ONLY a single valid JSON object with exact top-level keys:
{{"overall_status": "passed|warnings|failed", "confidence_summary": "...", "findings": [{{"severity": "...", "category": "...", "output_location": "...", "source_evidence": "...", "summary": "...", "recommended_fix": "..."}}], "safe_summary_patches": [{{"summary_row": 1, "old_substring": "...", "new_text": "...", "reason": "..."}}]}}

DELIVERABLE SNAPSHOT & SOURCE GROUND TRUTH:
{snapshot['digest_text']}
"""
    try:
        raw = extract_json(
            prompt,
            max_tokens=6144,
            effort="medium",
            output_schema=AUDIT_SCHEMA,
            use_structured_output=True,
            validator_fn=lambda d: _validate_audit_dict(d) if (isinstance(d, dict) and "overall_status" in d) else {},
        )
        if not isinstance(raw, dict) or "overall_status" not in raw:
            log.warning("Post-Generation LLM Workbook Audit returned empty JSON; keeping deterministic audit only.")
            return False, "", [], []
        validated = _validate_audit_dict(raw)
        findings_out = [
            AuditFinding(
                severity=f["severity"],
                category=f["category"],
                output_location=f["output_location"],
                source_evidence=f["source_evidence"],
                summary=f["summary"],
                recommended_fix=f["recommended_fix"],
                source="llm",
            )
            for f in validated["findings"]
        ]
        patches_out = [
            SafeSummaryPatch(
                summary_row=p["summary_row"],
                old_substring=p["old_substring"],
                new_text=p["new_text"],
                reason=p["reason"],
            )
            for p in validated["safe_summary_patches"]
        ]
        return True, validated["confidence_summary"], findings_out, patches_out
    except Exception as exc:
        log.warning("Post-Generation LLM Workbook Audit skipped (deterministic audit still active): %s", exc)
        return False, "", [], []


# ----------------------------------------- Non-Destructive Summary Patching -
def apply_safe_workbook_patches(
    workbook_path: Path,
    patches: list[SafeSummaryPatch],
    unresolved_findings: list[AuditFinding],
) -> list[SafeSummaryPatch]:
    """Apply provably safe Summary-sheet text repairs and append QA Audit flags only if critical/high issues remain.

    NEVER touches Census underwriting columns (A-L) or numeric formulas.
    """
    high_or_crit = [f for f in unresolved_findings if f.severity in ("critical", "high")]
    if not patches and not high_or_crit:
        return []

    wb = openpyxl.load_workbook(workbook_path)
    sum_sheet_name = (
        "Summary Sheet" if "Summary Sheet" in wb.sheetnames
        else ("Summary" if "Summary" in wb.sheetnames else None)
    )
    if sum_sheet_name is None:
        wb.close()
        return []
    ws_sum = wb[sum_sheet_name]

    applied: list[SafeSummaryPatch] = []
    modified = False
    for p in patches:
        if p.summary_row < 1 or p.summary_row > ws_sum.max_row:
            continue
        cell = ws_sum.cell(p.summary_row, 1)
        val = cell.value
        # Safety gate: never overwrite formulas or numeric cells
        if not isinstance(val, str) or val.startswith("="):
            continue
        if p.old_substring.lower() in val.lower():
            cell.value = p.new_text
            p.applied = True
            applied.append(p)
            modified = True

    # Section 23 strictly forbids appending extra/audit sections onto the standardized 'Summary Sheet'.
    # Only legacy synthetic workbooks with a 'Summary' sheet receive inline QA Audit Flags;
    # approved 'Summary Sheet' deliverables keep QA audit flags exclusively in internal diagnostics.
    remaining = [f for f in high_or_crit if not any(
        ap.applied and f"{sum_sheet_name}!A{ap.summary_row}" == f.output_location for ap in applied
    )]
    if remaining and sum_sheet_name == "Summary":
        from openpyxl.styles import Font, PatternFill
        r = ws_sum.max_row + 2
        hdr_cell = ws_sum.cell(r, 1, "Post-Generation QA Audit Flags")
        hdr_cell.font = Font(name="Calibri", size=11, bold=True, color="FFFFFFFF")
        hdr_cell.fill = PatternFill("solid", fgColor="FFC00000")
        r += 1
        for col_i, h_lbl in enumerate(["Severity / Location", "Issue Summary", "Source Evidence"], start=1):
            c = ws_sum.cell(r, col_i, h_lbl)
            c.font = Font(name="Calibri", size=10, bold=True)
        r += 1
        for f in remaining:
            ws_sum.cell(r, 1, f"[{f.severity.upper()}] {f.output_location}").font = Font(name="Calibri", size=10, bold=True, color="FF9C0006")
            ws_sum.cell(r, 2, f.summary).font = Font(name="Calibri", size=10)
            ws_sum.cell(r, 3, f.source_evidence).font = Font(name="Calibri", size=10)
            r += 1
        modified = True

    if modified:
        wb.save(workbook_path)
    wb.close()
    return applied


# ------------------------------------------------------------ Orchestrator -
def audit_generated_deliverables(
    workbook_path: Path,
    *,
    sbu_path: Optional[Path] = None,
    email_text: str = "",
    docs: list[Any] | None = None,
    roles: dict[str, list[Any]] | None = None,
    blueprint: Any = None,
    prospect: Any = None,
    selected_invoices: list[Any] | None = None,
    findings: Any = None,
    apply_patches: bool = True,
) -> WorkbookAuditReport:
    """Run full Post-Generation Audit (Deterministic + Scoped LLM) on the saved deliverables."""
    snapshot = build_workbook_audit_snapshot(
        workbook_path,
        sbu_path=sbu_path,
        email_text=email_text,
        docs=docs,
        roles=roles,
        blueprint=blueprint,
        prospect=prospect,
        selected_invoices=selected_invoices,
        findings=findings,
    )

    det_findings, det_patches = run_deterministic_output_audit(
        snapshot,
        docs=docs,
        roles=roles,
        prospect=prospect,
        selected_invoices=selected_invoices,
        findings=findings,
    )
    _audit_extra_files: dict[str, str] = {}
    if workbook_path and Path(workbook_path).exists():
        _audit_extra_files[Path(workbook_path).name] = str(Path(workbook_path).resolve())
    if sbu_path and Path(sbu_path).exists():
        _audit_extra_files[Path(sbu_path).name] = str(Path(sbu_path).resolve())
    _repair_actions: dict[str, list[dict[str, str]]] = {}
    llm_ok, conf_summary, llm_findings, llm_patches = run_llm_workbook_audit(
        snapshot, docs=docs, extra_files=_audit_extra_files or None, repair_actions_out=_repair_actions,
    )

    # Deduplicate LLM findings that overlap an already-caught deterministic finding on the same category/location
    merged: list[AuditFinding] = list(det_findings)
    det_keys = {(f.category, f.output_location.lower()) for f in det_findings}
    for lf in llm_findings:
        key = (lf.category, lf.output_location.lower())
        if key not in det_keys:
            merged.append(lf)

    all_patches: list[SafeSummaryPatch] = list(det_patches)
    patched_rows = {p.summary_row for p in det_patches}
    for lp in llm_patches:
        if lp.summary_row not in patched_rows:
            all_patches.append(lp)

    applied_patches: list[SafeSummaryPatch] = []
    if apply_patches:
        applied_patches = apply_safe_workbook_patches(workbook_path, all_patches, merged)

    # Remove findings that were cleanly auto-patched on the Summary sheet from unresolved critical count
    patched_locs = {f"Summary!A{p.summary_row}" for p in applied_patches if p.applied}
    unresolved = [f for f in merged if f.output_location not in patched_locs]

    if any(f.severity == "critical" for f in unresolved):
        status = "failed"
    elif any(f.severity in ("high", "medium") for f in unresolved):
        status = "warnings"
    else:
        status = "passed"

    report = WorkbookAuditReport(
        overall_status=status,
        llm_executed=llm_ok,
        confidence_summary=conf_summary or (
            "All post-generation deterministic integrity checks passed."
            if not unresolved else f"{len(unresolved)} post-generation audit finding(s) flagged."
        ),
        findings=unresolved,
        patches_applied=applied_patches,
        repair_actions=_repair_actions,
    )
    if report.passed:
        log.info(
            "✅ [WORKBOOK AUDITOR] PASSED | %s | LLM=%s | Auto-Patches=%d",
            workbook_path.name, "YES" if llm_ok else "OFFLINE", len(applied_patches),
        )
    else:
        log.warning(
            "⚠️ [WORKBOOK AUDITOR] %s | %s | Findings=%d (Critical=%d, High=%d) | LLM=%s",
            status.upper(), workbook_path.name, len(unresolved),
            report.critical_count, report.high_count, "YES" if llm_ok else "OFFLINE",
        )
        for uf in unresolved:
            log.warning("      * [%s/%s] %s: %s", uf.severity.upper(), uf.source, uf.output_location, uf.summary)
    return report
