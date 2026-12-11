"""Dynamic workbook writer for approved RAPT, Marsh, and SBU templates.

Follows the Controlling Unified Medical Submission Instructions:
- Section 8.3 / 8.5 / 8.6 / 8.7: Preserve approved template worksheets, headers,
  hint rows, merges, dropdowns, reference blocks, and instruction rows.
- Section 8.3 / 30.15: Zero bold formatting in any populated data cell across
  RAPT (A:Z Row 21+), Marsh (A:U Row 14+), SBU (A:M Row 5+), and Summary Sheet
  value/table data rows; required discrepancy highlighting uses font color only.
- Section 16.2A / 16.5: Preserve exact census vs. invoice plan-name separation;
  never append invoice-only people as confirmed census rows (report them in the
  Summary Sheet Discrepancy Summary and Missing Information Email).
- Section 23: Populate the template's existing 'Summary Sheet' in-place using
  the standardized 6-section structure without creating legacy/extra sheets.
- Section 24: Reconcile finalized Marsh population into SBU with 'M'/'F'
  Biological Sex and employee-only 'Y'/'N' Waived rules (WO -> Y; WP/NE/RC -> N;
  dependents blank).
"""
from __future__ import annotations

from collections import defaultdict
from copy import copy
from datetime import datetime
import math
from pathlib import Path
import re
from typing import Any, Optional

import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import census_config as C
from models import Census, Findings, Prospect, RowResult
from rules.s09_s21_status_precedence import (
    is_non_enrollment_plan_text,
    is_sbu_waived,
    resolve_dependent_display_coverage,
)
from utils import is_valid_person_name, norm_key, std_zip

THIN = Side(style="thin", color="FFBFBFBF")
THIN_DARK = Side(style="thin", color="FF000000")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HDR_FILL = PatternFill("solid", fgColor=C.BLUE_HEADER)
SEC_FILL = PatternFill("solid", fgColor=C.SUMMARY_SECTION_FILL)
TBL_TITLE_FILL = PatternFill("solid", fgColor=C.SUMMARY_TABLE_TITLE_FILL)
COL_HDR_FILL = PatternFill("solid", fgColor=C.SUMMARY_COL_HEADER_FILL)
GREEN_FILL = PatternFill("solid", fgColor=C.GREEN_HEADER_FILL)

_INVALID_PLAN_TOKENS = {"", "NA", "N/A", "NONE", "WAIVED", "NOT ELIGIBLE", "COST"}
_NON_ENROLLED_CODES = {"WO", "WP", "NE", "RC"}


# =========================================================== style helpers ===
def _copy_style(src, dst, *, force_regular: bool = False) -> None:
    """Copy cell styles from `src` to `dst`, optionally clearing any inherited bold."""
    dst.border = copy(src.border)
    dst.fill = copy(src.fill)
    dst.alignment = copy(src.alignment)
    dst.number_format = src.number_format
    dst.protection = copy(src.protection)
    f = copy(src.font)
    if force_regular and f.bold:
        f = Font(
            name=f.name,
            sz=f.sz,
            bold=False,
            italic=f.italic,
            underline=f.underline,
            strike=f.strike,
            color=f.color,
        )
    dst.font = f


def _regular_font(base: Font, color: str | None = None) -> Font:
    """Return a strictly regular-weight (non-bold) Font based on `base`."""
    return Font(
        name=base.name or "Calibri",
        sz=base.sz or 11,
        bold=False,
        color=color if color is not None else "FF000000",
    )


def _clear_bold_on_cell(cell) -> None:
    """Ensure a populated data cell has regular weight (bold=False) while preserving font color."""
    if isinstance(cell, MergedCell):
        return
    if isinstance(cell.value, CellRichText):
        new_blocks = []
        changed = False
        for item in cell.value:
            if isinstance(item, TextBlock) and item.font and item.font.b:
                nf = copy(item.font)
                nf.b = False
                new_blocks.append(TextBlock(nf, item.text))
                changed = True
            else:
                new_blocks.append(item)
        if changed:
            cell.value = CellRichText(*new_blocks)
    f = cell.font
    if f and f.bold:
        cell.font = Font(
            name=f.name or "Calibri",
            sz=f.sz or 11,
            bold=False,
            italic=f.italic,
            underline=f.underline,
            strike=f.strike,
            color=f.color,
        )


def _ensure_thin_border(cell, side: Side = THIN) -> None:
    """Ensure all four sides of a non-merged cell carry at least a thin border."""
    b = cell.border
    left = b.left if (b and b.left and b.left.style) else side
    right = b.right if (b and b.right and b.right.style) else side
    top = b.top if (b and b.top and b.top.style) else side
    bottom = b.bottom if (b and b.bottom and b.bottom.style) else side
    cell.border = Border(left=left, right=right, top=top, bottom=bottom)


def _apply_range_borders(ws, min_row: int, max_row: int, min_col: int, max_col: int, side: Side = THIN) -> None:
    """Apply thin all-cell borders across `[min_row..max_row, min_col..max_col]`."""
    for r in range(min_row, max_row + 1):
        for c in range(min_col, max_col + 1):
            cell = ws.cell(r, c)
            _ensure_thin_border(cell, side=side)


def _apply_merged_box_border(ws, min_row: int, max_row: int, min_col: int, max_col: int, side: Side = THIN) -> None:
    """Apply clean outer borders around a merged block so Excel displays a complete box."""
    for r in range(min_row, max_row + 1):
        for c in range(min_col, max_col + 1):
            cell = ws.cell(r, c)
            b = cell.border
            cell.border = Border(
                left=side if c == min_col else (b.left if b else None),
                right=side if c == max_col else (b.right if b else None),
                top=side if r == min_row else (b.top if b else None),
                bottom=side if r == max_row else (b.bottom if b else None),
            )


def _rich_notes(notes: list, base: Font):
    """One cell, several notes - red/orange font colors only (NEVER bold)."""
    if not notes:
        return None
    norm = []
    for item in notes:
        if isinstance(item, str):
            t, c = item, False
        else:
            t, c = item[0], item[1]
        if c is True or c == "red":
            color = C.RED
        elif c == "orange" or "verify dependent eligibility" in str(t):
            color = C.ORANGE
        else:
            color = "FF000000"
        norm.append((str(t), color))

    colors = {col for _, col in norm}
    if len(colors) == 1:
        single_color = list(colors)[0]
        return "; ".join(t for t, _ in norm), single_color

    parts = []
    for k, (t, col) in enumerate(norm):
        txt = t + ("; " if k < len(norm) - 1 else "")
        parts.append(TextBlock(InlineFont(rFont=base.name or "Calibri", sz=base.sz or 11, b=False, color=col), txt))
    return CellRichText(*parts), None


def _set_notes(cell, notes, base: Font) -> None:
    out = _rich_notes(notes, base)
    if out is None:
        return
    val, single_color = out
    cell.value = val
    if single_color:
        cell.font = _regular_font(base, color=single_color)


def _next_writable_cell_right(ws, row: int, col: int) -> str:
    """Return the coordinate of the first non-MergedCell to the right of (row, col) on the same row."""
    nc = col + 1
    while nc <= 26 and isinstance(ws.cell(row, nc), MergedCell):
        nc += 1
    return f"{get_column_letter(nc)}{row}"


def _write_ws_coord_safe(ws, coord: str, val):
    """Write value to worksheet coordinate, resolving top-left cell if coordinate is inside a merged range."""
    target = ws[coord]
    if isinstance(target, MergedCell):
        for rng in ws.merged_cells.ranges:
            if coord in rng:
                target = ws.cell(rng.min_row, rng.min_col)
                break
    target.value = val
    return target


def _write_cell_safe(ws, row: int, col: int, val):
    """Write value to `(row, col)` safely without raising on MergedCell."""
    cell = ws.cell(row, col)
    if isinstance(cell, MergedCell):
        for rng in ws.merged_cells.ranges:
            if rng.min_row <= row <= rng.max_row and rng.min_col <= col <= rng.max_col:
                cell = ws.cell(rng.min_row, rng.min_col)
                break
    cell.value = val
    return cell


def _normalize_match_pct(match_pct: Optional[float]) -> Optional[float]:
    if match_pct is None:
        return None
    if match_pct >= 100:
        return 1.0
    if match_pct == 0:
        return 0.0
    return round(match_pct / 100.0, 4) if match_pct > 1 else round(match_pct, 4)


def _format_cell_display_len(val: Any, num_fmt: str = "") -> int:
    """Estimate visible display width (single-line or longest line) for auto-fit."""
    if val is None:
        return 0
    if isinstance(val, CellRichText):
        txt = "".join(str(b.text if isinstance(b, TextBlock) else b) for b in val)
    elif hasattr(val, "strftime"):
        txt = "MM/DD/YYYY"
    elif isinstance(val, (int, float)):
        if "%" in (num_fmt or ""):
            txt = f"{val * 100:.1f}%"
        elif "$" in (num_fmt or "") or "#,##0" in (num_fmt or ""):
            txt = f"${val:,.2f}"
        else:
            txt = str(val)
    else:
        txt = str(val)
    lines = txt.splitlines() or [""]
    return max(len(ln) for ln in lines)


def _autofit_table_columns(
    ws,
    min_col: int,
    max_col: int,
    header_row: int,
    first_data_row: int,
    last_data_row: int,
    *,
    min_width: float = 8.0,
    max_width: float = 50.0,
    wrap_cols: set[int] | None = None,
    preserve_header_widths: bool = False,
) -> None:
    """Auto-fit column widths within `[min_width, max_width]` and fit wrapped row heights."""
    wrap_cols = wrap_cols or set()
    col_widths: dict[int, float] = {}
    for col in range(min_col, max_col + 1):
        letter = get_column_letter(col)
        existing = float(ws.column_dimensions[letter].width or 0.0)
        best = 0
        # Consider header first line (preserve readable width for multi-line template headers)
        hdr_val = ws.cell(header_row, col).value
        if hdr_val is not None:
            if preserve_header_widths and existing > 0:
                best = max(best, int(min(existing, max_width)))
            else:
                first_hdr_line = str(hdr_val).splitlines()[0] if str(hdr_val).strip() else ""
                best = max(best, len(first_hdr_line) + 3)
        for r in range(first_data_row, last_data_row + 1):
            c = ws.cell(r, col)
            if c.value is not None:
                best = max(best, _format_cell_display_len(c.value, str(c.number_format or "")) + 3)
        width = max(min_width, min(max_width, float(best)))
        ws.column_dimensions[letter].width = round(width, 1)
        col_widths[col] = width

    # Fit row heights for rows with wrapped text so lines are never clipped
    for r in range(first_data_row, last_data_row + 1):
        max_lines = 1
        for col in wrap_cols:
            c = ws.cell(r, col)
            if c.value is None:
                continue
            txt = (
                "".join(str(b.text if isinstance(b, TextBlock) else b) for b in c.value)
                if isinstance(c.value, CellRichText)
                else str(c.value)
            )
            if not txt.strip():
                continue
            w = max(12.0, col_widths.get(col, 30.0) - 2.0)
            lines = sum(max(1, math.ceil(len(part) / w)) for part in txt.splitlines())
            max_lines = max(max_lines, lines)
        if max_lines > 1:
            ws.row_dimensions[r].height = max(float(ws.row_dimensions[r].height or 16.0), min(180.0, max_lines * 15.0 + 4.0))


def _canonical_included_people(census: Census) -> list:
    """Return canonical included census records (employees + medical dependents) excluding
    duplicates, excluded workers (PT/terminated), and invoice-only discrepancies (Section 16.5)."""
    included = [
        p for p in census.people
        if not getattr(p, "is_duplicate", False)
        and not getattr(p, "invoice_only", False)
        and not str(getattr(p, "disposition", "") or "").startswith("EXCLUDE_")
    ]
    # Re-sequence sequential Data Row numbers strictly over included records
    seq = 1
    for p in included:
        p.row_no = seq
        seq += 1
    for p in included:
        if p.role != "EE":
            p.sub_row = p.employee.row_no if (p.employee and p.employee.row_no) else None
        else:
            p.sub_row = None
    return included


def _person_extra_field(p, *keys: str) -> Any:
    """Read optional supplementary field (email/phone/tobacco/etc.) from Person or Person.raw_data."""
    for k in keys:
        v = getattr(p, k, None)
        if v not in (None, ""):
            return v
    rd = getattr(p, "raw_data", None) or {}
    if isinstance(rd, dict):
        for k in keys:
            for rk, rv in rd.items():
                if norm_key(str(rk)) == norm_key(k) and rv not in (None, ""):
                    return rv
    return None


def _clean_plan_text(plan: Optional[str]) -> Optional[str]:
    if not plan:
        return None
    p = re.sub(r"\s+copy\b", "", str(plan), flags=re.I).strip()
    if p.upper() in _INVALID_PLAN_TOKENS:
        return None
    return p


def _normalize_rapt_tier(tier: Optional[str]) -> Optional[str]:
    if not tier:
        return None
    t = str(tier).strip().upper()
    if t in ("EF", "FAMILY"):
        return "FAM"
    return t


def _normalize_marsh_coverage(cov: Optional[str]) -> Optional[str]:
    if not cov:
        return None
    c = str(cov).strip().upper()
    if c in ("FAM", "FAMILY"):
        return "EF"
    if c == "OC":
        return "WO"
    if c == "DP":
        return "ES"
    return c if c in set(C.MARSH_APPROVED_COVERAGE) else c


def _format_summary_address(prospect: Prospect) -> str:
    """Format Prospect Address as 'Street, City, ST 12345' with standardized 5-digit ZIP."""
    street = (prospect.address or "").strip().rstrip(",")
    csz = (prospect.city_state_zip or "").strip()
    if csz:
        m = re.search(r"\b(\d{5})(?:-\d{4})?\b", csz)
        if m:
            csz = re.sub(r"\b(\d{5})-\d{4}\b", r"\1", csz)
    if street and csz:
        if csz.lower() in street.lower():
            return street
        return f"{street}, {csz}"
    return street or csz


def _ensure_comparison_headers(ws, hdr_row: int, expected_headers: list[str], comp_cols: dict[str, int], default_start_col: int) -> None:
    """Verify pre-built comparison headers exist intact; repair ONLY if missing or altered,
    never writing into a MergedCell or overwriting valid template headers."""
    donor_col = max(1, default_start_col - 1)
    hdr_src = ws.cell(hdr_row, donor_col)
    for idx, title in enumerate(expected_headers):
        canon = C._COMP_HEADER_CANONICAL.get(C._norm_hdr(title))
        col = comp_cols.get(canon, default_start_col + idx) if canon else (default_start_col + idx)
        cell = ws.cell(hdr_row, col)
        if isinstance(cell, MergedCell):
            continue
        existing_norm = C._norm_hdr(cell.value)
        if existing_norm == C._norm_hdr(title):
            # Template header already intact; preserve exact template formatting and ensure green fill
            if not (cell.fill and cell.fill.fill_type == "solid"):
                cell.fill = GREEN_FILL
            continue
        # Missing or altered header -> repair safely
        cell.value = title
        _copy_style(hdr_src, cell)
        cell.fill = GREEN_FILL
        cell.font = Font(
            name=hdr_src.font.name or "Calibri",
            sz=hdr_src.font.sz or 11,
            bold=True,
            color="FF000000",
        )
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


# ============================================================ RAPT sheet ====
def _inspect_rapt_layout(ws) -> tuple[dict[str, str], int, int, int, dict[str, int]]:
    """Dynamically inspect the live RAPT worksheet to resolve prospect cells, header row, and columns.

    Scans rows 1..35 so updated Row 20/21 layouts (and any future row shifts) are detected
    dynamically without colliding with merged ranges. Also normalizes legacy 'REI Sales Person'
    label text to 'DHR Sales Person' only when present.
    """
    cells = dict(C.PROSPECT_CELLS)
    layout = C.resolve_template_layout(ws.parent, "RAPT") if getattr(ws, "parent", None) is not None else None

    if layout:
        hdr_row = layout["header_row"]
        first_data_row = layout["first_data_row"]
        comp_start_col = layout["comp_start_col"]
        tc = dict(layout["census_cols"])
    else:
        hdr_row = C.HEADER_ROW
        first_data_row = C.FIRST_DATA_ROW
        comp_start_col = C.COMPARISON_START_COL
        tc = dict(C.TEMPLATE_COLS)
        for r in range(1, min(ws.max_row + 1, 35)):
            row_n = [C._norm_hdr(ws.cell(r, c).value) for c in range(1, min(ws.max_column + 1, 20))]
            if "firstname" in row_n and "lastname" in row_n:
                hdr_row = r
                first_data_row = r + 1
                break

    # Scan prospect metadata header block dynamically (rows 1 .. hdr_row - 1)
    for r in range(1, hdr_row):
        for c in range(1, 13):
            cell = ws.cell(r, c)
            if isinstance(cell, MergedCell):
                continue
            val = cell.value
            if not val or not isinstance(val, str):
                continue
            if "REI Sales Person" in val:
                cell.value = val.replace("REI Sales Person", "DHR Sales Person")
                val = cell.value
            k = norm_key(val.rstrip(":"))
            val_coord = _next_writable_cell_right(ws, r, c)
            if "proposedeffectivedate" in k or k == "effectivedate":
                cells["effective_date"] = val_coord
            elif "sic" in k or "naics" in k:
                cells["sic"] = val_coord
            elif k in ("companyname", "groupname", "prospectname"):
                cells["company"] = val_coord
            elif k in ("address", "hqaddress"):
                cells["address"] = val_coord
            elif "city" in k and "zip" in k:
                cells["city_state_zip"] = val_coord
            elif k == "contact":
                cells["contact_name"] = val_coord
            elif k == "title":
                cells["contact_title"] = val_coord
            elif k == "phone":
                cells["contact_phone"] = val_coord
            elif k in ("email", "emailaddress"):
                cells["contact_email"] = val_coord
            elif "broker" in k or "refer" in k:
                cells["referral"] = val_coord
            elif "salesperson" in k:
                cells["sales_person"] = val_coord
            elif "eligibleforcobra" in k:
                cells["cobra_eligible_yn"] = val_coord
            elif "indicatenumberofemployees" in k:
                cells["cobra_eligible_count"] = val_coord

    return cells, hdr_row, first_data_row, comp_start_col, tc


def _find_rapt_instruction_row(ws, first_data_row: int) -> Optional[int]:
    """Locate the RAPT template's 'Instructions:' row dynamically below `first_data_row`."""
    for r in range(first_data_row, ws.max_row + 1):
        val = str(ws.cell(r, 1).value or "").strip().lower()
        if val.startswith("instructions:"):
            return r
    return None


def write_census_sheet(ws, census: Census, prospect: Prospect, results: dict[int, RowResult], tracer=None) -> None:
    """Populate the approved RAPT 'Census Sheet' dynamically without mutating sheet name or merges."""
    cells, hdr_row, first_data_row, comp_start_col, tc = _inspect_rapt_layout(ws)
    comp_cols = C.resolve_comparison_columns(ws, hdr_row, C.COMPARISON_HEADERS, comp_start_col)
    last_col = max(max(tc.values()), max(comp_cols.values()) if comp_cols else comp_start_col)

    # 1. Prospect metadata block (resolved dynamically from live worksheet labels)
    if prospect.effective_date:
        eff_cell = _write_ws_coord_safe(ws, cells["effective_date"], prospect.effective_date)
        eff_cell.number_format = "mm/dd/yyyy"
    prospect_field_map = {
        "sic": prospect.sic,
        "company": prospect.company,
        "address": prospect.address,
        "city_state_zip": prospect.city_state_zip,
        "contact_name": prospect.contact_name,
        "contact_phone": prospect.contact_phone,
        "contact_email": prospect.contact_email,
        "referral": prospect.referral,
        "sales_person": prospect.sales_person,
    }
    for key, val in prospect_field_map.items():
        if val and key in cells:
            _write_ws_coord_safe(ws, cells[key], val)

    # 2. Verify pre-built comparison headers in R20:Z20 (never overwrite intact template headers or MergedCells)
    _ensure_comparison_headers(ws, hdr_row, C.COMPARISON_HEADERS, comp_cols, comp_start_col)

    # 3. Canonical included population (excluding duplicates, PT/terminated, and invoice-only per Section 16.5)
    included_people = _canonical_included_people(census)

    # 4. Capacity guard: insert rows above RAPT instruction row (Row 93) when >72 rows needed
    instr_row = _find_rapt_instruction_row(ws, first_data_row)
    if instr_row is not None:
        capacity = instr_row - first_data_row
        if len(included_people) > capacity:
            extra = len(included_people) - capacity
            ws.insert_rows(instr_row, amount=extra)

    body_src = {col: ws.cell(first_data_row, col) for col in range(1, last_col + 1)}
    base_font = _regular_font(body_src[tc.get("first", 2)].font)

    # 5. Populate data rows (regular weight only, exact A-Q census & R-Z comparison mapping)
    row = first_data_row
    last_data_row = first_data_row - 1
    wrap_cols = {c_i for k, c_i in comp_cols.items() if k in ("notes", "inv_plan", "result")}
    if "plan" in tc:
        wrap_cols.add(tc["plan"])

    has_any_comparison = any(
        (rr is not None and (rr.inv is not None or bool(rr.inv_name) or bool(rr.result and rr.result != "Dependent")))
        for rr in (results or {}).values()
    )

    for p in included_people:
        r = row
        row += 1
        last_data_row = r

        for col in range(1, last_col + 1):
            cell = ws.cell(r, col)
            _copy_style(body_src[col], cell, force_regular=True)
            cell.font = _regular_font(base_font)
            cell.number_format = "General"
            is_left = col in (
                tc.get("first"), tc.get("last"), tc.get("plan"), tc.get("email"),
                comp_cols.get("inv_name"), comp_cols.get("result"),
                comp_cols.get("notes"), comp_cols.get("inv_plan"),
            )
            cell.alignment = Alignment(
                wrap_text=(col in wrap_cols),
                vertical="center",
                horizontal="left" if is_left else "center",
            )

        # ---- Census columns A..Q ----
        c_row = _write_cell_safe(ws, r, tc["data_row"], p.row_no or None)
        c_row.number_format = "0"
        _write_cell_safe(ws, r, tc["first"], p.first if is_valid_person_name(p.first) else None)
        _write_cell_safe(ws, r, tc["last"], p.last if is_valid_person_name(p.last) else (p.last or None))
        _write_cell_safe(ws, r, tc["gender"], p.gender or None)
        if p.dob:
            c_dob = _write_cell_safe(ws, r, tc["dob"], p.dob)
            c_dob.number_format = "mm/dd/yyyy"
        if p.zip:
            z_val, z_ok = std_zip(p.zip)
            if z_ok and z_val:
                c_zip = _write_cell_safe(ws, r, tc["zip"], z_val[:5])
                c_zip.number_format = "@"

        rel_code = "EE" if p.role == "EE" else ("SP" if p.role in ("SP", "DP") else "CH")
        _write_cell_safe(ws, r, tc["relationship"], rel_code)

        if p.role != "EE":
            sub_emp = p.employee
            if sub_emp is not None and sub_emp.row_no:
                c_dep = _write_cell_safe(ws, r, tc["dep_of"], sub_emp.row_no)
                c_dep.number_format = "0"
            else:
                _write_cell_safe(ws, r, tc["dep_of"], None)
            # Section 8.5 / 9: dependent row inherits subscriber's validated family tier
            dep_cov = _normalize_rapt_tier(
                resolve_dependent_display_coverage(p.coverage, sub_emp.coverage if sub_emp else "")
            )
            _write_cell_safe(ws, r, tc["coverage"], dep_cov or None)
            dep_cobra = (p.cobra or (sub_emp.cobra if sub_emp else "") or "N").strip().upper()
            _write_cell_safe(ws, r, tc["cobra"], "Y" if dep_cobra == "Y" else "N")
            _write_cell_safe(ws, r, tc["plan"], None)
            _write_cell_safe(ws, r, tc["premium"], None)
            if "email" in tc:
                _write_cell_safe(ws, r, tc["email"], None)
        else:
            _write_cell_safe(ws, r, tc["dep_of"], None)
            ee_cov = _normalize_rapt_tier(p.coverage)
            _write_cell_safe(ws, r, tc["coverage"], ee_cov or None)
            ee_cobra = (p.cobra or "N").strip().upper()
            _write_cell_safe(ws, r, tc["cobra"], "Y" if ee_cobra == "Y" else "N")

            rr = results.get(id(p))
            _is_non_enr_or_blank = (not ee_cov) or (ee_cov in _NON_ENROLLED_CODES)
            _raw_p_plan = _clean_plan_text(p.plan)
            if _raw_p_plan and is_non_enrollment_plan_text(_raw_p_plan):
                _raw_p_plan = None
            census_plan = _raw_p_plan if not _is_non_enr_or_blank else (_raw_p_plan if ee_cov == "WP" else None)
            census_prem = p.premium if (not _is_non_enr_or_blank and p.premium is not None) else None
            used_mup = bool(rr and rr.used_most_used_plan)
            if used_mup and not _is_non_enr_or_blank:
                # Section 8.5: Most Used Plan goes to census-side K & L (regular weight red), never X & Y
                mup_plan = _clean_plan_text(rr.plan) or census_plan
                c_plan = _write_cell_safe(ws, r, tc["plan"], mup_plan)
                if mup_plan:
                    c_plan.font = _regular_font(base_font, color=C.RED)
                mup_prem = rr.inv_premium if rr.inv_premium is not None else census_prem
                if mup_prem is not None:
                    c_prem = _write_cell_safe(ws, r, tc["premium"], mup_prem)
                    c_prem.number_format = "$#,##0.00"
                    c_prem.alignment = Alignment(vertical="center", horizontal="right")
                    c_prem.font = _regular_font(base_font, color=C.RED)
                else:
                    _write_cell_safe(ws, r, tc["premium"], None)
            else:
                _write_cell_safe(ws, r, tc["plan"], census_plan)
                if census_prem is not None:
                    c_prem = _write_cell_safe(ws, r, tc["premium"], census_prem)
                    c_prem.number_format = "$#,##0.00"
                    c_prem.alignment = Alignment(vertical="center", horizontal="right")
                else:
                    _write_cell_safe(ws, r, tc["premium"], None)

            if "email" in tc:
                emp_email = _person_extra_field(p, "email", "employee_email", "work_email")
                _write_cell_safe(ws, r, tc["email"], str(emp_email).strip() if emp_email else None)

        # ---- Comparison columns R..Z (resolved dynamically via comp_cols) ----
        rr = results.get(id(p)) if p.role == "EE" else None
        if p.role == "EE":
            notes = list(p.notes)
            if rr:
                notes = notes + list(rr.notes)
                used_mup = bool(rr.used_most_used_plan)
                has_actual_inv = (rr.inv is not None) and (not used_mup)

                if "inv_name" in comp_cols:
                    _write_cell_safe(ws, r, comp_cols["inv_name"], rr.inv_name or None)
                if "match_pct" in comp_cols:
                    m_val = _normalize_match_pct(rr.match_pct)
                    m_cell = _write_cell_safe(ws, r, comp_cols["match_pct"], m_val)
                    m_cell.number_format = "0%"
                    if m_val == 1.0:
                        m_cell.font = _regular_font(base_font, color=C.GREEN)
                    elif m_val is not None and m_val >= 0.8:
                        m_cell.font = _regular_font(base_font, color=C.ORANGE)
                    elif m_val is not None:
                        m_cell.font = _regular_font(base_font, color=C.RED)
                if "inv_tier" in comp_cols:
                    _write_cell_safe(ws, r, comp_cols["inv_tier"], _normalize_rapt_tier(rr.tier) if has_actual_inv else None)
                if "inv_status" in comp_cols:
                    _write_cell_safe(ws, r, comp_cols["inv_status"], (rr.status or None) if has_actual_inv else None)
                if "result" in comp_cols:
                    res_cell = _write_cell_safe(ws, r, comp_cols["result"], rr.result or None)
                    if rr.result == "Match":
                        res_cell.font = _regular_font(base_font, color=C.GREEN)
                    elif rr.result in ("Eligibility Conflict", "Missing From Census", "Invoice Employee Not Found In Census") or rr.result_red:
                        res_cell.font = _regular_font(base_font, color=C.RED)
                if "inv_plan" in comp_cols:
                    # Section 8.5 / 16.2A: Column X is invoice-side plan ONLY (never Most Used Plan)
                    inv_plan_val = (
                        (rr.inv.raw_plan or rr.inv.plan or rr.plan)
                        if (has_actual_inv and rr.inv is not None)
                        else (rr.plan if (not used_mup and rr.inv_name and rr.plan) else None)
                    )
                    _write_cell_safe(ws, r, comp_cols["inv_plan"], inv_plan_val or None)
                if "inv_premium" in comp_cols:
                    # Section 8.5 / 16.2A: Column Y is invoice-side premium ONLY (never Most Used Plan)
                    inv_prem_val = rr.inv_premium if (not used_mup and rr.inv_premium is not None) else None
                    if inv_prem_val is not None:
                        yp = _write_cell_safe(ws, r, comp_cols["inv_premium"], inv_prem_val)
                        yp.number_format = "$#,##0.00"
                        yp.alignment = Alignment(vertical="center", horizontal="right")
                if "renewal_premium" in comp_cols and rr.renewal_premium is not None:
                    zp = _write_cell_safe(ws, r, comp_cols["renewal_premium"], rr.renewal_premium)
                    zp.number_format = "$#,##0.00"
                    zp.alignment = Alignment(vertical="center", horizontal="right")
            if "notes" in comp_cols:
                _set_notes(ws.cell(r, comp_cols["notes"]), notes, base_font)
        else:
            for col_idx in comp_cols.values():
                _write_cell_safe(ws, r, col_idx, None)

        if tracer:
            tracer.record_workbook_output(
                p.record_id, p.display, r, p.row_no or 0, p.first, p.last, p.gender,
                str(p.dob) if p.dob else "", p.zip, p.role,
                p.employee.row_no if (p.role != "EE" and p.employee) else None,
                p.coverage if p.role == "EE" else None,
                p.cobra if p.role == "EE" else None,
                p.plan if p.role == "EE" else None,
                p.premium if p.role == "EE" else None,
                (rr.inv_name if rr else "") if p.role == "EE" else "",
                (rr.match_pct if rr else None) if p.role == "EE" else None,
                (rr.plan if rr else "") if p.role == "EE" else "",
                (rr.tier if rr else "") if p.role == "EE" else "",
                (rr.inv_premium if rr else None) if p.role == "EE" else None,
                (rr.renewal_premium if rr else None) if p.role == "EE" else None,
                (rr.result if rr else "") if p.role == "EE" else "",
            )

    # 6. Full thin borders over A20:Z(last_data_row), zero bold data cells, auto-fit, clear freeze panes
    if last_data_row >= first_data_row:
        _apply_range_borders(ws, hdr_row, last_data_row, 1, last_col, side=THIN)
        for rr_i in range(first_data_row, last_data_row + 1):
            for cc_i in range(1, last_col + 1):
                _clear_bold_on_cell(ws.cell(rr_i, cc_i))
        _autofit_table_columns(
            ws, 1, last_col, hdr_row, first_data_row, last_data_row,
            min_width=8.0, max_width=50.0, wrap_cols=wrap_cols, preserve_header_widths=True,
        )
    else:
        _apply_range_borders(ws, hdr_row, hdr_row, 1, last_col, side=THIN)

    ws.freeze_panes = None


# ============================================================ Summary Sheet ===
def _init_blank_summary_sheet(ws) -> None:
    """Initialize a brand-new Summary Sheet with exact Section 23 Rows 1-21 layout
    (used ONLY when a unit test supplies a synthetic blank openpyxl.Workbook without templates)."""
    base_cal = Font(name="Calibri", sz=11, bold=False, color="FF000000")
    bold_cal = Font(name="Calibri", sz=11, bold=True, color="FF000000")
    sec_font = Font(name="Calibri", sz=11, bold=True, color="FFFFFFFF")

    ws.merge_cells("A1:D1")
    ws["A1"] = "Census Comparison Summary"
    ws["A1"].font = Font(name="Calibri", sz=14, bold=True, color="FF000000")
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 24.0

    def _sec(r: int, title: str):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
        c = ws.cell(r, 1, title)
        c.font = sec_font
        c.fill = SEC_FILL
        c.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[r].height = 20.1
        _apply_merged_box_border(ws, r, r, 1, 4, side=THIN)

    def _kv(r: int, label: str, *, merge_bd: bool = False, fmt: str = "0", align_h: str = "center"):
        a = ws.cell(r, 1, label)
        a.font = bold_cal
        a.alignment = Alignment(horizontal="left", vertical="center")
        _ensure_thin_border(a, side=THIN)
        b = ws.cell(r, 2, None)
        b.font = base_cal
        b.number_format = fmt
        b.alignment = Alignment(horizontal=align_h, vertical="center")
        if merge_bd:
            ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
            _apply_merged_box_border(ws, r, r, 2, 4, side=THIN)
        else:
            _ensure_thin_border(b, side=THIN)

    _sec(3, "Prospect Overview")
    _kv(4, "Prospect Name:", merge_bd=True, fmt="General", align_h="left")
    _kv(5, "Address:", merge_bd=True, fmt="General", align_h="left")
    _kv(6, "Total Employees:", fmt="0", align_h="center")

    _sec(8, "Employee and Enrollment Summary")
    _kv(9, "Enrolled Employees:")
    _kv(10, "Other Employees Not Enrolled:")
    _kv(11, "Waiting Period (WP):")
    _kv(12, "Waived (WO):")
    _kv(13, "Not Eligible (NE):")
    _kv(14, "Refused Coverage (RC):")
    _kv(15, "Coverage Not Determined:")
    _kv(16, "WP Employees With Elected Plan:")
    _kv(17, "WP Employees Missing Plan Election:")
    _kv(18, "Enrollment Percentage:", fmt="0.0%", align_h="right")

    _sec(20, "Lives Covered")
    _kv(21, "Lives Covered:")

    _sec(23, "Current Plan Enrollment and Rate Tables")
    if ws.views.sheetView:
        ws.views.sheetView[0].showGridLines = False


def _clear_summary_below(ws, start_row: int) -> None:
    """Clear any leftover rows/merges from `start_row` downward before rebuilding Sections 4-6."""
    for rng in list(ws.merged_cells.ranges):
        if rng.min_row >= start_row:
            ws.unmerge_cells(str(rng))
    if ws.max_row >= start_row:
        for r in range(start_row, ws.max_row + 1):
            for c in range(1, max(ws.max_column, 6) + 1):
                cell = ws.cell(r, c)
                cell.value = None
                cell.fill = PatternFill(fill_type=None)
                cell.border = Border()
            ws.row_dimensions[r].height = None


def _build_discrepancy_rows(
    census: Census,
    results: dict[int, RowResult],
    F: Findings,
    prospect: Prospect,
    *,
    is_marsh: bool,
) -> list[tuple[int, str, str, str, str, bool]]:
    """Collect material discrepancies in the exact Section 23.6 15-type order.

    Returns tuples of `(order_idx, disc_type, who, plan_tier, detail, is_red)`.
    Numbers 1-15 control grouping order & critical red coloring and are NOT written in the cell.
    """
    rows: list[tuple[int, str, str, str, str, bool]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(order_idx: int, dtype: str, who: str, plan_tier: str, detail: str, is_red: bool) -> None:
        key = (dtype.lower(), who.strip().lower(), detail.strip().lower()[:80])
        if key in seen:
            return
        seen.add(key)
        rows.append((order_idx, dtype, who, plan_tier, detail, is_red))

    def _fmt_tier(t: str) -> str:
        t_u = (t or "").strip().upper()
        if is_marsh and t_u in ("FAM", "FAMILY"):
            return "EF"
        if not is_marsh and t_u in ("EF", "FAMILY"):
            return "FAM"
        return t_u

    def _pt_label(plan: str, tier: str) -> str:
        p_s = (plan or "").strip()
        t_s = _fmt_tier(tier)
        if p_s and t_s:
            return f"{p_s} / {t_s}"
        return p_s or t_s

    canonical_emps = [
        e for e in census.employees
        if not getattr(e, "invoice_only", False)
        and not getattr(e, "is_duplicate", False)
        and not str(getattr(e, "disposition", "") or "").startswith("EXCLUDE_")
    ]
    have_invoice = bool(F.selected_invoice or F.invoice_employee_count)

    # 1. Census Employee Not Found On Invoice (RED)
    if have_invoice:
        for e in canonical_emps:
            cov_u = (e.coverage or "").strip().upper()
            if cov_u not in C.ACTIVE_TIERS and cov_u != "EF":
                continue
            rr = results.get(id(e))
            if rr is None or rr.inv is None:
                plan_lbl = _clean_plan_text(e.plan) or (rr.plan if rr else "") or ""
                detail = "Enrolled census employee absent from selected invoice."
                if rr and rr.used_most_used_plan:
                    mup_p = rr.plan or plan_lbl
                    mup_amt = f" (${rr.inv_premium:,.2f}/mo)" if rr.inv_premium is not None else ""
                    detail = f"Enrolled census employee absent from selected invoice. Most Used Plan Assigned ({mup_p}{mup_amt})."
                _add(1, "Census Employee Not Found On Invoice", e.display, _pt_label(plan_lbl, cov_u), detail, True)

    # 2. Invoice Employee Not Found In Census (RED)
    for p in census.people:
        if not getattr(p, "invoice_only", False):
            continue
        rr = results.get(id(p))
        who = (rr.inv_name if rr and rr.inv_name else p.display)
        plan_s = (rr.plan if rr and rr.plan else p.plan) or "Medical"
        tier_s = _fmt_tier((rr.tier if rr and rr.tier else p.coverage) or "")
        prem_s = f", ${rr.inv_premium:,.2f}/mo" if (rr and rr.inv_premium is not None) else ""
        note_blob = " ".join(str(n[0]) for n in (rr.notes if rr else []))
        if "term" in note_blob.lower():
            suffix = "; submission notes report termination - confirm removal from billing"
        else:
            suffix = "; confirm employment/eligibility (not added to census)"
        _add(2, "Invoice Employee Not Found In Census", who, _pt_label(plan_s, tier_s), f"Billed on invoice ({plan_s}, {tier_s or 'EE'}{prem_s}){suffix}.", True)

    # Employee-level comparison findings (Types 3, 4, 5, 6, 7, 8, 13)
    for e in canonical_emps:
        rr = results.get(id(e))
        if not rr:
            continue
        res_txt = (rr.result or "").strip()
        res_low = res_txt.lower()
        plan_s = _clean_plan_text(e.plan) or (rr.plan or "")
        tier_s = _fmt_tier(e.coverage or "")
        pt_s = _pt_label(plan_s, tier_s)
        all_notes = [str(n[0]) for n in list(e.notes) + list(rr.notes)]

        # 3. Eligibility Conflict (RED)
        if "eligibility conflict" in res_low:
            _add(3, "Eligibility Conflict", e.display, pt_s, f"Census status {tier_s} conflicts with active medical coverage on invoice.", True)

        # 4. Tier Does Not Match Dependent Structure (RED)
        if any("dependent" in n.lower() and ("tier" in n.lower() or "structure" in n.lower() or "does not match" in n.lower()) for n in all_notes) or "dependent mismatch" in res_low:
            dep_note = next((n for n in all_notes if "dependent" in n.lower()), res_txt)
            _add(4, "Tier Does Not Match Dependent Structure", e.display, pt_s, dep_note, True)

        # 5. Coverage Tier Mismatch (RED)
        if ("tier" in res_low and "mismatch" in res_low) or any("tier mismatch" in n.lower() for n in all_notes):
            inv_t = _fmt_tier(rr.tier or "")
            _add(5, "Coverage Tier Mismatch", e.display, pt_s, f"Census tier {tier_s} vs. invoice tier {inv_t or 'unknown'}.", True)

        # 6. Plan Mismatch (BLACK)
        if ("plan" in res_low and "mismatch" in res_low) or any("plan mismatch" in n.lower() for n in all_notes):
            inv_p = (rr.inv.raw_plan or rr.inv.plan) if rr.inv else rr.plan
            _add(6, "Plan Mismatch", e.display, pt_s, f"Census plan '{plan_s}' vs. invoice plan '{inv_p}'.", False)

        # 7. Current Premium Mismatch (BLACK)
        if any("premium discrepancy" in n.lower() or "premium mismatch" in n.lower() for n in all_notes):
            p_note = next((n for n in all_notes if "premium" in n.lower()), "Census premium differs from invoice premium.")
            _add(7, "Current Premium Mismatch", e.display, pt_s, p_note, False)

        # 8. Renewal Premium Mismatch (BLACK)
        if any("renewal premium mismatch" in n.lower() for n in all_notes):
            r_note = next((n for n in all_notes if "renewal" in n.lower()), "Renewal premium discrepancy.")
            _add(8, "Renewal Premium Mismatch", e.display, pt_s, r_note, False)

        # 12. Demographic Mismatch on employee notes (e.g. invalid ZIP, DOB discrepancy)
        for n_txt in all_notes:
            nl = n_txt.lower()
            if "invalid zip" in nl or "dob discrepancy" in nl:
                _add(12, "Dependent Relationship or Demographic Mismatch", e.display, pt_s, n_txt, False)

        # 13. Unresolved Employee Match (BLACK) — Match % < 80% or flagged Name Mismatch for Review
        m_norm = _normalize_match_pct(rr.match_pct)
        if (
            (m_norm is not None and m_norm < 0.80 and rr.inv is not None)
            or "name mismatch" in res_low
            or any("name mismatch" in n.lower() for n in all_notes)
        ):
            nm_note = next((n for n in all_notes if "name mismatch" in n.lower()), f"Census '{e.display}' vs. invoice '{rr.inv_name}'.")
            _add(13, "Unresolved Employee Match", e.display, pt_s, nm_note, False)

    # 9. Renewal Plan Match Not Identified (RED)
    if F.renewal_required and F.renewal_unmapped_plans:
        for upl in sorted(F.renewal_unmapped_plans):
            _add(9, "Renewal Plan Match Not Identified", "All enrolled on plan", upl, f"Current plan '{upl}' could not be confidently matched to a renewal plan.", True)

    # 10. Duplicate Employee (RED)
    for p in census.people:
        if getattr(p, "is_duplicate", False) and p.role == "EE":
            _add(10, "Duplicate Employee", p.display, _pt_label(p.plan, p.coverage), "Duplicate employee record found in source census (deduplicated).", True)

    # 11. Unassigned Dependent / Unmatched Subscriber (RED)
    for d in getattr(census, "unassigned_dependents", []) or []:
        _add(11, "Unassigned Dependent / Unmatched Subscriber", d.display, d.role or "Dependent", "Dependent could not be matched to a subscriber in the census.", True)

    # 12. Dependent Relationship or Demographic Mismatch (RED if invalid family/dependent, else BLACK)
    for cat, who, detail in list(getattr(F, "exceptions", []) or []):
        cat_l = str(cat or "").lower()
        if "dob" in cat_l or "demographic" in cat_l or "zip" in cat_l:
            _add(12, "Dependent Relationship or Demographic Mismatch", str(who or ""), "", str(detail or ""), False)

    # 14. Missing or Unsupported Plan or Rate Information (BLACK)
    if have_invoice:
        missing_rate_emps = [
            e for e in canonical_emps
            if (e.coverage or "").strip().upper() in C.ACTIVE_TIERS
            and results.get(id(e)) and results[id(e)].inv is not None
            and results[id(e)].inv_premium is None
        ]
        if missing_rate_emps and len(missing_rate_emps) <= 5:
            for e in missing_rate_emps:
                _add(14, "Missing or Unsupported Plan or Rate Information", e.display, _pt_label(e.plan, e.coverage), "Matched on invoice/BER without a supported monthly medical premium.", False)
        elif missing_rate_emps:
            _add(14, "Missing or Unsupported Plan or Rate Information", f"{len(missing_rate_emps)} enrolled employees", "All plans", "Enrollment-only BER/invoice did not supply per-employee monthly medical premiums.", False)

    # 15. Document-Level Limitation (BLACK)
    for note in list(getattr(F, "notes", []) or []):
        nl = str(note or "").strip()
        low = nl.lower()
        if not nl:
            continue
        if not F.renewal_required and ("no renewal document was provided" in low or "renewal is not required" in low):
            continue
        if any(k in low for k in (
            "no invoice was provided",
            "invoice file(s) were provided but no employee rows",
            "renewal is required",
            "dependent file not provided",
            "some prospect information fields were not available",
            "no ghq or rfp was provided",
            "ghq",
            "password",
            "locked",
            "outdated",
            "coverage/tier column was found",
        )):
            _add(15, "Document-Level Limitation", "Submission Documents", "All plans", nl, False)

    rows.sort(key=lambda x: (x[0], x[2].lower()))
    return rows


def write_summary_sheet(
    wb,
    census: Census,
    prospect: Prospect,
    F: Findings,
    audit: dict,
    results: dict[int, RowResult] | None = None,
    template_label: str = "",
) -> None:
    """Populate the template's existing 'Summary Sheet' using the standardized Section 23 6-section model.

    Preserves Rows 1-21 labels/merges/borders/formats in-place and builds Sections 4, 5 (conditional),
    and 6 cleanly below Row 22. Never creates a legacy 'Summary' sheet or unauthorized extra sections.
    """
    is_marsh = (
        C.MARSH_CENSUS_SHEET in wb.sheetnames
        or "marsh" in (template_label or "").lower()
        or "cigna" in (template_label or "").lower()
    )
    sheet_name = C.MARSH_SUMMARY_SHEET if is_marsh else C.RAPT_SUMMARY_SHEET
    if sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
    else:
        ws = wb.create_sheet(sheet_name)
        _init_blank_summary_sheet(ws)

    res_map = results or {}
    cal_regular = Font(name="Calibri", sz=11, bold=False, color="FF000000")
    cal_bold = Font(name="Calibri", sz=11, bold=True, color="FF000000")
    sec_font = Font(name="Calibri", sz=11, bold=True, color="FFFFFFFF")

    # ---- Canonical counts (reconciled strictly to finalized census) ----
    census_emps = [
        p for p in census.employees
        if not getattr(p, "invoice_only", False)
        and not getattr(p, "is_duplicate", False)
        and not str(getattr(p, "disposition", "") or "").startswith("EXCLUDE_")
    ]
    med_deps = [
        d for d in census.dependents
        if not getattr(d, "is_duplicate", False)
        and not str(getattr(d, "disposition", "") or "").startswith("EXCLUDE_")
    ]

    active_codes = {"EE", "ES", "EC", "FAM", "EF"}
    enrolled_emps = [p for p in census_emps if (p.coverage or "").strip().upper() in active_codes]
    wp_emps = [p for p in census_emps if (p.coverage or "").strip().upper() == "WP"]
    wo_emps = [p for p in census_emps if (p.coverage or "").strip().upper() == "WO"]
    ne_emps = [p for p in census_emps if (p.coverage or "").strip().upper() == "NE"]
    rc_emps = [p for p in census_emps if (p.coverage or "").strip().upper() == "RC"]

    total_emps = len(census_emps)
    enrolled_cnt = len(enrolled_emps)
    wp_cnt = len(wp_emps)
    wo_cnt = len(wo_emps)
    ne_cnt = len(ne_emps)
    rc_cnt = len(rc_emps)
    undetermined_cnt = max(0, total_emps - enrolled_cnt - wp_cnt - wo_cnt - ne_cnt - rc_cnt)
    other_not_enrolled = wp_cnt + wo_cnt + ne_cnt + rc_cnt + undetermined_cnt

    wp_elected = sum(1 for e in wp_emps if _clean_plan_text(e.plan) is not None)
    wp_missing = wp_cnt - wp_elected
    enroll_pct = round(enrolled_cnt / total_emps, 4) if total_emps > 0 else None

    # Lives Covered (Section 23.3)
    enrolled_ids = {id(e) for e in enrolled_emps}
    linked_enrolled_deps = [d for d in med_deps if d.employee is not None and id(d.employee) in enrolled_ids]
    # Also count dependents if any dependent rows exist in census (even if all enrolled are EE)
    has_dep_info = len(med_deps) > 0
    lives_estimated = False
    if has_dep_info:
        lives_covered = enrolled_cnt + len(linked_enrolled_deps)
    else:
        tier_lives_map = {"EE": 1, "ES": 2, "EC": 2, "FAM": 3, "EF": 3}
        lives_covered = sum(tier_lives_map.get((e.coverage or "").strip().upper(), 1) for e in enrolled_emps)
        # Estimate note applies whenever enrolled employees include EC/FAM/EF or no dependent file was provided
        lives_estimated = any((e.coverage or "").strip().upper() in ("EC", "FAM", "EF", "ES") for e in enrolled_emps) or (
            enrolled_cnt > 0 and any("dependent file not provided" in str(n).lower() for n in (F.notes or []))
        )

    # ---- Populate pre-built Rows 1-21 dynamically by Column A label ----
    label_to_val: dict[str, tuple[Any, Optional[str], str]] = {
        "prospectname": (prospect.company or None, None, "left"),
        "address": (_format_summary_address(prospect) or None, None, "left"),
        "totalemployees": (total_emps, "0", "center"),
        "enrolledemployees": (enrolled_cnt, "0", "center"),
        "otheremployeesnotenrolled": (other_not_enrolled, "0", "center"),
        "waitingperiodwp": (wp_cnt, "0", "center"),
        "waivedwo": (wo_cnt, "0", "center"),
        "noteligiblene": (ne_cnt, "0", "center"),
        "refusedcoveragerc": (rc_cnt, "0", "center"),
        "coveragenotdetermined": (undetermined_cnt, "0", "center"),
        "wpemployeeswithelectedplan": (wp_elected, "0", "center"),
        "wpemployeesmissingplanelection": (wp_missing, "0", "center"),
        "enrollmentpercentage": (enroll_pct, "0.0%", "right"),
        "livescovered": (lives_covered, "0", "center"),
    }

    lives_row = 21
    for r in range(1, min(ws.max_row + 1, 25)):
        lbl_raw = ws.cell(r, 1).value
        if not lbl_raw:
            continue
        cell_b = ws.cell(r, 2)
        # Skip section-heading rows where A:D is merged (e.g., Row 20 'Lives Covered' heading vs Row 21 'Lives Covered:' value)
        if isinstance(cell_b, MergedCell):
            continue
        lk = norm_key(str(lbl_raw).rstrip(":"))
        if lk in label_to_val:
            val, num_fmt, align_h = label_to_val[lk]
            cell_b.value = val
            cell_b.font = copy(cal_regular)
            if num_fmt:
                cell_b.number_format = num_fmt
            cell_b.alignment = Alignment(horizontal=align_h, vertical="center")
            if lk == "livescovered":
                lives_row = r

    # Lives Covered estimate note in C21:D21 (Section 23.3)
    for rng in list(ws.merged_cells.ranges):
        if rng.min_row == lives_row and rng.min_col >= 3:
            ws.unmerge_cells(str(rng))
    if lives_estimated:
        fam_code = "EF" if is_marsh else "FAM"
        est_note = (
            f"Lives Covered is estimated from employee-level census coverage tiers. "
            f"One child has been counted for EC and {fam_code} coverage because "
            f"dependent-level census information was not provided."
        )
        ws.merge_cells(start_row=lives_row, start_column=3, end_row=lives_row, end_column=4)
        c_est = ws.cell(lives_row, 3, est_note)
        c_est.font = copy(cal_regular)
        c_est.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        _apply_merged_box_border(ws, lives_row, lives_row, 3, 4, side=THIN)
        ws.row_dimensions[lives_row].height = 42.0
    else:
        for col_clr in (3, 4):
            ws.cell(lives_row, col_clr).value = None
            ws.cell(lives_row, col_clr).border = Border()

    # Keep Row 22 blank, unbordered, unfilled
    for col_clr in range(1, 5):
        ws.cell(22, col_clr).value = None
        ws.cell(22, col_clr).fill = PatternFill(fill_type=None)
        ws.cell(22, col_clr).border = Border()

    # ---- Section 4: Current Plan Enrollment and Rate Tables (starts Row 23) ----
    has_prebuilt_sec4 = norm_key(str(ws.cell(23, 1).value or "")) == norm_key("Current Plan Enrollment and Rate Tables")
    _clear_summary_below(ws, 24 if has_prebuilt_sec4 else 23)

    if not has_prebuilt_sec4:
        ws.merge_cells("A23:D23")
        h23 = ws.cell(23, 1, "Current Plan Enrollment and Rate Tables")
        h23.font = sec_font
        h23.fill = SEC_FILL
        h23.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[23].height = 20.1
        _apply_merged_box_border(ws, 23, 23, 1, 4, side=THIN)

    tier_order = list(C.MARSH_ACTIVE_TIERS if is_marsh else C.ACTIVE_TIERS)

    def _std_summary_tier(raw_t: str) -> str:
        tu = (raw_t or "").strip().upper()
        if tu in ("FAM", "EF", "FAMILY"):
            return "EF" if is_marsh else "FAM"
        return tu

    def _lookup_rate(rate_dict: dict, plan_keys: list[str], tier_code: str) -> Optional[float]:
        tier_alts = [tier_code]
        if tier_code == "EF":
            tier_alts.append("FAM")
        elif tier_code == "FAM":
            tier_alts.append("EF")
        for pk in plan_keys:
            if not pk:
                continue
            for ta in tier_alts:
                if (pk, ta) in rate_dict and rate_dict[(pk, ta)] is not None:
                    return float(rate_dict[(pk, ta)])
        return None

    # Group enrolled employees by client census plan name (Section 23.4 exact rule)
    plan_groups: dict[str, dict[str, Any]] = {}
    for e in enrolled_emps:
        rr = res_map.get(id(e))
        t_code = _std_summary_tier(e.coverage)
        if t_code not in tier_order:
            continue
        census_p = _clean_plan_text(e.plan)
        inv_p = _clean_plan_text(rr.plan if rr else None)
        raw_inv_p = _clean_plan_text(rr.inv.raw_plan if (rr and rr.inv) else None)
        # Census plan name controls table title; fallback to invoice/MUP plan name if census plan blank
        disp_key = (
            census_p
            or (F.plan_display_names.get(inv_p) if inv_p else None)
            or inv_p
            or raw_inv_p
            or "Medical Plan (Unspecified)"
        )
        # Strip any "(Renewal: ...)" suffix if present so table title stays pure census plan name
        disp_key = re.sub(r"\s*\(Renewal:[^)]+\)\s*$", "", str(disp_key)).strip() or "Medical Plan (Unspecified)"
        grp = plan_groups.setdefault(disp_key, {
            "counts": defaultdict(int),
            "inv_prems": defaultdict(list),
            "ren_prems": defaultdict(list),
            "lookup_keys": set(),
        })
        grp["counts"][t_code] += 1
        grp["lookup_keys"].add(disp_key)
        if census_p:
            grp["lookup_keys"].add(census_p)
        if inv_p:
            grp["lookup_keys"].add(inv_p)
        if raw_inv_p:
            grp["lookup_keys"].add(raw_inv_p)
        if rr and rr.inv is not None and not rr.used_most_used_plan and rr.inv_premium is not None:
            inv_t_std = _std_summary_tier(rr.tier or e.coverage)
            if inv_t_std == t_code:
                grp["inv_prems"][t_code].append(float(rr.inv_premium))
        if rr and rr.renewal_premium is not None:
            inv_t_std = _std_summary_tier(rr.tier or e.coverage)
            if inv_t_std == t_code:
                grp["ren_prems"][t_code].append(float(rr.renewal_premium))

    cur_r = 24
    have_valid_renewal = bool(F.renewal_required and (F.renewal_effective is not None or bool(F.renewal_rates)))

    if not plan_groups:
        ws.merge_cells(start_row=cur_r, start_column=1, end_row=cur_r, end_column=4)
        c_np = ws.cell(cur_r, 1, "No current medical plan enrollment.")
        c_np.font = copy(cal_regular)
        c_np.alignment = Alignment(horizontal="left", vertical="center")
        _apply_merged_box_border(ws, cur_r, cur_r, 1, 4, side=THIN)
        cur_r += 1
    else:
        for p_idx, plan_title in enumerate(sorted(plan_groups.keys())):
            if p_idx > 0:
                cur_r += 1  # Exactly one blank unbordered row between consecutive plan tables
            grp = plan_groups[plan_title]
            keys_list = sorted(grp["lookup_keys"])

            # Determine per-tier rates and whether Renewal Premium column applies to this table
            tier_rows_data: list[tuple[str, int, Optional[float], Optional[float]]] = []
            any_ren_rate = False
            for t in tier_order:
                cnt_t = int(grp["counts"].get(t, 0))
                inv_r = _lookup_rate(F.plan_rates, keys_list, t)
                if inv_r is None and grp["inv_prems"].get(t):
                    inv_r = round(sum(grp["inv_prems"][t]) / len(grp["inv_prems"][t]), 2)
                ren_r = None
                if have_valid_renewal:
                    ren_r = _lookup_rate(F.renewal_rates, keys_list, t)
                    if ren_r is None and grp["ren_prems"].get(t):
                        ren_r = round(sum(grp["ren_prems"][t]) / len(grp["ren_prems"][t]), 2)
                if ren_r is not None:
                    any_ren_rate = True
                tier_rows_data.append((t, cnt_t, inv_r, ren_r))

            show_ren_col = have_valid_renewal and any_ren_rate
            ncols = 4 if show_ren_col else 3

            # Table title row (bold, #D9E1F2, height 20)
            ws.merge_cells(start_row=cur_r, start_column=1, end_row=cur_r, end_column=ncols)
            ct = ws.cell(cur_r, 1, plan_title)
            ct.font = copy(cal_bold)
            ct.fill = TBL_TITLE_FILL
            ct.alignment = Alignment(horizontal="left", vertical="center")
            ws.row_dimensions[cur_r].height = 20.1
            _apply_merged_box_border(ws, cur_r, cur_r, 1, ncols, side=THIN)
            cur_r += 1

            # Column header row (bold, #F2F2F2)
            col_hdrs = ["Tier Type", "Enrollment Count", "Current Invoice Premium"]
            if show_ren_col:
                col_hdrs.append("Renewal Premium")
            for ci, htxt in enumerate(col_hdrs, 1):
                ch = ws.cell(cur_r, ci, htxt)
                ch.font = copy(cal_bold)
                ch.fill = COL_HDR_FILL
                ch.alignment = Alignment(horizontal="center" if ci > 1 else "left", vertical="center")
                _ensure_thin_border(ch, side=THIN)
            cur_r += 1

            # Tier data rows (regular weight, no fill, all 4 tiers included)
            for t, cnt_t, inv_r, ren_r in tier_rows_data:
                c1 = ws.cell(cur_r, 1, t)
                c1.font = copy(cal_regular)
                c1.alignment = Alignment(horizontal="left", vertical="center")
                _ensure_thin_border(c1, side=THIN)

                c2 = ws.cell(cur_r, 2, cnt_t)
                c2.font = copy(cal_regular)
                c2.number_format = "0"
                c2.alignment = Alignment(horizontal="center", vertical="center")
                _ensure_thin_border(c2, side=THIN)

                c3 = ws.cell(cur_r, 3, inv_r)
                c3.font = copy(cal_regular)
                if inv_r is not None:
                    c3.number_format = "$#,##0.00"
                c3.alignment = Alignment(horizontal="right", vertical="center")
                _ensure_thin_border(c3, side=THIN)

                if show_ren_col:
                    c4 = ws.cell(cur_r, 4, ren_r)
                    c4.font = copy(cal_regular)
                    if ren_r is not None:
                        c4.number_format = "$#,##0.00"
                    c4.alignment = Alignment(horizontal="right", vertical="center")
                    _ensure_thin_border(c4, side=THIN)
                cur_r += 1

    # ---- Section 5: Renewal Plan Tables (Conditional ONLY when unmatched renewal plans exist) ----
    unmapped_ren_plans = sorted(p for p in (getattr(F, "renewal_unmapped_plans", None) or set()) if p)
    if have_valid_renewal and unmapped_ren_plans:
        cur_r += 1  # Blank unbordered row before Section 5
        ws.merge_cells(start_row=cur_r, start_column=1, end_row=cur_r, end_column=4)
        h5 = ws.cell(cur_r, 1, "Renewal Plan Tables")
        h5.font = sec_font
        h5.fill = SEC_FILL
        h5.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[cur_r].height = 20.1
        _apply_merged_box_border(ws, cur_r, cur_r, 1, 4, side=THIN)
        cur_r += 1

        for u_idx, upl in enumerate(unmapped_ren_plans):
            if u_idx > 0:
                cur_r += 1
            ws.merge_cells(start_row=cur_r, start_column=1, end_row=cur_r, end_column=3)
            ut = ws.cell(cur_r, 1, f"{upl} – Renewal Plan – Not Matched to Current Plan")
            ut.font = copy(cal_bold)
            ut.fill = TBL_TITLE_FILL
            ut.alignment = Alignment(horizontal="left", vertical="center")
            ws.row_dimensions[cur_r].height = 20.1
            _apply_merged_box_border(ws, cur_r, cur_r, 1, 3, side=THIN)
            cur_r += 1

            for ci, htxt in enumerate(["Tier Type", "Enrollment Count", "Renewal Rate"], 1):
                ch = ws.cell(cur_r, ci, htxt)
                ch.font = copy(cal_bold)
                ch.fill = COL_HDR_FILL
                ch.alignment = Alignment(horizontal="center" if ci > 1 else "left", vertical="center")
                _ensure_thin_border(ch, side=THIN)
            cur_r += 1

            for t in tier_order:
                ren_r = _lookup_rate(F.renewal_rates, [upl], t)
                c1 = ws.cell(cur_r, 1, t)
                c1.font = copy(cal_regular)
                c1.alignment = Alignment(horizontal="left", vertical="center")
                _ensure_thin_border(c1, side=THIN)

                c2 = ws.cell(cur_r, 2, None)  # Section 23.5: blank unless source-supported
                c2.font = copy(cal_regular)
                c2.alignment = Alignment(horizontal="center", vertical="center")
                _ensure_thin_border(c2, side=THIN)

                c3 = ws.cell(cur_r, 3, ren_r)
                c3.font = copy(cal_regular)
                if ren_r is not None:
                    c3.number_format = "$#,##0.00"
                c3.alignment = Alignment(horizontal="right", vertical="center")
                _ensure_thin_border(c3, side=THIN)
                cur_r += 1

    # ---- Section 6: Discrepancy Summary ----
    cur_r += 1  # Blank unbordered row before Section 6
    ws.merge_cells(start_row=cur_r, start_column=1, end_row=cur_r, end_column=4)
    h6 = ws.cell(cur_r, 1, "Discrepancy Summary")
    h6.font = sec_font
    h6.fill = SEC_FILL
    h6.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[cur_r].height = 20.1
    _apply_merged_box_border(ws, cur_r, cur_r, 1, 4, side=THIN)
    cur_r += 1

    for ci, htxt in enumerate(["Discrepancy Type", "Employee / Dependent", "Plan / Tier", "Detail"], 1):
        ch = ws.cell(cur_r, ci, htxt)
        ch.font = copy(cal_bold)
        ch.fill = COL_HDR_FILL
        ch.alignment = Alignment(horizontal="left", vertical="center")
        _ensure_thin_border(ch, side=THIN)
    cur_r += 1

    disc_rows = _build_discrepancy_rows(census, res_map, F, prospect, is_marsh=is_marsh)
    if not disc_rows:
        ws.merge_cells(start_row=cur_r, start_column=1, end_row=cur_r, end_column=4)
        c0 = ws.cell(cur_r, 1, "No material discrepancies identified.")
        c0.font = copy(cal_regular)
        c0.alignment = Alignment(horizontal="left", vertical="center")
        _apply_merged_box_border(ws, cur_r, cur_r, 1, 4, side=THIN)
        cur_r += 1
    else:
        for _, dtype, who, pt_s, detail, is_red in disc_rows:
            row_font = _regular_font(cal_regular, color=C.RED if is_red else "FF000000")
            vals = (dtype, who, pt_s, detail)
            for ci, v in enumerate(vals, 1):
                c = ws.cell(cur_r, ci, v)
                c.font = copy(row_font)
                c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=(ci == 4))
                _ensure_thin_border(c, side=THIN)
            # Fit row height for wrapped Detail column (max width 60)
            if detail:
                lines = sum(max(1, math.ceil(len(part) / 56.0)) for part in str(detail).splitlines())
                if lines > 1:
                    ws.row_dimensions[cur_r].height = min(150.0, lines * 15.0 + 4.0)
            cur_r += 1

    # ---- Summary Sheet layout controls (Section 23) ----
    # Auto-fit Columns A-D with approved template minimums and D max 60
    min_widths = (46.0, 30.0, 32.0, 22.0) if is_marsh else (36.0, 24.0, 22.0, 22.0)
    max_widths = (56.0, 42.0, 42.0, 60.0)
    for ci, col_l in enumerate(("A", "B", "C", "D")):
        best = min_widths[ci]
        for r_i in range(4, cur_r):
            # Ignore merged A:D headings/titles when measuring individual column widths
            in_wide_merge = any(
                rng.min_row <= r_i <= rng.max_row and rng.min_col <= (ci + 1) <= rng.max_col and (rng.max_col - rng.min_col) >= 2
                for rng in ws.merged_cells.ranges
            )
            if in_wide_merge:
                continue
            v = ws.cell(r_i, ci + 1).value
            if v is not None:
                best = max(best, float(_format_cell_display_len(v, str(ws.cell(r_i, ci + 1).number_format or "")) + 3))
        ws.column_dimensions[col_l].width = round(min(max_widths[ci], max(min_widths[ci], best)), 1)
    # Keep Column D at 60 when template pre-set 60 or wrapped text exists
    ws.column_dimensions["D"].width = max(float(ws.column_dimensions["D"].width or 22.0), 60.0 if disc_rows or lives_estimated else 22.0)
    ws.column_dimensions["D"].width = min(60.0, float(ws.column_dimensions["D"].width))

    if ws.views.sheetView:
        ws.views.sheetView[0].showGridLines = False
    ws.freeze_panes = None


# ============================================================ Marsh sheet ===
def _inspect_marsh_prospect_cells(ws, hdr_row: int) -> dict[str, str]:
    """Dynamically map Marsh Group Info labels (Rows 1..hdr_row-1) to their writable input cells."""
    cells = dict(C.MARSH_PROSPECT_CELLS)
    for r in range(1, min(hdr_row, 12)):
        for c in (1, 4, 7):
            val = ws.cell(r, c).value
            if not val or not isinstance(val, str):
                continue
            k = norm_key(val.rstrip(":"))
            coord = _next_writable_cell_right(ws, r, c)
            if "datesubmitted" in k:
                cells["date_submitted"] = coord
            elif "effectivedate" in k:
                cells["effective_date"] = coord
            elif "salesperson" in k:
                cells["sales_person"] = coord
            elif "groupname" in k or "companyname" in k:
                cells["company"] = coord
            elif "totalemployees" in k:
                cells["total_employees"] = coord
            elif "currentcarrier" in k:
                cells["current_carrier"] = coord
            elif "hqaddress" in k or k == "address":
                cells["address"] = coord
            elif "city" in k and "zip" in k:
                cells["city_state_zip"] = coord
            elif "currentpeo" in k:
                cells["peo_name"] = coord
            elif "sic" in k or "naics" in k:
                cells["sic"] = coord
            elif "salesforce" in k:
                cells["salesforce_id"] = coord
            elif "broker" in k or "refer" in k:
                cells["referral"] = coord
    return cells


def write_marsh_sheet(ws, census: Census, prospect: Prospect, results: dict[int, RowResult]) -> None:
    """Populate the approved Marsh 'Group Info + Census' worksheet dynamically (A:J census, K:U comparison)."""
    layout = C.resolve_template_layout(ws.parent, "MARSH") if getattr(ws, "parent", None) is not None else {
        "header_row": C.MARSH_HEADER_ROW,
        "hint_row": C.MARSH_HINT_ROW,
        "first_data_row": C.MARSH_FIRST_DATA_ROW,
        "census_cols": dict(C.MARSH_COLS),
        "comp_start_col": C.MARSH_COMPARISON_START_COL,
        "comp_cols": C.resolve_comparison_columns(ws, C.MARSH_HEADER_ROW, C.MARSH_COMPARISON_HEADERS, C.MARSH_COMPARISON_START_COL),
    }
    hdr_row = layout["header_row"]
    hint_row = layout.get("hint_row")
    first_data_row = layout["first_data_row"]
    mc = layout["census_cols"]
    comp_start = layout["comp_start_col"]
    comp_cols = layout["comp_cols"]
    last_col = max(max(mc.values()), max(comp_cols.values()) if comp_cols else comp_start)

    # Canonical included population (Section 16.5: no invoice-only rows in census table)
    included_people = _canonical_included_people(census)
    total_ft_emps = sum(1 for p in included_people if p.role == "EE")

    # 1. Group Info header block (resolved dynamically from labels in Rows 4-7)
    pcells = _inspect_marsh_prospect_cells(ws, hdr_row)
    c_sub = _write_ws_coord_safe(ws, pcells["date_submitted"], datetime.now().date())
    c_sub.number_format = "mm/dd/yyyy"
    if prospect.effective_date:
        c_eff = _write_ws_coord_safe(ws, pcells["effective_date"], prospect.effective_date)
        c_eff.number_format = "mm/dd/yyyy"
    if prospect.sales_person:
        _write_ws_coord_safe(ws, pcells["sales_person"], prospect.sales_person)
    if prospect.company:
        _write_ws_coord_safe(ws, pcells["company"], prospect.company)
    c_tot = _write_ws_coord_safe(ws, pcells["total_employees"], total_ft_emps)
    c_tot.number_format = "0"
    if prospect.current_carrier:
        _write_ws_coord_safe(ws, pcells["current_carrier"], prospect.current_carrier)
    if prospect.address:
        _write_ws_coord_safe(ws, pcells["address"], prospect.address)
    if prospect.city_state_zip:
        _write_ws_coord_safe(ws, pcells["city_state_zip"], re.sub(r"\b(\d{5})-\d{4}\b", r"\1", prospect.city_state_zip))
    if prospect.peo_name:
        _write_ws_coord_safe(ws, pcells["peo_name"], prospect.peo_name)
    if prospect.sic:
        _write_ws_coord_safe(ws, pcells["sic"], prospect.sic)
    if prospect.salesforce_id:
        _write_ws_coord_safe(ws, pcells["salesforce_id"], prospect.salesforce_id)
    if prospect.referral:
        _write_ws_coord_safe(ws, pcells["referral"], prospect.referral)

    # 2. Verify pre-built comparison headers K12:U12 and leave hint row K13:U13 blank
    _ensure_comparison_headers(ws, hdr_row, C.MARSH_COMPARISON_HEADERS, comp_cols, comp_start)
    if hint_row:
        for col_idx in comp_cols.values():
            ws.cell(hint_row, col_idx).value = None

    body_src = {col: ws.cell(first_data_row, col) for col in range(1, last_col + 1)}
    base_font = _regular_font(body_src[mc.get("first", 2)].font)

    # Determine whether a real comparison was performed (vs. Virgin / census-only build per Section 8.7)
    has_any_comparison = any(
        (rr is not None and (rr.inv is not None or bool(rr.inv_name) or bool(rr.result and rr.result != "Dependent")))
        for rr in (results or {}).values()
    )

    # 3. Populate member rows starting at Row 14
    row = first_data_row
    last_data_row = first_data_row - 1
    wrap_cols = {c_i for k, c_i in comp_cols.items() if k in ("notes", "inv_plan", "result")}
    if "plan" in mc:
        wrap_cols.add(mc["plan"])

    for p in included_people:
        r = row
        row += 1
        last_data_row = r

        for col in range(1, last_col + 1):
            cell = ws.cell(r, col)
            _copy_style(body_src[col], cell, force_regular=True)
            cell.font = _regular_font(base_font)
            cell.number_format = "General"
            is_left = col in (
                mc.get("first"), mc.get("last"), mc.get("plan"),
                comp_cols.get("inv_name"), comp_cols.get("result"),
                comp_cols.get("notes"), comp_cols.get("inv_plan"),
            )
            cell.alignment = Alignment(
                wrap_text=(col in wrap_cols),
                vertical="center",
                horizontal="left" if is_left else "center",
            )

        # ---- Census columns A..J ----
        c_rn = _write_cell_safe(ws, r, mc["row_no"], p.row_no)
        c_rn.number_format = "0"
        _write_cell_safe(ws, r, mc["first"], p.first if is_valid_person_name(p.first) else None)
        _write_cell_safe(ws, r, mc["last"], p.last if is_valid_person_name(p.last) else (p.last or None))
        _write_cell_safe(ws, r, mc["gender"], p.gender or None)
        if p.dob:
            c_dob = _write_cell_safe(ws, r, mc["dob"], p.dob)
            c_dob.number_format = "mm/dd/yyyy"
        if p.zip:
            z_val, z_ok = std_zip(p.zip)
            if z_ok and z_val:
                c_zip = _write_cell_safe(ws, r, mc["zip"], z_val[:5])
                c_zip.number_format = "@"

        m_type = "EE" if p.role == "EE" else ("SP" if p.role == "SP" else ("DP" if p.role == "DP" else "CH"))
        _write_cell_safe(ws, r, mc["relationship"], m_type)

        if p.role == "EE":
            cov = _normalize_marsh_coverage(p.coverage)
            _write_cell_safe(ws, r, mc["coverage"], cov or None)
            ee_cobra = (p.cobra or "N").strip().upper()
            _write_cell_safe(ws, r, mc["cobra"], "Y" if ee_cobra == "Y" else "N")

            rr = results.get(id(p))
            used_mup = bool(rr and rr.used_most_used_plan)
            _is_non_enr_or_blank = (not cov) or (cov in _NON_ENROLLED_CODES)
            _raw_p_plan = _clean_plan_text(p.plan)
            if _raw_p_plan and is_non_enrollment_plan_text(_raw_p_plan):
                _raw_p_plan = None
            plan = _raw_p_plan if not _is_non_enr_or_blank else (_raw_p_plan if cov == "WP" else None)
            if used_mup and not _is_non_enr_or_blank:
                mup_plan = _clean_plan_text(rr.plan) or plan
                c_pl = _write_cell_safe(ws, r, mc["plan"], mup_plan)
                c_pl.number_format = "General"
                if mup_plan:
                    c_pl.font = _regular_font(base_font, color=C.RED)
            else:
                c_pl = _write_cell_safe(ws, r, mc["plan"], plan)
                c_pl.number_format = "General"

            # ---- Comparison columns K..U (dynamically mapped by header name) ----
            notes = list(p.notes)
            if rr:
                notes = notes + list(rr.notes)
                has_actual_inv = (rr.inv is not None) and (not used_mup)
                if "inv_name" in comp_cols:
                    _write_cell_safe(ws, r, comp_cols["inv_name"], rr.inv_name or None)
                if "match_pct" in comp_cols:
                    m_val = _normalize_match_pct(rr.match_pct)
                    m_cell = _write_cell_safe(ws, r, comp_cols["match_pct"], m_val)
                    m_cell.number_format = "0%"
                    if m_val == 1.0:
                        m_cell.font = _regular_font(base_font, color=C.GREEN)
                    elif m_val is not None and m_val >= 0.8:
                        m_cell.font = _regular_font(base_font, color=C.ORANGE)
                    elif m_val is not None:
                        m_cell.font = _regular_font(base_font, color=C.RED)
                if "inv_tier" in comp_cols:
                    inv_t = _normalize_marsh_coverage(rr.tier or (rr.inv.tier if rr.inv else None)) if has_actual_inv else None
                    _write_cell_safe(ws, r, comp_cols["inv_tier"], inv_t or None)
                if "inv_status" in comp_cols:
                    _write_cell_safe(ws, r, comp_cols["inv_status"], (rr.status or None) if has_actual_inv else None)
                if "result" in comp_cols:
                    # Leave Marsh Col O clean/blank on routine unbilled WO/NE rows (while preserving
                    # rr.result='Expected - Not Enrolled' internally for Learning Engine & audit rules).
                    _disp_result = (
                        None
                        if (rr.result == "Expected - Not Enrolled" and rr.inv is None)
                        else (rr.result or None)
                    )
                    res_cell = _write_cell_safe(ws, r, comp_cols["result"], _disp_result)
                    if _disp_result == "Match":
                        res_cell.font = _regular_font(base_font, color=C.GREEN)
                    elif _disp_result in ("Eligibility Conflict", "Missing From Census", "Review - Name Mismatch", "Invoice Employee Not Found In Census") or rr.result_red:
                        res_cell.font = _regular_font(base_font, color=C.RED)
                if "inv_plan" in comp_cols:
                    # Section 8.6 / 16.2A: Column Q is invoice-side plan ONLY (never Most Used Plan)
                    inv_plan_val = (
                        (rr.inv.raw_plan or rr.inv.plan or rr.plan)
                        if (has_actual_inv and rr.inv is not None)
                        else (rr.plan if (not used_mup and rr.inv_name and rr.plan) else None)
                    )
                    _write_cell_safe(ws, r, comp_cols["inv_plan"], inv_plan_val or None)
                if "inv_premium" in comp_cols:
                    # Section 8.6 / 8.7: Column R is actual invoice premium ONLY
                    inv_prem_val = rr.inv_premium if (not used_mup and rr.inv_premium is not None) else None
                    if inv_prem_val is not None:
                        rp = _write_cell_safe(ws, r, comp_cols["inv_premium"], inv_prem_val)
                        rp.number_format = "$#,##0.00"
                        rp.alignment = Alignment(vertical="center", horizontal="right")
                if "renewal_premium" in comp_cols and rr.renewal_premium is not None:
                    sp = _write_cell_safe(ws, r, comp_cols["renewal_premium"], rr.renewal_premium)
                    sp.number_format = "$#,##0.00"
                    sp.alignment = Alignment(vertical="center", horizontal="right")
                if "census_premium" in comp_cols:
                    # Section 8.7 / 19: Column T = census monthly premium (from census, proposal current rates, or Most Used Plan)
                    if (has_any_comparison or p.premium is not None) and not _is_non_enr_or_blank:
                        c_prem_val = rr.inv_premium if (used_mup and rr.inv_premium is not None) else p.premium
                        if c_prem_val is not None and float(c_prem_val) > 0:
                            tp = _write_cell_safe(ws, r, comp_cols["census_premium"], c_prem_val)
                            tp.number_format = "$#,##0.00"
                            tp.alignment = Alignment(vertical="center", horizontal="right")
                            if used_mup:
                                tp.font = _regular_font(base_font, color=C.RED)
                if "sub_id" in comp_cols:
                    sub_id_val = str(rr.inv.sub_id).strip() if (has_actual_inv and rr.inv and rr.inv.sub_id) else None
                    if sub_id_val:
                        sc = _write_cell_safe(ws, r, comp_cols["sub_id"], sub_id_val)
                        sc.number_format = "@"
            if "notes" in comp_cols:
                _set_notes(ws.cell(r, comp_cols["notes"]), notes, base_font)
        else:
            # Dependent row: carry subscriber's validated Medical Coverage, COBRA, and Medical Plan Name in H-J
            sub_emp = getattr(p, "employee", None)
            dep_cov = _normalize_marsh_coverage(
                resolve_dependent_display_coverage(p.coverage, sub_emp.coverage if sub_emp else "")
            )
            dep_cobra = (p.cobra or (sub_emp.cobra if sub_emp else "") or "N").strip().upper()
            dep_plan = _clean_plan_text(p.plan or (sub_emp.plan if sub_emp else "")) if (dep_cov and dep_cov not in _NON_ENROLLED_CODES) else None
            _write_cell_safe(ws, r, mc["coverage"], dep_cov or None)
            _write_cell_safe(ws, r, mc["cobra"], "Y" if dep_cobra == "Y" else "N")
            c_dpl = _write_cell_safe(ws, r, mc["plan"], dep_plan)
            c_dpl.number_format = "General"
            for col_idx in comp_cols.values():
                _write_cell_safe(ws, r, col_idx, None)

    # Clear any pre-populated unused row numbers in Col A below populated rows
    for r in range(row, max(ws.max_row + 1, C.MARSH_LAST_TEMPLATE_ROW + 1)):
        if ws.cell(r, mc["row_no"]).value is not None:
            ws.cell(r, mc["row_no"]).value = None

    # Extend data validations if populated rows exceeded template's Row 491
    if last_data_row > C.MARSH_LAST_TEMPLATE_ROW and ws.data_validations:
        for dv in ws.data_validations.dataValidation:
            sq = str(dv.sqref)
            if "491" in sq:
                dv.sqref = sq.replace("491", str(last_data_row))

    # Full thin borders on A12:U(last_data_row) including Row 13 hint row, zero bold data cells, auto-fit
    border_end = max(last_data_row, hint_row or hdr_row)
    _apply_range_borders(ws, hdr_row, border_end, 1, last_col, side=THIN)
    if last_data_row >= first_data_row:
        for rr_i in range(first_data_row, last_data_row + 1):
            for cc_i in range(1, last_col + 1):
                _clear_bold_on_cell(ws.cell(rr_i, cc_i))
        _autofit_table_columns(
            ws, 1, last_col, hdr_row, first_data_row, last_data_row,
            min_width=8.0, max_width=50.0, wrap_cols=wrap_cols, preserve_header_widths=False,
        )

    if ws.views.sheetView:
        ws.views.sheetView[0].showGridLines = False
    ws.freeze_panes = None


# ============================================================ SBU sheets ====
def write_sbu_sheets(wb, census: Census, prospect: Prospect) -> None:
    """Populate approved SBU 'Census' and 'Company Info' sheets dynamically from finalized census.

    Follows Section 24.1 exactly:
    - Row 3 headers & Row 4 hint text preserved unchanged; freeze pane kept at A5.
    - Biological Sex (Col E): 'M' or 'F' (matching template dropdown).
    - Waived (Col G): 'Y' ONLY for WO / explicit waived medical on employee rows;
      'N' for active and non-waived statuses (WP, NE, RC); blank on dependent rows.
    - SSN (Col I): always blank.
    - Zero bold data cells; thin borders A3:M(last_data_row); no comparison or Summary sheet.
    """
    layout = C.resolve_template_layout(wb, "SBU")
    ws_census = wb[layout["census_sheet"]]
    hdr_row = layout["header_row"]
    hint_row = layout.get("hint_row")
    first_data_row = layout["first_data_row"]
    sc = layout["census_cols"]
    last_col = layout["last_col"]

    included_people = _canonical_included_people(census)
    total_ft_emps = sum(1 for p in included_people if p.role == "EE")

    body_src = {col: ws_census.cell(first_data_row, col) for col in range(1, last_col + 1)}
    base_font = _regular_font(body_src[sc.get("first", 1)].font)

    row = first_data_row
    last_data_row = first_data_row - 1

    for p in included_people:
        r = row
        row += 1
        last_data_row = r

        for col in range(1, last_col + 1):
            cell = ws_census.cell(r, col)
            _copy_style(body_src[col], cell, force_regular=True)
            cell.font = _regular_font(base_font)
            cell.number_format = "General"
            is_left = col in (sc.get("first"), sc.get("last"), sc.get("email"), sc.get("phone"))
            cell.alignment = Alignment(vertical="center", horizontal="left" if is_left else "center")

        _write_cell_safe(ws_census, r, sc["first"], p.first if is_valid_person_name(p.first) else None)
        _write_cell_safe(ws_census, r, sc["last"], p.last if is_valid_person_name(p.last) else (p.last or None))

        # Type: Employee, Spouse, Partner, Child
        if p.role == "EE":
            t_val = "Employee"
        elif p.role == "SP":
            t_val = "Spouse"
        elif p.role == "DP":
            t_val = "Partner"
        else:
            t_val = "Child"
        _write_cell_safe(ws_census, r, sc["type"], t_val)

        if p.dob:
            c_dob = _write_cell_safe(ws_census, r, sc["dob"], p.dob)
            c_dob.number_format = "mm/dd/yyyy"

        # Biological Sex: M or F (Section 24.1 & template dropdown "M, F")
        g_norm = (p.gender or "").strip().upper()
        sex_code = "M" if g_norm.startswith("M") else ("F" if g_norm.startswith("F") else None)
        _write_cell_safe(ws_census, r, sc["gender"], sex_code)

        # Home Zip Code (5-digit text preserving leading zeros)
        if p.zip:
            z_val, z_ok = std_zip(p.zip)
            if z_ok and z_val:
                c_zip = _write_cell_safe(ws_census, r, sc["zip"], z_val[:5])
                c_zip.number_format = "@"

        # SBU Waived Column Population Rule (Section 24.1 + Section 21):
        # Employee rows only: Y ONLY for confirmed WO / explicit waived-medical; N for active, WP, NE, RC, or blank; blank for dependents.
        if p.role == "EE":
            _write_cell_safe(ws_census, r, sc["waived"], "Y" if is_sbu_waived(p) else "N")
        else:
            _write_cell_safe(ws_census, r, sc["waived"], None)

        # Tobacco Use (employee row only when explicitly supported)
        if "tobacco" in sc:
            tob_raw = _person_extra_field(p, "tobacco", "smoker", "tobacco_use") if p.role == "EE" else None
            tob_val = None
            if tob_raw is not None:
                tl = str(tob_raw).strip().upper()
                if tl in ("Y", "YES", "TRUE", "1"):
                    tob_val = "Y"
                elif tl in ("N", "NO", "FALSE", "0"):
                    tob_val = "N"
            _write_cell_safe(ws_census, r, sc["tobacco"], tob_val)

        # SSN: ALWAYS blank (Section 24.1)
        if "ssn" in sc:
            _write_cell_safe(ws_census, r, sc["ssn"], None)

        # Email, Phone, Hire Date, Salary: employee rows only when supported
        if p.role == "EE":
            if "email" in sc:
                em = _person_extra_field(p, "email", "employee_email", "work_email")
                _write_cell_safe(ws_census, r, sc["email"], str(em).strip() if em else None)
            if "phone" in sc:
                ph = _person_extra_field(p, "phone", "phone_number", "mobile")
                _write_cell_safe(ws_census, r, sc["phone"], str(ph).strip() if ph else None)
            if "hire_date" in sc and p.hire_date:
                c_hd = _write_cell_safe(ws_census, r, sc["hire_date"], p.hire_date)
                c_hd.number_format = "mm/dd/yyyy"
            if "salary" in sc and getattr(p, "salary", ""):
                _write_cell_safe(ws_census, r, sc["salary"], p.salary)
        else:
            for opt_k in ("email", "phone", "hire_date", "salary"):
                if opt_k in sc:
                    _write_cell_safe(ws_census, r, sc[opt_k], None)

    # Borders across A3:M(last_data_row) including Row 4 hint row, zero bold data cells, auto-fit, preserve A5 freeze pane
    border_end = max(last_data_row, hint_row or hdr_row)
    _apply_range_borders(ws_census, hdr_row, border_end, 1, last_col, side=THIN)
    if last_data_row >= first_data_row:
        for rr_i in range(first_data_row, last_data_row + 1):
            for cc_i in range(1, last_col + 1):
                _clear_bold_on_cell(ws_census.cell(rr_i, cc_i))
        _autofit_table_columns(
            ws_census, 1, last_col, hdr_row, first_data_row, last_data_row,
            min_width=8.0, max_width=50.0, wrap_cols=set(), preserve_header_widths=False,
        )
    ws_census.freeze_panes = C.SBU_FREEZE_PANE

    # Company Info sheet - dynamically map labels in Col A to Col B values
    co_sheet_name = layout.get("company_sheet") or C.SBU_COMPANY_SHEET
    if co_sheet_name and co_sheet_name in wb.sheetnames:
        ws_co = wb[co_sheet_name]
        values = _company_info_values(prospect, total_ft_emps)
        _fill_labeled_fields(ws_co, values)


def _company_info_values(prospect: Prospect, total_ft_emps: int) -> dict[str, Any]:
    """Dynamic label -> value map for the SBU Company Info sheet (labels matched, not cell refs).

    Number of Full Time Employees always equals Marsh Summary Sheet Total Employees (Section 24.1).
    """
    csz = re.sub(r"\b(\d{5})-\d{4}\b", r"\1", (prospect.city_state_zip or "").strip())
    return {
        "legalcompanyname": prospect.company,
        "dbaifapplicable": prospect.dba,
        "dba": prospect.dba,
        "eintaxid": prospect.ein,
        "ein": prospect.ein,
        "siccode": prospect.sic,
        "maincompanyaddress": prospect.address,
        "citystatezip": csz,
        "address": prospect.address,
        "contactname": prospect.contact_name,
        "contactemail": prospect.contact_email,
        "contactphone": prospect.contact_phone,
        "desiredeffectivedate": prospect.effective_date if prospect.effective_date else "",
        "numberoffulltimeemployees": total_ft_emps if total_ft_emps > 0 else prospect.ft_employees,
    }


def _fill_labeled_fields(ws, values: dict) -> None:
    """Populate column B of a label sheet by matching the normalized label text in column A.
    Preserves template structure/formatting, clears bold on values, and leaves unsupported fields blank."""
    for row in range(1, ws.max_row + 1):
        label = ws.cell(row, 1).value
        if label is None:
            continue
        key = norm_key(str(label).rstrip(":"))
        if key in values and values[key] not in (None, ""):
            c = ws.cell(row, 2)
            c.value = values[key]
            _clear_bold_on_cell(c)
            if key == "desiredeffectivedate" and hasattr(values[key], "strftime"):
                c.number_format = "mm/dd/yyyy"
            elif key == "numberoffulltimeemployees" and isinstance(values[key], int):
                c.number_format = "0"


# ============================================================ Save helpers ===
def save_rapt_workbook(template: Path, out: Path, census, prospect, results, F, audit, tracer=None):
    wb = openpyxl.load_workbook(template)
    ws = wb[C.RAPT_CENSUS_SHEET] if C.RAPT_CENSUS_SHEET in wb.sheetnames else wb.active
    write_census_sheet(ws, census, prospect, results, tracer=tracer)
    write_summary_sheet(wb, census, prospect, F, audit, results=results, template_label="Florida Blue / RAPT")
    wb.save(out)
    wb.close()
    return out


def save_marsh_workbook(template: Path, out: Path, census, prospect, results, F, audit, tracer=None):
    wb = openpyxl.load_workbook(template)
    ws = wb[C.MARSH_CENSUS_SHEET] if C.MARSH_CENSUS_SHEET in wb.sheetnames else wb.active
    write_marsh_sheet(ws, census, prospect, results)
    write_summary_sheet(wb, census, prospect, F, audit, results=results, template_label="Cigna / Marsh")
    wb.save(out)
    wb.close()
    return out


def save_sbu_workbook(template: Path, out: Path, census, prospect):
    wb = openpyxl.load_workbook(template)
    write_sbu_sheets(wb, census, prospect)
    wb.save(out)
    wb.close()
    return out


def save_workbook(template: Path, out: Path, census, prospect, results, F, audit, carrier: str = "", tracer=None):
    t_name = str(template).lower()
    if carrier == C.CARRIER_CIGNA or "marsh" in t_name:
        return save_marsh_workbook(template, out, census, prospect, results, F, audit, tracer=tracer)
    return save_rapt_workbook(template, out, census, prospect, results, F, audit, tracer=tracer)
