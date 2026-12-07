"""Golden-set scorer: compare our pipeline output with Copilot's reference output.

Usage (from census_project_claude2/):
    venv\\Scripts\\python.exe backend\\golden_set\\score.py                # score all cases (existing runs)
    venv\\Scripts\\python.exe backend\\golden_set\\score.py --run          # run pipeline first, then score
    venv\\Scripts\\python.exe backend\\golden_set\\score.py --run --case Vaneesa

Each case folder (see cases.json) has Input/ (raw submission) and Output/ (Copilot reference).
Our outputs go to backend/golden_set/runs/<case_id>/.
Every compared field is tagged with the instruction SECTION that owns it, so the report
shows which sections lose the most accuracy -> those are converted to code first.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import traceback
from collections import defaultdict
from pathlib import Path

import openpyxl

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
RUNS = HERE / "runs"
REPORTS = HERE / "reports"


def lp(p: Path | str) -> str:
    """Windows long-path safe string."""
    s = str(Path(p).resolve())
    if os.name == "nt" and not s.startswith("\\\\?\\"):
        s = "\\\\?\\" + s
    return s


# --------------------------------------------------------------------------- column -> canonical
# canonical field -> (owning section, header aliases (lower, first line of header cell))
FIELDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "gender":        ("S10 Standardization", ("gender", "biological sex")),
    "dob":           ("S10 Standardization", ("date of birth",)),
    "zip":           ("S10 Standardization", ("zip code", "home zip code")),
    "member_type":   ("S17 Tier/Dependent", ("member type", "relationship to employee", "type")),
    "dep_row":       ("S17 Tier/Dependent", ("dependent of employee row",)),
    "coverage":      ("S9/S21 Status+Coverage", ("medical coverage", "coverage", "waived")),
    "cobra":         ("S9/S21 Status+Coverage", ("cobra", "cobra participant")),
    "plan":          ("S20 Plan Logic", ("medical plan name", "current plan enrolled")),
    "inv_name":      ("S16 Census vs Invoice", ("invoice employee name",)),
    "match_pct":     ("S18 Match %", ("match %",)),
    "inv_tier":      ("S16 Census vs Invoice", ("invoice tier",)),
    "inv_status":    ("S16 Census vs Invoice", ("invoice status",)),
    "comparison":    ("S16 Census vs Invoice", ("comparison result",)),
    "inv_plan":      ("S16 Census vs Invoice", ("invoice plan name",)),
    "inv_premium":   ("S19 Premiums", ("invoice premium",)),
    "renew_premium": ("S19 Premiums", ("renewal premium",)),
    "census_premium": ("S19 Premiums", ("census monthly premium", "monthly total premium")),
    "email":         ("S10 Standardization", ("email*", "employee email address", "email")),
    "hire_date":     ("S10 Standardization", ("hire date",)),
}
NAME_KEYS = {"first": ("first name", "first name *"), "last": ("last name", "last name *")}
ALIAS = {a: k for k, (_, al) in FIELDS.items() for a in al}


def _hdr(v) -> str:
    s = str(v or "").split("\n")[0].strip().lower()
    return re.sub(r"\s+", " ", s).rstrip(" *").strip()


def norm(field: str, v):
    if v is None:
        return ""
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    if s == "":
        return ""
    if field == "dob" or field == "hire_date":
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%Y-%m-%d %H:%M:%S"):
            try:
                return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
            except ValueError:
                pass
    if field == "gender":
        return {"MALE": "M", "FEMALE": "F"}.get(s.upper(), s.upper()[:1])
    if field == "zip":
        s = re.sub(r"\.0$", "", s)
        return s.zfill(5)[:5] if s.isdigit() else s.upper()
    if field == "member_type":
        u = s.upper()
        return {"EMPLOYEE": "EE", "SPOUSE": "SP", "CHILD": "CH", "PARTNER": "SP", "DOMESTIC PARTNER": "SP"}.get(u, u)
    if field == "match_pct":
        try:
            f = float(s.rstrip("%"))
            return f"{f / 100 if f > 1 else f:.2f}"
        except ValueError:
            return s.upper()
    if field.endswith("premium"):
        try:
            return f"{float(str(s).replace('$', '').replace(',', '')):.2f}"
        except ValueError:
            return s.upper()
    if field == "cobra":
        return {"YES": "Y", "NO": "N", "TRUE": "Y", "FALSE": "N"}.get(s.upper(), s.upper())
    s = re.sub(r"\.0$", "", s)
    return re.sub(r"\s+", " ", s).upper()


# --------------------------------------------------------------------------- workbook reading
def template_of(path: Path) -> str:
    n = path.name.lower()
    if "sbu" in n:
        return "SBU"
    if "rapt" in n:
        return "RAPT"
    if "marsh" in n:
        return "MARSH"
    return "OTHER"


def read_census(path: Path) -> dict:
    wb = openpyxl.load_workbook(lp(path), data_only=True, read_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(max_row=3000, values_only=True))
    hr = None
    for i, r in enumerate(rows[:40]):
        h = [_hdr(c) for c in r]
        if "first name" in h and "last name" in h:
            hr = i
            break
    if hr is None:
        return {"members": {}, "header": {}, "fields": set()}
    heads = [_hdr(c) for c in rows[hr]]
    col = {}
    for j, h in enumerate(heads):
        if h in NAME_KEYS["first"]:
            col.setdefault("first", j)
        elif h in NAME_KEYS["last"]:
            col.setdefault("last", j)
        elif h in ALIAS:
            col.setdefault(ALIAS[h], j)
    members: dict[tuple, dict] = {}
    for r in rows[hr + 1:]:
        if r is None:
            continue
        g = lambda k: r[col[k]] if k in col and col[k] < len(r) else None
        first, last = norm("x", g("first")), norm("x", g("last"))
        if not first and not last:
            continue
        if first.startswith("REQUIRED"):
            continue
        rec = {k: norm(k, g(k)) for k in FIELDS if k in col}
        key = (first, last, rec.get("dob", ""))
        n = 1
        while key in members:
            n += 1
            key = (first, last, f"{rec.get('dob', '')}#{n}")
        members[key] = rec
    # group header block (rows above header): label -> value
    header = {}
    for r in rows[:hr]:
        cells = [c for c in r if c is not None]
        for a, b in zip(cells, cells[1:]):
            if isinstance(a, str) and a.strip().endswith(":"):
                header[a.strip().rstrip(":").lstrip("*").strip().lower()] = norm("x", b)
    return {"members": members, "header": header, "fields": {k for k in FIELDS if k in col}}


def find_outputs(folder: Path) -> dict[str, Path]:
    out = {}
    if not os.path.isdir(lp(folder)):
        return out
    files = [
        folder / f for f in os.listdir(lp(folder))
        if f.lower().endswith(".xlsx") and not f.startswith("~$")
    ]
    # Pick the newest generated workbook per template when multiple runs exist in the folder.
    files.sort(key=lambda p: os.path.getmtime(lp(p)), reverse=True)
    for p in files:
        t = template_of(p)
        if t != "OTHER":
            out.setdefault(t, p)
    return out


# --------------------------------------------------------------------------- scoring
def score_workbook(ref: dict, ours: dict, sec: dict, diffs: list, label: str) -> None:
    R, O = ref["members"], ours["members"]
    loose = lambda k: (k[0], k[1])
    o_loose = defaultdict(list)
    for k in O:
        o_loose[loose(k)].append(k)
    # population (S8/S9): every reference member must exist; no extras
    matched = {}
    for k in R:
        if k in O:
            matched[k] = k
        elif o_loose.get(loose(k)):
            matched[k] = o_loose[loose(k)][0]
    s = sec["S8/S9 Population"]
    s[1] += len(R) + max(0, len(O) - len(matched))
    s[0] += len(matched)
    for k in R:
        if k not in matched:
            diffs.append((label, "S8/S9 Population", "missing member", " ".join(k), "", ""))
    used = set(matched.values())
    for k in O:
        if k not in used:
            diffs.append((label, "S8/S9 Population", "extra member", " ".join(k), "", ""))
    # field-level
    for rk, ok in matched.items():
        for f in ref["fields"]:
            secname = FIELDS[f][0]
            rv, ov = R[rk].get(f, ""), O[ok].get(f, "") if f in ours["fields"] else "<column missing>"
            sec[secname][1] += 1
            if rv == ov:
                sec[secname][0] += 1
            else:
                diffs.append((label, secname, f, " ".join(rk), rv, ov))
    # header block (S22 prospect info)
    for hk, hv in ref["header"].items():
        if not hv:
            continue
        sec["S22 Prospect Info"][1] += 1
        ov = ours["header"].get(hk, "")
        if ov == hv:
            sec["S22 Prospect Info"][0] += 1
        else:
            diffs.append((label, "S22 Prospect Info", hk, "-", hv, ov))


def find_newest_email(folder: Path) -> Path | None:
    if not os.path.isdir(lp(folder)):
        return None
    files = [
        folder / f for f in os.listdir(lp(folder))
        if f.lower().endswith(".docx") and ("email" in f.lower() or "missing_information" in f.lower()) and not f.startswith("~$")
    ]
    if not files:
        return None
    files.sort(key=lambda p: os.path.getmtime(lp(p)), reverse=True)
    return files[0]


def parse_email_docx(path: Path) -> tuple[str, list[tuple[str, list[str]]]]:
    """Parse a Missing Information Email .docx into `(subject, [(heading, [items])])`."""
    import docx as _docx
    d = _docx.Document(lp(path))
    lines = [p.text.strip() for p in d.paragraphs if p.text.strip()]
    subject = ""
    sections: list[tuple[str, list[str]]] = []
    known_headings = {
        "Document Access", "Submission Routing", "GHQ", "SBC",
        "Census vs. Invoice Comparison", "Renewal", "Claims Documents",
        "Census Clarification", "Rate Sheet",
    }
    cur_h: str | None = None
    for ln in lines:
        if ln.lower().startswith("subject:"):
            subject = ln.split(":", 1)[1].strip()
            continue
        if ln in ("Hello,", "Thank you.", "Thank you") or ln.startswith("Please provide or clarify the following"):
            continue
        if ln in known_headings:
            cur_h = ln
            sections.append((cur_h, []))
            continue
        if cur_h is not None:
            sections[-1][1].append(ln.lstrip("•-* ").strip())
    return subject, sections


def score_email(ref_path: Path | None, our_path: Path | None, is_florida: bool, sec: dict, diffs: list) -> dict:
    """Score Missing Information Email against §28/§29 compliance and Copilot's section structure."""
    if ref_path is None:
        return {"present": our_path is not None, "violations": [], "ref_sections": [], "our_sections": []}
    sys.path.insert(0, str(BACKEND))
    from rules.s28_s29_missing_email import AUTHORIZED_EMAIL_SECTIONS, audit_email_compliance

    ref_subj, ref_secs = parse_email_docx(ref_path)
    ref_hset = {h for h, items in ref_secs if items}
    sec["S28/S29 Email"][1] += 1
    if our_path is None:
        diffs.append(("EMAIL", "S28/S29 Email", "email_file", "-", ref_path.name, "MISSING"))
        return {"present": False, "violations": ["Missing email docx"], "ref_sections": sorted(ref_hset), "our_sections": []}
    sec["S28/S29 Email"][0] += 1

    our_subj, our_secs = parse_email_docx(our_path)
    our_hset = {h for h, items in our_secs if items}

    # Check §28/§29 compliance (subject, authorized headings only, zero §29 false positives)
    is_virgin_ref = not any("invoice or benefit enrollment register was not provided" in " ".join(it).lower() for _, it in ref_secs) and (
        any("no current employer-sponsored medical" in " ".join(it).lower() or "not through the employer" in " ".join(it).lower() for _, it in ref_secs)
    )
    violations = audit_email_compliance(our_subj, our_secs, is_florida=is_florida, is_virgin=is_virgin_ref)

    # Score: 1 point for Subject, 1 point for Authorized Headings Only, 1 point for Zero §29 False Positives
    for label, ok, detail in [
        ("subject_format", not any(v.startswith("S28.1") for v in violations), "; ".join(v for v in violations if v.startswith("S28.1"))),
        ("authorized_headings", not any(v.startswith("S28.3") or v.startswith("S28.5") for v in violations), "; ".join(v for v in violations if v.startswith(("S28.3", "S28.5")))),
        ("s29_zero_false_positives", not any(v.startswith("S29") for v in violations), "; ".join(v for v in violations if v.startswith("S29"))[:120]),
    ]:
        sec["S28/S29 Email"][1] += 1
        if ok:
            sec["S28/S29 Email"][0] += 1
        else:
            diffs.append(("EMAIL", "S28/S29 Email", label, "-", "0 violations", detail))

    # Score section-set agreement on core §28.3 sections vs Copilot
    for sh in ("GHQ", "SBC", "Census vs. Invoice Comparison", "Renewal", "Claims Documents"):
        sec["S28/S29 Email"][1] += 1
        in_ref, in_our = (sh in ref_hset), (sh in our_hset)
        if in_ref == in_our:
            sec["S28/S29 Email"][0] += 1
        else:
            diffs.append(("EMAIL", "S28/S29 Email", f"section:{sh}", "-", "present" if in_ref else "absent", "present" if in_our else "absent"))

    return {
        "present": True,
        "violations": violations,
        "ref_sections": sorted(ref_hset),
        "our_sections": sorted(our_hset),
    }


def read_summary_kpis(path: Path) -> dict[str, str]:
    """Read the canonical §23 Summary Sheet KPIs from a Marsh or RAPT workbook."""
    wb = openpyxl.load_workbook(lp(path), data_only=True, read_only=True)
    ws = None
    for sname in wb.sheetnames:
        if "summary" in sname.lower():
            ws = wb[sname]
            break
    if ws is None:
        wb.close()
        return {}
    canonical_labels = {
        "total employees": "total_employees",
        "enrolled employees": "enrolled_employees",
        "other employees not enrolled": "other_not_enrolled",
        "waiting period (wp)": "waiting_period_wp",
        "waived (wo)": "waived_wo",
        "not eligible (ne)": "not_eligible_ne",
        "refused coverage (rc)": "refused_coverage_rc",
        "lives covered": "lives_covered",
        "enrollment percentage": "enrollment_pct",
    }
    out: dict[str, str] = {}
    for row in ws.iter_rows(min_row=1, max_row=45, max_col=4, values_only=True):
        if not row or row[0] is None:
            continue
        lbl = re.sub(r"\s+", " ", str(row[0]).strip().rstrip(":").lower())
        key = canonical_labels.get(lbl)
        if not key or key in out:
            continue
        val = row[1] if len(row) > 1 else None
        if val is None or str(val).strip() == "":
            continue
        s = str(val).strip()
        if key == "enrollment_pct":
            try:
                f = float(s.rstrip("%"))
                out[key] = f"{f / 100.0 if f > 1.0 else f:.3f}"
            except ValueError:
                out[key] = s.upper()
        else:
            try:
                out[key] = str(int(round(float(s.replace(",", "")))))
            except ValueError:
                out[key] = s.upper()
    wb.close()
    return out


def score_summary_sheet(ref_path: Path, our_path: Path, sec: dict, diffs: list, label: str) -> None:
    """Compare §23 Summary Sheet KPIs between Copilot reference and our workbook."""
    ref_kpis = read_summary_kpis(ref_path)
    if not ref_kpis:
        return
    our_kpis = read_summary_kpis(our_path)
    for k, rv in ref_kpis.items():
        ov = our_kpis.get(k, "")
        sec["S23 Summary Sheet"][1] += 1
        if rv == ov:
            sec["S23 Summary Sheet"][0] += 1
        else:
            diffs.append((label, "S23 Summary Sheet", k, "-", rv, ov))


def score_case(case: dict) -> dict:
    ref_dir = Path(case["path"]) / "Output"
    ours_dir = RUNS / case["id"]
    refs, ours = find_outputs(ref_dir), find_outputs(ours_dir)
    sec = defaultdict(lambda: [0, 0])
    diffs: list = []
    templates = {}
    for t, rp in refs.items():
        sec["S4 Template Routing"][1] += 1
        if t not in ours:
            templates[t] = "MISSING"
            diffs.append((t, "S4 Template Routing", "workbook missing", rp.name, "present", "absent"))
            # count everything in the missing workbook as wrong
            ref = read_census(rp)
            n = len(ref["members"])
            sec["S8/S9 Population"][1] += n
            continue
        sec["S4 Template Routing"][0] += 1
        templates[t] = "ok"
        score_workbook(read_census(rp), read_census(ours[t]), sec, diffs, t)
        if t in ("MARSH", "RAPT"):
            score_summary_sheet(rp, ours[t], sec, diffs, t)
    for t in ours:
        if t not in refs:
            sec["S4 Template Routing"][1] += 1
            diffs.append((t, "S4 Template Routing", "unexpected workbook", ours[t].name, "absent", "present"))
    # Score Missing Information Email (§28/§29)
    is_fl = "RAPT" in refs
    email_res = score_email(find_newest_email(ref_dir), find_newest_email(ours_dir), is_fl, sec, diffs)
    got = sum(v[0] for v in sec.values())
    tot = sum(v[1] for v in sec.values())
    return {"id": case["id"], "templates": templates, "email": email_res, "sections": {k: v for k, v in sec.items()},
            "score": round(100 * got / tot, 1) if tot else 0.0, "diffs": diffs, "ran": bool(ours)}


# --------------------------------------------------------------------------- running pipeline
def run_case(case: dict) -> str:
    sys.path.insert(0, str(BACKEND))
    from main import run_pipeline  # noqa: E402
    src = Path(case["path"]) / "Input"
    out = RUNS / case["id"]
    out.mkdir(parents=True, exist_ok=True)
    files = [Path(lp(src / f)) for f in sorted(os.listdir(lp(src)))]
    t0 = time.time()
    try:
        run_pipeline(files, out, case_id=f"golden_{case['id']}", enable_learning=False)
        return f"ok {time.time() - t0:.0f}s"
    except Exception as e:  # keep going for the other cases
        (out / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
        return f"ERROR {type(e).__name__}: {e}"[:200]


# --------------------------------------------------------------------------- report
def write_report(results: list[dict]) -> Path:
    REPORTS.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    agg = defaultdict(lambda: [0, 0])
    for r in results:
        for k, (g, t) in r["sections"].items():
            agg[k][0] += g
            agg[k][1] += t
    lines = [f"# Golden-set score report ({stamp})", ""]
    G = sum(v[0] for v in agg.values()); T = sum(v[1] for v in agg.values())
    lines += [f"**Overall field accuracy: {100 * G / T if T else 0:.1f}%** ({G}/{T})", "",
              "## Per case", "", "| Case | Score | Templates | Ran |", "|---|---|---|---|"]
    for r in results:
        lines.append(f"| {r['id']} | {r['score']}% | {r['templates']} | {r['ran']} |")
    lines += ["", "## Per section (worst first = convert to code first)", "",
              "| Section | Correct | Total | Accuracy | Errors |", "|---|---|---|---|---|"]
    for k, (g, t) in sorted(agg.items(), key=lambda kv: (kv[1][0] / kv[1][1]) if kv[1][1] else 1):
        lines.append(f"| {k} | {g} | {t} | {100 * g / t if t else 0:.1f}% | {t - g} |")
    lines += ["", "## Sample diffs (first 25 per case)", ""]
    for r in results:
        lines += [f"### {r['id']}", "", "| WB | Section | Field | Member | Copilot | Ours |", "|---|---|---|---|---|---|"]
        for d in r["diffs"][:25]:
            lines.append("| " + " | ".join(str(x).replace("|", "/")[:60] for x in d) + " |")
        lines.append("")
    p = REPORTS / f"score_{stamp}.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    (REPORTS / f"score_{stamp}.json").write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
    return p


def main() -> None:
    global RUNS
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true", help="run the pipeline before scoring")
    ap.add_argument("--case", default="", help="substring filter on case id")
    ap.add_argument("--cases", default="cases.json", help="cases registry JSON filename in golden_set/")
    ap.add_argument("--runs-dir", default="", help="optional runs subfolder name (e.g. runs_set2)")
    a = ap.parse_args()
    if a.runs_dir:
        RUNS = HERE / a.runs_dir
    cases = json.loads((HERE / a.cases).read_text(encoding="utf-8"))
    cases = [c for c in cases if a.case.lower() in c["id"].lower()]
    results = []
    for c in cases:
        if a.run:
            print(f"[run] {c['id']}: {run_case(c)}", flush=True)
        r = score_case(c)
        results.append(r)
        print(f"[score] {c['id']}: {r['score']}%  {r['templates']}", flush=True)
    print("\nReport:", write_report(results))


if __name__ == "__main__":
    main()
