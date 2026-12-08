"""Unit & integration tests for backend/usage_tracker.py and /api/usage/* endpoints."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import openpyxl
import pytest
from fastapi import HTTPException
from fastapi.responses import FileResponse

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import usage_tracker as ut


def test_default_claude_opus_5_5_rates_and_env_override(monkeypatch):
    for var in (
        "ANTHROPIC_PRICE_INPUT_PER_M",
        "ANTHROPIC_PRICE_CACHE_WRITE_PER_M",
        "ANTHROPIC_PRICE_CACHE_READ_PER_M",
        "ANTHROPIC_PRICE_OUTPUT_PER_M",
    ):
        monkeypatch.delenv(var, raising=False)

    assert ut.get_model_rates_per_m("claude-opus-5-5") == (5.0, 6.25, 0.50, 25.0)
    assert ut.get_model_rates_per_m("claude-sonnet-4-5") == (3.0, 3.75, 0.30, 15.0)

    monkeypatch.setenv("ANTHROPIC_PRICE_INPUT_PER_M", "10.0")
    monkeypatch.setenv("ANTHROPIC_PRICE_OUTPUT_PER_M", "40.0")
    assert ut.get_model_rates_per_m("claude-opus-5-5") == (10.0, 12.5, 1.0, 40.0)


def test_compute_call_cost_exact_math(monkeypatch):
    for var in (
        "ANTHROPIC_PRICE_INPUT_PER_M",
        "ANTHROPIC_PRICE_CACHE_WRITE_PER_M",
        "ANTHROPIC_PRICE_CACHE_READ_PER_M",
        "ANTHROPIC_PRICE_OUTPUT_PER_M",
    ):
        monkeypatch.delenv(var, raising=False)

    # 1M uncached input ($5) + 1M cache write ($6.25) + 1M cache read ($0.50) + 1M output ($25) = $36.75
    # Without cache: 3M input ($15) + 1M output ($25) = $40.00 -> savings = $3.25
    cost = ut.compute_call_cost(
        model="claude-opus-5-5",
        uncached_input_tokens=1_000_000,
        cache_write_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    assert cost["cost_input_usd"] == pytest.approx(5.0, abs=1e-6)
    assert cost["cost_cache_write_usd"] == pytest.approx(6.25, abs=1e-6)
    assert cost["cost_cache_read_usd"] == pytest.approx(0.50, abs=1e-6)
    assert cost["cost_output_usd"] == pytest.approx(25.0, abs=1e-6)
    assert cost["total_cost_usd"] == pytest.approx(36.75, abs=1e-6)
    assert cost["cost_without_cache_usd"] == pytest.approx(40.0, abs=1e-6)
    assert cost["cache_savings_usd"] == pytest.approx(3.25, abs=1e-6)


def test_single_living_excel_report_and_sqlite_persistence(tmp_path, monkeypatch):
    for var in (
        "ANTHROPIC_PRICE_INPUT_PER_M",
        "ANTHROPIC_PRICE_CACHE_WRITE_PER_M",
        "ANTHROPIC_PRICE_CACHE_READ_PER_M",
        "ANTHROPIC_PRICE_OUTPUT_PER_M",
    ):
        monkeypatch.delenv(var, raising=False)

    db_path = tmp_path / "prospect_usage.sqlite3"
    report_path = tmp_path / "Prospect_API_Usage_Report.xlsx"
    monkeypatch.setenv("CENSUS_USAGE_DB_PATH", str(db_path))
    monkeypatch.setenv("CENSUS_USAGE_REPORT_PATH", str(report_path))

    # --- Run 1 ---
    _, tok1 = ut.start_prospect_run(case_id="case_alpha", source_channel="web_ui")
    ut.record_api_call(
        step_name="extract_prospect",
        model="claude-opus-5-5",
        file_name="rfp.pdf",
        uncached_input_tokens=10_000,
        cache_write_tokens=20_000,
        cache_read_tokens=0,
        output_tokens=2_000,
        latency_sec=1.5,
    )
    ut.record_api_call(
        step_name="extract_invoice",
        model="claude-opus-5-5",
        file_name="invoice.pdf",
        uncached_input_tokens=5_000,
        cache_write_tokens=0,
        cache_read_tokens=20_000,
        output_tokens=3_000,
        latency_sec=2.1,
    )
    ut.record_local_cache_hit(step_name="extract_census", model="claude-opus-5-5", file_name="census.xlsx")
    s1 = ut.finish_prospect_run(
        tok1,
        prospect_name="Alpha Health LLC",
        carrier="Florida Blue",
        state="FL",
        status="PASSED",
        workbook_generated=True,
        employees_count=42,
        dependents_count=18,
    )

    assert s1["total_api_calls"] == 2
    assert s1["total_local_cache_hits"] == 1
    assert s1["total_tokens"] == 60_000
    assert s1["total_cost_usd"] == pytest.approx(0.335, abs=1e-4)

    # --- Run 2 ---
    _, tok2 = ut.start_prospect_run(case_id="case_beta", source_channel="cli")
    ut.record_api_call(
        step_name="agent_intake_blueprint",
        model="claude-opus-5-5",
        file_name="intake.pdf",
        uncached_input_tokens=100_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        output_tokens=4_000,
        latency_sec=3.0,
    )
    s2 = ut.finish_prospect_run(
        tok2,
        prospect_name="Beta Logistics Inc",
        carrier="Cigna",
        state="TX",
        status="PASSED",
        workbook_generated=True,
        employees_count=15,
        dependents_count=5,
    )

    assert s2["total_api_calls"] == 1
    assert s2["total_cost_usd"] == pytest.approx(0.60, abs=1e-4)

    # Verify strictly ONE single Excel report exists (never duplicated!)
    xlsx_files = list(tmp_path.glob("*.xlsx"))
    assert len(xlsx_files) == 1
    assert xlsx_files[0].name == "Prospect_API_Usage_Report.xlsx"

    # Verify DB totals and detail
    totals = ut.get_overall_totals()
    assert totals["total_runs"] == 2
    assert totals["unique_prospects"] == 2
    assert totals["total_api_calls"] == 3
    assert totals["total_local_cache_hits"] == 1
    assert totals["total_cost_usd"] == pytest.approx(0.935, abs=1e-4)

    detail = ut.get_run_detail(s1["run_id"])
    assert detail is not None
    assert detail["prospect_name"] == "Alpha Health LLC"
    assert len(detail["calls"]) == 3  # 2 live API calls + 1 local cache hit

    # Verify Excel workbook contents across all 3 sheets
    wb = openpyxl.load_workbook(report_path, data_only=True)
    assert wb.sheetnames == ["Overview", "Prospect Runs", "API Call Breakdown"]

    ws_runs = wb["Prospect Runs"]
    prospect_names = [ws_runs.cell(r, 2).value for r in range(2, ws_runs.max_row + 1)]
    assert "Alpha Health LLC" in prospect_names
    assert "Beta Logistics Inc" in prospect_names
    assert ws_runs.cell(ws_runs.max_row, 1).value == "GRAND TOTAL"

    ws_calls = wb["API Call Breakdown"]
    assert ws_calls.max_row >= 5  # header + 4 call rows across both runs
    wb.close()


def test_thread_context_isolation(tmp_path, monkeypatch):
    db_path = tmp_path / "isolated.sqlite3"
    report_path = tmp_path / "Prospect_API_Usage_Report.xlsx"
    monkeypatch.setenv("CENSUS_USAGE_DB_PATH", str(db_path))
    monkeypatch.setenv("CENSUS_USAGE_REPORT_PATH", str(report_path))

    results = {}
    barrier = threading.Barrier(2)

    def worker(name: str, n_calls: int):
        _, tok = ut.start_prospect_run(case_id=name, source_channel="web_ui")
        barrier.wait()
        for i in range(n_calls):
            ut.record_api_call(
                step_name=f"{name}_step_{i}",
                model="claude-opus-5-5",
                uncached_input_tokens=1_000,
                output_tokens=100,
            )
        results[name] = ut.finish_prospect_run(tok, prospect_name=name, rebuild_report=False)

    t1 = threading.Thread(target=worker, args=("Prospect_A", 2))
    t2 = threading.Thread(target=worker, args=("Prospect_B", 5))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert results["Prospect_A"]["total_api_calls"] == 2
    assert results["Prospect_B"]["total_api_calls"] == 5


def test_fail_safe_never_raises(monkeypatch, tmp_path):
    # Point DB path to an impossible directory path (existing regular file used as parent)
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    monkeypatch.setenv("CENSUS_USAGE_DB_PATH", str(blocker / "db.sqlite3"))
    monkeypatch.setenv("CENSUS_USAGE_REPORT_PATH", str(blocker / "report.xlsx"))

    _, tok = ut.start_prospect_run(case_id="fail_safe_test")
    ut.record_api_call(step_name="step1", uncached_input_tokens=500, output_tokens=50)
    summary = ut.finish_prospect_run(tok, prospect_name="Safe Corp")
    assert summary["total_api_calls"] == 1


def test_api_usage_endpoints(tmp_path, monkeypatch):
    db_path = tmp_path / "api_usage.sqlite3"
    report_path = tmp_path / "Prospect_API_Usage_Report.xlsx"
    monkeypatch.setenv("CENSUS_USAGE_DB_PATH", str(db_path))
    monkeypatch.setenv("CENSUS_USAGE_REPORT_PATH", str(report_path))

    _, tok = ut.start_prospect_run(case_id="api_case", source_channel="web_ui")
    ut.record_api_call(
        step_name="extract_prospect",
        model="claude-opus-5-5",
        uncached_input_tokens=20_000,
        output_tokens=1_000,
    )
    summary = ut.finish_prospect_run(tok, prospect_name="Endpoint Test Corp", carrier="Cigna", state="GA")

    import api as api_mod

    route_paths = {getattr(r, "path", "") for r in api_mod.app.routes}
    assert "/api/usage/runs" in route_paths
    assert "/api/usage/runs/{run_id}" in route_paths
    assert "/api/usage/report.xlsx" in route_paths

    body = api_mod.api_usage_runs(limit=100)
    assert body["totals"]["total_runs"] == 1
    assert len(body["runs"]) == 1
    assert body["runs"][0]["prospect_name"] == "Endpoint Test Corp"

    detail = api_mod.api_usage_run_detail(summary["run_id"])
    assert len(detail["calls"]) == 1

    with pytest.raises(HTTPException) as exc_info:
        api_mod.api_usage_run_detail("does_not_exist")
    assert exc_info.value.status_code == 404

    resp_xlsx = api_mod.api_usage_report_xlsx()
    assert isinstance(resp_xlsx, FileResponse)
    assert Path(resp_xlsx.path).exists()
    assert Path(resp_xlsx.path).stat().st_size > 1000
