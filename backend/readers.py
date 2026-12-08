"""Read every supported upload into a common RawDoc structure.

Supported: .xlsx .xlsm .xls .ods .csv .pdf (digital + scanned via OCR) .docx
"""
from __future__ import annotations

import importlib.util
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

log = logging.getLogger("census.readers")

SUPPORTED = {".xlsx", ".xlsm", ".xls", ".ods", ".csv", ".pdf", ".docx", ".txt", ".zip"}


@dataclass
class RawTable:
    name: str                     # sheet / table label
    df: pd.DataFrame              # header=None style grid (strings / objects)


@dataclass
class RawDoc:
    path: Path
    ext: str
    tables: list[RawTable] = field(default_factory=list)
    text: str = ""
    scanned: bool = False         # True when OCR was needed
    extraction_method: str = ""   # Engine or approach used
    extracted_text_path: Path | None = None
    form_fields: dict = field(default_factory=dict)   # Interactive PDF form fields (pypdf)
    conflicts: list[str] = field(default_factory=list) # Conflicts between text and form values
    access_status: str = "READABLE"
    decrypted: bool = False
    working_path: Path | None = None

    @property
    def name(self) -> str:
        return self.path.name


# ------------------------------------------------------------------ excel ----
def _patch_openpyxl_cellrange():
    """Ensure openpyxl can handle column-only (e.g. 'P:Q') or row-only ('1:10') ranges.

    Some spreadsheets (e.g. LibreOffice or third-party exports) write whole-column
    data validations or conditional formatting like sqref='P:Q N9:N615'.
    Standard openpyxl crashes on these with:
    TypeError: expected <class 'openpyxl.worksheet.cell_range.MultiCellRange'>.
    """
    try:
        import openpyxl.worksheet.cell_range as cr
        from openpyxl.utils.cell import range_to_tuple, range_boundaries

        if getattr(cr, "_census_patched", False):
            return

        def safe_cell_range_init(self, range_string=None, min_col=None, min_row=None,
                                 max_col=None, max_row=None, title=None):
            if range_string is not None:
                if "!" in range_string:
                    title, (min_col, min_row, max_col, max_row) = range_to_tuple(range_string)
                else:
                    min_col, min_row, max_col, max_row = range_boundaries(range_string)
            if min_col is None:
                min_col = 1
            if max_col is None:
                max_col = 16384
            if min_row is None:
                min_row = 1
            if max_row is None:
                max_row = 1048576
            self.min_col = min_col
            self.min_row = min_row
            self.max_col = max_col
            self.max_row = max_row
            self.title = title

        cr.CellRange.__init__ = safe_cell_range_init
        cr._census_patched = True
    except Exception:
        pass


_patch_openpyxl_cellrange()


def _sanitize_excel_xml(src_path: Path) -> Path | None:
    """Create a sanitized temporary copy of an .xlsx/.xlsm archive with malformed XML stripped."""
    import re
    import zipfile
    try:
        fd, tmp_name = tempfile.mkstemp(suffix=src_path.suffix.lower())
        os.close(fd)
        tmp_path = Path(tmp_name)
        with zipfile.ZipFile(src_path, "r") as zin, zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                content = zin.read(item.filename)
                if item.filename.startswith("xl/worksheets/sheet") and item.filename.endswith(".xml"):
                    text = content.decode("utf-8", errors="ignore")
                    text = re.sub(r"<dataValidations[^>]*>.*?</dataValidations>", "", text, flags=re.DOTALL)
                    text = re.sub(r"<dataValidation[^>]*>.*?</dataValidation>", "", text, flags=re.DOTALL)
                    text = re.sub(r"<conditionalFormatting[^>]*>.*?</conditionalFormatting>", "", text, flags=re.DOTALL)
                    content = text.encode("utf-8")
                zout.writestr(item, content)
        return tmp_path
    except Exception as exc:
        log.warning("XML sanitization failed for %s: %s", src_path.name, exc)
        return None


def _read_ods_xml(path: Path) -> dict[str, pd.DataFrame]:
    """Pure-Python fallback reader for OpenDocument Spreadsheet (.ods) files via content.xml."""
    import xml.etree.ElementTree as ET
    import zipfile

    ns_table = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    ns_office = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
    ns_text = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"

    with zipfile.ZipFile(path, "r") as zf:
        xml_bytes = zf.read("content.xml")
    root = ET.fromstring(xml_bytes)

    sheets: dict[str, pd.DataFrame] = {}
    for tbl in root.iter(f"{ns_table}table"):
        sheet_name = tbl.attrib.get(f"{ns_table}name") or f"Sheet{len(sheets) + 1}"
        rows_out: list[list[object]] = []
        for row_el in tbl.findall(f"{ns_table}table-row"):
            row_rep = int(row_el.attrib.get(f"{ns_table}number-rows-repeated", "1"))
            row_vals: list[object] = []
            for cell in row_el:
                if cell.tag not in (f"{ns_table}table-cell", f"{ns_table}covered-table-cell"):
                    continue
                col_rep = int(cell.attrib.get(f"{ns_table}number-columns-repeated", "1"))
                # Cap trailing empty repeated columns (Calc exports up to 1024/16384 empty cols)
                vtype = cell.attrib.get(f"{ns_office}value-type", "")
                p_texts = ["".join(p.itertext()) for p in cell.findall(f"{ns_text}p")]
                text_val = "\n".join(p_texts).strip()
                val: object = None
                if text_val:
                    val = text_val
                elif vtype == "date":
                    val = cell.attrib.get(f"{ns_office}date-value")
                elif vtype in ("float", "currency", "percentage"):
                    val = cell.attrib.get(f"{ns_office}value")
                elif vtype == "boolean":
                    val = cell.attrib.get(f"{ns_office}boolean-value")
                if val is None and col_rep > 50:
                    continue
                row_vals.extend([val] * min(col_rep, 256))
            # Trim trailing Nones
            while row_vals and row_vals[-1] is None:
                row_vals.pop()
            if not row_vals:
                if row_rep > 20:
                    continue
                continue
            for _ in range(min(row_rep, 500)):
                rows_out.append(list(row_vals))
        if rows_out:
            max_cols = max(len(r) for r in rows_out)
            padded = [r + [None] * (max_cols - len(r)) for r in rows_out]
            sheets[sheet_name] = pd.DataFrame(padded, dtype=object)
    return sheets


def _xls_to_xlsx(path: Path) -> Path:
    """Convert legacy .xls with LibreOffice when xlrd is not installed."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise RuntimeError(f"Cannot read {path.name}: install xlrd or LibreOffice")
    out = Path(tempfile.mkdtemp())
    subprocess.run([soffice, "--headless", "--convert-to", "xlsx", "--outdir", str(out), str(path)],
                   check=True, capture_output=True, timeout=180)
    return out / (path.stem + ".xlsx")


def _trim_worksheet_boundary(df: pd.DataFrame) -> pd.DataFrame:
    """Enforce Section 8.1B Worksheet-Boundary Rule:
    Never interpret Excel UsedRange, far-right populated cells, or formatting extent
    separated by wide empty column gaps as part of the structured source table.
    """
    if df.empty or df.shape[1] == 0:
        return df
    # Identify which columns have any non-blank value across rows
    non_empty_mask = df.notna() & (df.astype(str).apply(lambda s: s.str.strip() != ""))
    col_has_data = non_empty_mask.any(axis=0).tolist()
    if not any(col_has_data):
        return df.iloc[:, :0]

    # Find the contiguous or near-contiguous structured table boundary.
    # Walk columns left-to-right from the first populated column.
    first_col = next(i for i, v in enumerate(col_has_data) if v)
    empty_streak = 0
    last_valid_col = first_col
    for idx in range(first_col, len(col_has_data)):
        if col_has_data[idx]:
            if empty_streak >= 5:
                # Wide gap (5+ consecutive empty columns) encountered;
                # any column past this gap is outside the structured table boundary.
                break
            empty_streak = 0
            last_valid_col = idx
        else:
            empty_streak += 1

    return df.iloc[:, :last_valid_col + 1]


def _read_excel(path: Path) -> RawDoc:
    doc = RawDoc(path, path.suffix.lower())
    doc.extraction_method = "Excel Spreadsheet (Direct Table Parsing)"
    target = path
    if doc.ext == ".xls":
        try:
            import xlrd  # noqa: F401
        except ImportError:
            target = _xls_to_xlsx(path)

    # Check for password-to-open encryption
    try:
        from protected_files import detect_file_encryption, get_current_store, unlock_office_file
        is_enc, _ = detect_file_encryption(target)
        if is_enc:
            cands = get_current_store().get_candidates(path.name)
            unlocked = False
            for cand in cands:
                log.info("   [APPLYING PASSWORD] Testing password on '%s'...", path.name)
                ok, tmp_dec, _ = unlock_office_file(target, cand)
                if ok and tmp_dec:
                    target = tmp_dec
                    doc.decrypted = True
                    doc.access_status = "UNLOCKED_AND_READ"
                    doc.working_path = tmp_dec
                    doc.extraction_method += " (Decrypted successfully)"
                    unlocked = True
                    log.info("   [PASSWORD APPLIED] Successfully unlocked '%s'!", path.name)
                    break
            if not unlocked:
                raise PermissionError(f"File {path.name} is password-protected and could not be unlocked with available credentials.")
    except PermissionError:
        raise
    except Exception as exc:
        log.debug("Pre-read encryption check skipped for %s: %s", path.name, exc)

    sheets = None
    # 1. Try calamine engine first if available (faster, resilient to openpyxl XML edge-cases)
    try:
        sheets = pd.read_excel(target, sheet_name=None, header=None, dtype=object, engine="calamine", keep_default_na=False)
    except Exception:
        pass

    # 2. Fallback for OpenDocument Spreadsheet (.ods): pure-Python XML parser (zero extra deps),
    # then LibreOffice conversion if needed.
    if sheets is None and doc.ext == ".ods":
        try:
            sheets = _read_ods_xml(target)
        except Exception as xml_exc:
            log.debug("Direct ODS XML fallback failed for %s: %s", path.name, xml_exc)
        if not sheets:
            try:
                converted = _xls_to_xlsx(target)
                try:
                    sheets = pd.read_excel(converted, sheet_name=None, header=None, dtype=object, keep_default_na=False)
                finally:
                    converted.unlink(missing_ok=True)
            except Exception as exc:
                raise ValueError(f"Failed to read OpenDocument Spreadsheet (.ods) '{path.name}': {exc}") from exc

    if sheets is None:
        try:
            sheets = pd.read_excel(target, sheet_name=None, header=None, dtype=object, keep_default_na=False)
        except Exception as exc:
            # 3. Fallback: sanitize worksheet XML (strip malformed dataValidations / conditionalFormatting)
            sanitized = _sanitize_excel_xml(target)
            if sanitized:
                try:
                    sheets = pd.read_excel(sanitized, sheet_name=None, header=None, dtype=object, keep_default_na=False)
                except Exception:
                    pass
                finally:
                    sanitized.unlink(missing_ok=True)
            if sheets is None:
                raise exc

    for name, df in sheets.items():
        # Preserve spreadsheet column positions and blank cells within the structured table,
        # while enforcing the Section 8.1B Worksheet-Boundary Rule against far-right stray cells.
        df = df.dropna(how="all").reset_index(drop=True)
        df = _trim_worksheet_boundary(df)
        if not df.empty:
            doc.tables.append(RawTable(str(name), df))
            doc.text += f"=== Sheet: {name} ===\n" + "\n".join(" | ".join("" if pd.isna(c) else str(c) for c in row)
                                  for row in df.values.tolist()) + "\n"
    return doc


def _read_csv(path: Path) -> RawDoc:
    df = pd.read_csv(path, header=None, dtype=object, keep_default_na=False, encoding_errors="replace")
    df = df.replace("", pd.NA).dropna(how="all").dropna(axis=1, how="all").reset_index(drop=True)
    doc = RawDoc(path, ".csv", [RawTable(path.stem, df)],
                  "\n".join(" | ".join("" if pd.isna(c) else str(c) for c in r) for r in df.values.tolist()))
    doc.extraction_method = "CSV File (Structured Table Parsing)"
    return doc



# -------------------------------------------------------------------- pdf ----
_paddle_ocr_engine = None


def _paddle_available() -> bool:
    """True when this interpreter can run PaddleOCR in-process."""
    return (importlib.util.find_spec("paddle") is not None
            and importlib.util.find_spec("paddleocr") is not None)


def _ocr_pdf_external(path: Path) -> str:
    """Run PaddleOCR in a separate interpreter that has paddlepaddle installed.

    Keeps OCR working when the pipeline runs on a newer Python (e.g. 3.14) that paddlepaddle has no
    wheel for yet, while the project's `venv` (3.11) does. Override the interpreter with
    PADDLE_OCR_PYTHON. Returns "" when no capable interpreter is found.
    """
    if os.getenv("PADDLE_OCR_BRIDGE"):
        return ""
    from census_config import BASE_DIR

    override = os.getenv("PADDLE_OCR_PYTHON", "")
    if override and Path(override).exists():
        py = Path(override)
    else:
        cand = (BASE_DIR / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        if not cand.exists():
            return ""
        py = cand

    fd, out_name = tempfile.mkstemp(suffix=".txt")
    os.close(fd)
    out = Path(out_name)
    env = os.environ.copy()
    env["PADDLE_OCR_BRIDGE"] = "1"
    log.info("Delegating PaddleOCR for %s to %s", path.name, py)
    try:
        proc = subprocess.run(
            [str(py), str(Path(__file__).with_name("ocr_bridge.py")), str(path), str(out)],
            capture_output=True, text=True, timeout=1800, env=env)
        text = out.read_text(encoding="utf-8", errors="replace") if out.exists() else ""
        if text.strip():
            return text
        log.warning("External PaddleOCR produced no text for %s (rc=%s): %s",
                    path.name, proc.returncode, (proc.stderr or "")[-400:])
    except Exception as exc:  # pragma: no cover - environment dependent
        log.warning("External PaddleOCR failed on %s: %s", path.name, exc)
    finally:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
    return ""


def _run_ocr_smoke_test(engine) -> None:
    """Execute a 10x10 synthetic image through OCR to verify CUDA kernel execution."""
    import numpy as np
    dummy = np.zeros((10, 10, 3), dtype=np.uint8)
    engine.ocr(dummy, cls=False)


def _get_paddle_ocr():
    global _paddle_ocr_engine
    if _paddle_ocr_engine is not None:
        return _paddle_ocr_engine

    from device_manager import get_device_manager
    dm = get_device_manager()

    # Try centralized SafePaddleOCREngine (core_gpu) first.
    # It routes inference cleanly to the persistent GPU pool or isolated worker,
    # completely eliminating pybind11 'ProgramDescTracer is already registered!' collisions on Windows.
    try:
        import sys
        sales_root = str(Path(__file__).resolve().parents[1])
        if sales_root not in sys.path:
            sys.path.insert(0, sales_root)
        from core_gpu import get_gpu_engine
        engine = get_gpu_engine().get_paddle_ocr(lang="en", use_angle_cls=True)
        if engine is not None:
            _paddle_ocr_engine = engine
            mode = "GPU" if getattr(engine, "use_gpu", False) else "CPU"
            dm.record_active_mode(mode, f"PaddleOCR-{mode}-SafePool")
            log.info("✅ PaddleOCR initialized via SafePool on %s (%s)", mode, dm.gpu_name or "Active Device")
            return _paddle_ocr_engine
    except Exception as exc:
        log.warning("SafePaddleOCREngine acquisition deferred (%s), attempting direct fallback...", exc)

    if dm.should_use_gpu():
        try:
            log.info("⚡ Attempting GPU-accelerated PaddleOCR on %s...", dm.gpu_name or "CUDA device")
            os.environ["FLAGS_allocator_strategy"] = "auto_growth"
            os.environ["FLAGS_fraction_of_gpu_memory_to_use"] = "0.6"
            import paddle
            try:
                paddle.set_flags({
                    "FLAGS_allocator_strategy": "auto_growth",
                    "FLAGS_fraction_of_gpu_memory_to_use": 0.6,
                })
            except Exception:
                pass
            paddle.set_device(f"gpu:{dm.gpu_device_id}")
            from paddleocr import PaddleOCR
            gpu_mem = dm.gpu_mem_limit_mb if (dm.gpu_mem_limit_mb and dm.gpu_mem_limit_mb > 0) else 9000
            try:
                engine = PaddleOCR(use_angle_cls=True, lang="en", show_log=False, use_gpu=True, gpu_mem=gpu_mem)
            except TypeError:
                try:
                    engine = PaddleOCR(use_angle_cls=True, lang="en", use_gpu=True, gpu_mem=gpu_mem)
                except TypeError:
                    engine = PaddleOCR(use_angle_cls=True, lang="en", use_gpu=True)
            _run_ocr_smoke_test(engine)
            _paddle_ocr_engine = engine
            dm.record_active_mode("GPU", "PaddleOCR-CUDA")
            log.info("✅ PaddleOCR initialized successfully on GPU: %s", dm.gpu_name or "CUDA device")
            return _paddle_ocr_engine
        except Exception as exc:
            log.warning("⚠️ GPU PaddleOCR initialization/smoke test failed (%s). Falling back gracefully to CPU...", exc)
            dm.record_fallback(f"GPU initialization failed: {exc}")
            try:
                import paddle
                paddle.set_device("cpu")
            except Exception:
                pass

    log.info("💻 Initializing PaddleOCR on CPU (Multi-threaded execution)...")
    from paddleocr import PaddleOCR
    try:
        try:
            _paddle_ocr_engine = PaddleOCR(use_angle_cls=True, lang="en", show_log=False, use_gpu=False)
        except TypeError:
            _paddle_ocr_engine = PaddleOCR(use_angle_cls=True, lang="en", use_gpu=False)
    except Exception:
        _paddle_ocr_engine = PaddleOCR(use_angle_cls=True, lang="en")
    dm.record_active_mode("CPU", "PaddleOCR-CPU")
    return _paddle_ocr_engine


def _reconstruct_ocr_layout(boxes_and_texts: list) -> str:
    """Group detected OCR polygon boxes into spatial lines and columns to preserve original document layout."""
    if not boxes_and_texts:
        return ""

    import numpy as np

    items = []
    for it in boxes_and_texts:
        if not it or len(it) < 2 or not isinstance(it[1], (tuple, list)):
            continue
        box = it[0]
        txt = str(it[1][0]).strip()
        if not txt:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        x_min, x_max = min(xs), max(xs)
        y_min, y_max = min(ys), max(ys)
        items.append({
            "text": txt,
            "x_min": x_min,
            "x_max": x_max,
            "y_min": y_min,
            "y_max": y_max,
            "y_center": (y_min + y_max) / 2.0,
            "height": max(1.0, y_max - y_min),
            "width": max(1.0, x_max - x_min),
        })

    if not items:
        return ""

    char_widths = [it["width"] / max(1, len(it["text"])) for it in items]
    avg_char_w = float(np.median(char_widths)) if char_widths else 10.0

    # Cluster boxes into lines based on vertical center overlap
    items.sort(key=lambda x: x["y_center"])
    lines = []
    for it in items:
        matched = False
        for line in lines:
            if abs(it["y_center"] - line["y_center"]) < max(it["height"], line["height"]) * 0.55:
                line["items"].append(it)
                line["y_center"] = sum(x["y_center"] for x in line["items"]) / len(line["items"])
                line["height"] = max(line["height"], it["height"])
                matched = True
                break
        if not matched:
            lines.append({"y_center": it["y_center"], "height": it["height"], "items": [it]})

    lines.sort(key=lambda l: l["y_center"])

    out_lines = []
    for l in lines:
        row = sorted(l["items"], key=lambda x: x["x_min"])
        row_str = ""
        last_x = 0
        for idx, it in enumerate(row):
            if idx == 0:
                indent = max(0, int(it["x_min"] / avg_char_w))
                row_str += " " * min(indent, 80) + it["text"]
            else:
                gap = it["x_min"] - last_x
                if gap > avg_char_w * 1.5:
                    spaces = max(2, int(gap / avg_char_w))
                    row_str += " " * min(spaces, 50) + it["text"]
                else:
                    row_str += " " + it["text"]
            last_x = it["x_max"]
        if row_str.strip():
            out_lines.append(row_str)

    return "\n".join(out_lines)


def _ocr_pdf(path: Path) -> str:
    # If paddlepaddle cannot run in this interpreter, delegate to the project's OCR interpreter.
    if not _paddle_available():
        text = _ocr_pdf_external(path)
        if text:
            return text
    try:
        from pdf2image import convert_from_path
        import numpy as np
        from census_config import POPPLER_PATH
    except ImportError as exc:
        log.warning("%s looks scanned but pdf2image/numpy are missing: %s", path.name, exc)
        return ""

    try:
        poppler = POPPLER_PATH if POPPLER_PATH and Path(POPPLER_PATH).exists() else None
    except (OSError, PermissionError):
        poppler = None
    try:
        pages = convert_from_path(str(path), dpi=200, poppler_path=poppler)
    except Exception as exc:
        log.warning("Could not convert %s to images for OCR: %s", path.name, exc)
        return ""

    log.info("Running PaddleOCR on %s (%d page(s))...", path.name, len(pages))
    # Primary OCR: PaddleOCR
    try:
        ocr = _get_paddle_ocr()
        page_texts = []
        for pno, p in enumerate(pages, 1):
            img_arr = np.array(p)
            try:
                res = ocr.ocr(img_arr, cls=True)
            except Exception as page_exc:
                err_lower = str(page_exc).lower()
                if "out of memory" in err_lower or "cuda" in err_lower:
                    log.warning("⚠️ CUDA error on page %d of %s (%s). Falling back to CPU for remaining pages...",
                                pno, path.name, page_exc)
                    from device_manager import get_device_manager
                    get_device_manager().record_fallback(f"CUDA runtime error: {page_exc}")
                    try:
                        import paddle
                        if hasattr(paddle.device, "cuda"):
                            paddle.device.cuda.empty_cache()
                        paddle.set_device("cpu")
                    except Exception:
                        pass
                    _paddle_ocr_engine = None
                    ocr = _get_paddle_ocr()
                    res = ocr.ocr(img_arr, cls=True)
                else:
                    raise page_exc
            boxes = res[0] if res else []

            # Auto-detect orientation: if vertical tall boxes outnumber horizontal wide boxes
            tall_count = sum(
                1 for it in boxes
                if (max(pt[1] for pt in it[0]) - min(pt[1] for pt in it[0])) > (max(pt[0] for pt in it[0]) - min(pt[0] for pt in it[0])) * 1.2
            )
            wide_count = sum(
                1 for it in boxes
                if (max(pt[0] for pt in it[0]) - min(pt[0] for pt in it[0])) > (max(pt[1] for pt in it[0]) - min(pt[1] for pt in it[0])) * 1.2
            )

            if tall_count > wide_count and tall_count >= 5:
                # Document page is rotated sideways (landscape in portrait container)
                rot270 = p.rotate(270, expand=True)
                rot_np = np.array(rot270)
                is_upside_down = False
                try:
                    dt_boxes = ocr.text_detector(rot_np)
                    test_boxes = dt_boxes[0][:8] if dt_boxes and len(dt_boxes[0]) > 0 else []
                    crops = []
                    for b in test_boxes:
                        xs = [int(pt[0]) for pt in b]
                        ys = [int(pt[1]) for pt in b]
                        x1, x2 = max(0, min(xs)), min(rot_np.shape[1], max(xs))
                        y1, y2 = max(0, min(ys)), min(rot_np.shape[0], max(ys))
                        if x2 > x1 and y2 > y1:
                            crops.append(rot_np[y1:y2, x1:x2])
                    if crops:
                        cls_res = ocr.text_classifier(crops)[1]
                        count_180 = sum(1 for label, score in cls_res if label == "180")
                        if count_180 > len(crops) / 2:
                            is_upside_down = True
                except Exception:
                    pass

                final_img = p.rotate(90, expand=True) if is_upside_down else rot270
                res = ocr.ocr(np.array(final_img), cls=True)
                boxes = res[0] if res else []

            # Reconstruct 2D spatial layout mirroring original PDF visual structure
            page_text = _reconstruct_ocr_layout(boxes)
            header_str = f"--- [Page {pno} of {len(pages)}] ---"
            page_texts.append(f"{header_str}\n{page_text}" if page_text else header_str)
            line_count = len(page_text.splitlines()) if page_text else 0
            log.info("PaddleOCR page %d/%d for %s: preserved %d layout lines", pno, len(pages), path.name, line_count)

        extracted = "\n\n".join(page_texts)
        log.info("PaddleOCR completed successfully for %s: %d total characters extracted with layout", path.name, len(extracted))
        return extracted
    except Exception as exc:
        log.warning("PaddleOCR failed on %s: %s", path.name, exc)
        text = _ocr_pdf_external(path)
        if text:
            return text

    # Fallback to pytesseract if available
    try:
        import pytesseract
        from census_config import TESSERACT_PATH
        if TESSERACT_PATH:
            tess_p = Path(TESSERACT_PATH)
            if tess_p.is_dir():
                tess_exe = tess_p / "tesseract.exe"
                if tess_exe.exists():
                    pytesseract.pytesseract.tesseract_cmd = str(tess_exe)
                else:
                    pytesseract.pytesseract.tesseract_cmd = str(tess_p / "tesseract")
            elif tess_p.exists():
                pytesseract.pytesseract.tesseract_cmd = str(tess_p)
        return "\n".join(pytesseract.image_to_string(p, config="--psm 6") for p in pages)
    except Exception as exc:
        log.warning("OCR fallback failed on %s: %s", path.name, exc)
        return ""


def _read_pdf(path: Path) -> RawDoc:
    import pdfplumber

    doc = RawDoc(path, ".pdf")
    texts: list[str] = []
    with pdfplumber.open(str(path)) as pdf:
        for pno, page in enumerate(pdf.pages, 1):
            t = page.extract_text(layout=True)
            if not t or not t.strip():
                t = page.extract_text() or ""
            from utils import normalize_reversed_text
            t = normalize_reversed_text(t)
            texts.append(t)
            found = 0
            for ti, tbl in enumerate(page.extract_tables() or [], 1):          # ruled tables
                df = pd.DataFrame(tbl).replace("", pd.NA).dropna(how="all").dropna(axis=1, how="all")
                if len(df) >= 2:
                    doc.tables.append(RawTable(f"p{pno}_t{ti}", df.reset_index(drop=True)))
                    found += 1
            if not found:                                                       # borderless tables
                try:
                    ts = {"vertical_strategy": "text", "horizontal_strategy": "text", "snap_tolerance": 4}
                    for ti, tbl in enumerate(page.extract_tables(ts) or [], 1):
                        df = pd.DataFrame(tbl).replace("", pd.NA).dropna(how="all").dropna(axis=1, how="all")
                        if len(df) >= 3 and df.shape[1] >= 3:
                            doc.tables.append(RawTable(f"p{pno}_x{ti}", df.reset_index(drop=True)))
                except Exception as exc:  # pragma: no cover
                    log.debug("text-strategy table extraction failed on %s p%s: %s", path.name, pno, exc)

    # Interactive form field extraction via pypdf (AcroForm fields: text, checkboxes, radio buttons)
    form_lines: list[str] = []
    try:
        from pypdf import PdfReader
        pypdf_reader = PdfReader(str(path))
        fields = pypdf_reader.get_fields() or {}
        for f_name, f_obj in fields.items():
            if not f_obj:
                continue
            f_val = getattr(f_obj, "value", None)
            f_type = str(getattr(f_obj, "field_type", ""))
            
            # Button/Checkbox/Radio (/Btn)
            if f_type == "/Btn":
                if f_val in (None, "/Off", "Off", False, ""):
                    status = "unchecked"
                    disp_val = "Off / Unchecked"
                else:
                    status = "checked"
                    disp_val = f"Checked ({f_val})"
                doc.form_fields[f_name] = {
                    "type": "button",
                    "status": status,
                    "raw_value": f_val,
                    "value": disp_val,
                    "is_checked": (status == "checked")
                }
                form_lines.append(f"{f_name}: {disp_val}")
            else:
                s_val = str(f_val).strip() if f_val is not None else ""
                status = "populated" if (s_val and s_val.lower() != "none") else "blank"
                doc.form_fields[f_name] = {
                    "type": f_type,
                    "status": status,
                    "raw_value": f_val,
                    "value": s_val if status == "populated" else ""
                }
                if status == "populated":
                    form_lines.append(f"{f_name}: {s_val}")
    except Exception as exc:
        log.debug("pypdf interactive form extraction failed or not applicable on %s: %s", path.name, exc)

    page_text = "\n".join(texts)
    if form_lines:
        form_block = "\n\n--- [INTERACTIVE FORM FIELDS] ---\n" + "\n".join(form_lines)
        doc.text = (page_text + form_block).strip()
    else:
        doc.text = page_text

    # "File identifier": digital vs scanned
    # Check whether the combined text has sufficient character density
    total_len = len(doc.text.strip())
    if total_len < 40 * max(1, len(texts)) * 0.25 and not form_lines:
        doc.scanned = True
        _skip_ocr_non_med = re.search(
            r"(?:wc[\s_\-]*policy|workers[\s'’_\-]*comp(?:ensation)?|loss[\s_\-]*run|"
            r"carve[\s_\-]*out|certificate[\s_\-]*of[\s_\-]*insurance|"
            r"general[\s_\-]*liability|auto[\s_\-]*policy|umbrella[\s_\-]*policy|"
            r"endorsement[\s_\-]*adding)",
            path.name,
            re.I,
        ) and not re.search(
            r"(?:census|ghq|rfp|invoice|bill|sbc|renewal|benefit|medical|health|enroll)",
            path.name,
            re.I,
        )
        if _skip_ocr_non_med:
            log.info("%s identified as SCANNED non-medical WC/casualty PDF -> skipping slow OCR", path.name)
            doc.extraction_method = "Skipped OCR (Non-Medical WC/Casualty Scanned PDF)"
        else:
            log.info("%s identified as SCANNED -> using PaddleOCR", path.name)
            ocr_text = _ocr_pdf(path)
            doc.text = (ocr_text + ("\n\n" + "\n".join(form_lines) if form_lines else "")).strip()
            doc.extraction_method = ("PaddleOCR (Scanned PDF OCR)" if ocr_text.strip()
                                     else "OCR unavailable (no text extracted)")
    else:
        doc.scanned = False
        method_parts = ["Digital PDF (pdfplumber Direct Extraction)"]
        if form_lines:
            method_parts.append(f"AcroForm Fields (pypdf: {len(form_lines)} fields)")
        doc.extraction_method = " + ".join(method_parts)
    return doc


# ------------------------------------------------------------------- docx ----
def _read_docx(path: Path) -> RawDoc:
    import docx

    d = docx.Document(str(path))
    doc = RawDoc(path, ".docx")
    doc.extraction_method = "Word Document (.docx Text & Tables)"
    doc.text = "\n".join(p.text for p in d.paragraphs if p.text.strip())
    for i, t in enumerate(d.tables, 1):
        rows = [[c.text.strip() for c in r.cells] for r in t.rows]
        df = pd.DataFrame(rows).replace("", pd.NA).dropna(how="all").dropna(axis=1, how="all")
        if not df.empty:
            doc.tables.append(RawTable(f"table{i}", df.reset_index(drop=True)))
            doc.text += "\n" + "\n".join(" | ".join(map(str, r)) for r in rows)
    return doc


def read_file(path: Path) -> RawDoc:
    ext = path.suffix.lower()
    if ext in {".xlsx", ".xlsm", ".xls", ".ods"}:
        return _read_excel(path)
    if ext == ".csv":
        return _read_csv(path)
    if ext == ".pdf":
        return _read_pdf(path)
    if ext == ".docx":
        return _read_docx(path)
    if ext == ".txt":
        doc = RawDoc(path, ext, [], path.read_text(errors="replace"))
        doc.extraction_method = "Plain Text (.txt Direct Read)"
        return doc
    raise ValueError(f"Unsupported file type: {path.name}")


def save_extracted_text(doc: RawDoc, dest_dir: Path | None = None) -> Path:
    """Save extracted text and table summaries for a document to a clean text file."""
    import census_config as C
    dirs_to_save = [C.EXTRACTED_TEXT_DIR]
    if dest_dir:
        dirs_to_save.append(Path(dest_dir))

    txt_filename = f"{doc.path.stem}_extracted.txt".replace(" ", "_")
    last_saved: Path | None = None

    lines = [
        "=" * 80,
        f"DOCUMENT: {doc.name}",
        f"SOURCE PATH: {doc.path}",
        f"FILE EXTENSION: {doc.ext}",
        f"IS SCANNED (OCR USED): {doc.scanned}",
        f"EXTRACTION METHOD: {doc.extraction_method}",
        f"TOTAL CHARACTERS: {len(doc.text):,} chars",
        f"TOTAL TABLES DETECTED: {len(doc.tables)} table(s)",
        "=" * 80,
        "",
        "--- [EXTRACTED TEXT CONTENT] ---",
        doc.text.strip() if doc.text.strip() else "[No plain text content extracted]",
        "",
    ]

    if doc.tables:
        lines.append("--- [EXTRACTED TABLES SUMMARY] ---")
        for idx, t in enumerate(doc.tables, 1):
            lines.append(f"\n[Table {idx}: {t.name} (Rows: {len(t.df)}, Columns: {t.df.shape[1]})]")
            try:
                if len(t.df) <= 500:
                    tbl_sample = t.df.to_string(index=False, header=False)
                else:
                    tbl_sample = f"[Full Table: {len(t.df)} rows across {t.df.shape[1]} columns]\n" + t.df.head(100).to_string(index=False, header=False) + f"\n... [{len(t.df) - 150} rows omitted from summary; full table retained in memory] ...\n" + t.df.tail(50).to_string(index=False, header=False)
                lines.append(tbl_sample)
            except Exception:
                lines.append("[Table string conversion omitted]")
            lines.append("-" * 60)

    content = "\n".join(lines)

    for d in dirs_to_save:
        d.mkdir(parents=True, exist_ok=True)
        target = d / txt_filename
        target.write_text(content, encoding="utf-8")
        last_saved = target

    doc.extracted_text_path = last_saved
    if last_saved:
        log.info("      [EXTRACT] Saved structured text -> %s (%d chars)", last_saved.name, len(doc.text))
    return last_saved or (C.EXTRACTED_TEXT_DIR / txt_filename)


def read_all(source: Path | list[Path | str], dest_dir: Path | None = None) -> list[RawDoc]:
    from protected_files import execute_access_preflight
    docs, _ = execute_access_preflight(
        source,
        dest_dir=dest_dir,
        read_file_func=read_file,
        save_text_func=save_extracted_text,
    )
    return docs

