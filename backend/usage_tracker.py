"""Per-Prospect API Call, Token & Cost Tracking Database + Single Master Excel Report.

Maintains:
  1. Persistent SQLite database: `backend/usage_storage/prospect_usage.sqlite3`
     - `prospect_runs` : 1 row per prospect run (total API calls, local cache hits, tokens, USD cost)
     - `api_calls`     : 1 row per individual LLM call or local cache hit (step-by-step audit)
  2. Single living Excel report: `backend/usage_storage/Prospect_API_Usage_Report.xlsx`
     - Always updated atomically in place after each run (NEVER creates duplicate report files)
     - 3 clean sheets: `Overview`, `Prospect Runs`, `API Call Breakdown`

Design guarantee:
  - Purely passive observer. Every hook is wrapped in fail-safe error handling so tracker I/O
    can NEVER fail, block, or alter census/workbook/email output.
  - Thread- and async-safe via `contextvars.ContextVar` (concurrent Web UI requests stay isolated).
"""
from __future__ import annotations

import contextvars
import datetime as dt
import logging
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("census.usage_tracker")

BACKEND_DIR = Path(__file__).resolve().parent
DEFAULT_STORAGE_DIR = BACKEND_DIR / "usage_storage"
DEFAULT_DB_PATH = DEFAULT_STORAGE_DIR / "prospect_usage.sqlite3"
DEFAULT_REPORT_PATH = DEFAULT_STORAGE_DIR / "Prospect_API_Usage_Report.xlsx"

# Per-1M-token USD pricing table: (input, cache_write, cache_read, output)
# Default for claude-opus-5-5: $5.00 in / $6.25 cache write (1.25x) / $0.50 cache read (0.10x) / $25.00 out
_MODEL_PRICING_PER_M: list[tuple[tuple[str, ...], tuple[float, float, float, float]]] = [
    (("opus-5-5", "opus-5.5", "opus-4-6", "opus-4.6", "opus-4-5", "opus-4.5"), (5.00, 6.25, 0.50, 25.00)),
    (("opus-4-1", "opus-4.1", "opus-4", "opus-3"), (15.00, 18.75, 1.50, 75.00)),
    (("sonnet",), (3.00, 3.75, 0.30, 15.00)),
    (("haiku",), (1.00, 1.25, 0.10, 5.00)),
]
_DEFAULT_OPUS_55_RATES = (5.00, 6.25, 0.50, 25.00)

_DB_LOCK = threading.RLock()
_REPORT_LOCK = threading.RLock()


def _env_float(name: str) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def get_model_rates_per_m(model: str = "") -> tuple[float, float, float, float]:
    """Return `(input_per_m, cache_write_per_m, cache_read_per_m, output_per_m)` in USD.

    Honors optional `.env` overrides (`ANTHROPIC_PRICE_INPUT_PER_M`, etc.); otherwise matches
    `model` against Anthropic's published per-1M-token pricing (defaulting to `claude-opus-5-5`).
    """
    m_low = (model or os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")).lower()
    base = _DEFAULT_OPUS_55_RATES
    for tags, rates in _MODEL_PRICING_PER_M:
        if any(t in m_low for t in tags):
            base = rates
            break

    ov_in = _env_float("ANTHROPIC_PRICE_INPUT_PER_M")
    ov_cw = _env_float("ANTHROPIC_PRICE_CACHE_WRITE_PER_M")
    ov_cr = _env_float("ANTHROPIC_PRICE_CACHE_READ_PER_M")
    ov_out = _env_float("ANTHROPIC_PRICE_OUTPUT_PER_M")

    p_in = ov_in if ov_in is not None else base[0]
    p_cw = ov_cw if ov_cw is not None else (round(p_in * 1.25, 4) if ov_in is not None else base[1])
    p_cr = ov_cr if ov_cr is not None else (round(p_in * 0.10, 4) if ov_in is not None else base[2])
    p_out = ov_out if ov_out is not None else base[3]
    return (p_in, p_cw, p_cr, p_out)


def compute_call_cost(
    *,
    model: str = "",
    uncached_input_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
    output_tokens: int = 0,
) -> dict[str, float]:
    """Compute exact USD cost breakdown and cache savings for an Anthropic API call."""
    p_in, p_cw, p_cr, p_out = get_model_rates_per_m(model)
    c_in = (uncached_input_tokens / 1_000_000.0) * p_in
    c_cw = (cache_write_tokens / 1_000_000.0) * p_cw
    c_cr = (cache_read_tokens / 1_000_000.0) * p_cr
    c_out = (output_tokens / 1_000_000.0) * p_out
    total = c_in + c_cw + c_cr + c_out
    no_cache = ((uncached_input_tokens + cache_write_tokens + cache_read_tokens) / 1_000_000.0) * p_in + c_out
    savings = max(0.0, no_cache - total)
    return {
        "cost_input_usd": round(c_in, 6),
        "cost_cache_write_usd": round(c_cw, 6),
        "cost_cache_read_usd": round(c_cr, 6),
        "cost_output_usd": round(c_out, 6),
        "total_cost_usd": round(total, 6),
        "cost_without_cache_usd": round(no_cache, 6),
        "cache_savings_usd": round(savings, 6),
    }


@dataclass
class _ActiveRun:
    run_id: str
    case_id: str
    source_channel: str
    started_at: str
    t0: float
    db_path: Path
    report_path: Path
    model: str = ""
    total_api_calls: int = 0
    total_local_cache_hits: int = 0
    uncached_input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    local_saved_tokens: int = 0
    cost_input_usd: float = 0.0
    cost_cache_write_usd: float = 0.0
    cost_cache_read_usd: float = 0.0
    cost_output_usd: float = 0.0
    total_cost_usd: float = 0.0
    cost_without_cache_usd: float = 0.0
    cache_savings_usd: float = 0.0
    calls: list[dict[str, Any]] = field(default_factory=list)


_ACTIVE_RUN: contextvars.ContextVar[Optional[_ActiveRun]] = contextvars.ContextVar(
    "census_active_usage_run", default=None
)


def _get_db_path(db_path: Optional[Path] = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_p = os.getenv("CENSUS_USAGE_DB_PATH", "").strip()
    return Path(env_p) if env_p else DEFAULT_DB_PATH


def _get_report_path(report_path: Optional[Path] = None) -> Path:
    if report_path is not None:
        return Path(report_path)
    env_p = os.getenv("CENSUS_USAGE_REPORT_PATH", "").strip()
    return Path(env_p) if env_p else DEFAULT_REPORT_PATH


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_usage_db(db_path: Optional[Path] = None) -> Path:
    """Ensure the SQLite usage database and schema exist."""
    path = _get_db_path(db_path)
    with _DB_LOCK:
        with _connect(path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS prospect_runs (
                    run_id TEXT PRIMARY KEY,
                    case_id TEXT,
                    prospect_name TEXT,
                    carrier TEXT,
                    state TEXT,
                    source_channel TEXT,
                    status TEXT,
                    workbook_generated INTEGER DEFAULT 0,
                    employees_count INTEGER DEFAULT 0,
                    dependents_count INTEGER DEFAULT 0,
                    model TEXT,
                    total_api_calls INTEGER DEFAULT 0,
                    total_local_cache_hits INTEGER DEFAULT 0,
                    uncached_input_tokens INTEGER DEFAULT 0,
                    cache_write_tokens INTEGER DEFAULT 0,
                    cache_read_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    total_tokens INTEGER DEFAULT 0,
                    cost_input_usd REAL DEFAULT 0.0,
                    cost_cache_write_usd REAL DEFAULT 0.0,
                    cost_cache_read_usd REAL DEFAULT 0.0,
                    cost_output_usd REAL DEFAULT 0.0,
                    total_cost_usd REAL DEFAULT 0.0,
                    cost_without_cache_usd REAL DEFAULT 0.0,
                    cache_savings_usd REAL DEFAULT 0.0,
                    started_at TEXT,
                    finished_at TEXT,
                    duration_sec REAL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS api_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    step_name TEXT,
                    file_name TEXT,
                    model TEXT,
                    cache_status TEXT,
                    uncached_input_tokens INTEGER DEFAULT 0,
                    cache_write_tokens INTEGER DEFAULT 0,
                    cache_read_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    latency_sec REAL DEFAULT 0.0,
                    cost_usd REAL DEFAULT 0.0,
                    FOREIGN KEY (run_id) REFERENCES prospect_runs(run_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_api_calls_run_id ON api_calls(run_id);
                CREATE INDEX IF NOT EXISTS idx_prospect_runs_started ON prospect_runs(started_at DESC);
                """
            )
    return path


def start_prospect_run(
    case_id: str = "",
    source_channel: str = "cli",
    db_path: Optional[Path] = None,
    report_path: Optional[Path] = None,
) -> tuple[str, contextvars.Token]:
    """Begin tracking a single prospect pipeline run in the current execution context."""
    now_utc = dt.datetime.now(dt.timezone.utc)
    run_id = f"run_{now_utc.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    active = _ActiveRun(
        run_id=run_id,
        case_id=case_id or run_id,
        source_channel=source_channel or "cli",
        started_at=now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        t0=time.perf_counter(),
        db_path=_get_db_path(db_path),
        report_path=_get_report_path(report_path),
        model=os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5"),
    )
    token = _ACTIVE_RUN.set(active)
    return run_id, token


def record_api_call(
    *,
    step_name: str,
    model: str = "",
    uncached_input_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
    output_tokens: int = 0,
    latency_sec: float = 0.0,
    file_name: str = "",
) -> None:
    """Record one live Anthropic API call into the currently active prospect run (fail-safe)."""
    try:
        run = _ACTIVE_RUN.get()
        if run is None:
            return
        eff_model = model or run.model or os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
        run.model = eff_model
        if cache_read_tokens > 0:
            c_status = "anthropic_hit"
        elif cache_write_tokens > 0:
            c_status = "anthropic_write"
        else:
            c_status = "uncached"

        costs = compute_call_cost(
            model=eff_model,
            uncached_input_tokens=uncached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            cache_read_tokens=cache_read_tokens,
            output_tokens=output_tokens,
        )

        run.total_api_calls += 1
        run.uncached_input_tokens += int(uncached_input_tokens)
        run.cache_write_tokens += int(cache_write_tokens)
        run.cache_read_tokens += int(cache_read_tokens)
        run.output_tokens += int(output_tokens)
        run.cost_input_usd += costs["cost_input_usd"]
        run.cost_cache_write_usd += costs["cost_cache_write_usd"]
        run.cost_cache_read_usd += costs["cost_cache_read_usd"]
        run.cost_output_usd += costs["cost_output_usd"]
        run.total_cost_usd += costs["total_cost_usd"]
        run.cost_without_cache_usd += costs["cost_without_cache_usd"]
        run.cache_savings_usd += costs["cache_savings_usd"]

        run.calls.append(
            {
                "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "step_name": step_name or "llm_extraction",
                "file_name": file_name or "",
                "model": eff_model,
                "cache_status": c_status,
                "uncached_input_tokens": int(uncached_input_tokens),
                "cache_write_tokens": int(cache_write_tokens),
                "cache_read_tokens": int(cache_read_tokens),
                "output_tokens": int(output_tokens),
                "latency_sec": round(float(latency_sec or 0.0), 3),
                "cost_usd": round(costs["total_cost_usd"], 6),
            }
        )
    except Exception as exc:
        log.debug("usage_tracker.record_api_call skipped: %s", exc)


def record_local_cache_hit(
    *,
    step_name: str,
    model: str = "",
    tokens_saved_estimate: int = 0,
    file_name: str = "",
) -> None:
    """Record one Tier-1 local SQLite cache hit ($0 API cost) into the active run."""
    try:
        run = _ACTIVE_RUN.get()
        if run is None:
            return
        eff_model = model or run.model or os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
        p_in, _, _, _ = get_model_rates_per_m(eff_model)
        est_saved_usd = round((max(0, int(tokens_saved_estimate)) / 1_000_000.0) * p_in, 6)

        run.total_local_cache_hits += 1
        run.local_saved_tokens += max(0, int(tokens_saved_estimate))
        run.cost_without_cache_usd += est_saved_usd
        run.cache_savings_usd += est_saved_usd
        run.calls.append(
            {
                "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "step_name": step_name or "llm_extraction",
                "file_name": file_name or "",
                "model": eff_model,
                "cache_status": "local_hit",
                "uncached_input_tokens": 0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "latency_sec": 0.0,
                "cost_usd": 0.0,
            }
        )
    except Exception as exc:
        log.debug("usage_tracker.record_local_cache_hit skipped: %s", exc)


def finish_prospect_run(
    token: Optional[contextvars.Token] = None,
    *,
    prospect_name: str = "",
    carrier: str = "",
    state: str = "",
    status: str = "completed",
    workbook_generated: bool = False,
    employees_count: int = 0,
    dependents_count: int = 0,
    rebuild_report: bool = True,
) -> dict[str, Any]:
    """Persist the completed prospect run into SQLite and atomically refresh the single master report."""
    run = _ACTIVE_RUN.get()
    if token is not None:
        try:
            _ACTIVE_RUN.reset(token)
        except Exception:
            pass
    if run is None:
        return {}

    finished_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    duration_sec = round(time.perf_counter() - run.t0, 2)
    total_tokens = (
        run.uncached_input_tokens
        + run.cache_write_tokens
        + run.cache_read_tokens
        + run.output_tokens
    )
    summary = {
        "run_id": run.run_id,
        "case_id": run.case_id,
        "prospect_name": (prospect_name or run.case_id or "Unknown Prospect").strip(),
        "carrier": carrier or "",
        "state": state or "",
        "source_channel": run.source_channel,
        "status": status,
        "workbook_generated": 1 if workbook_generated else 0,
        "employees_count": int(employees_count or 0),
        "dependents_count": int(dependents_count or 0),
        "model": run.model,
        "total_api_calls": run.total_api_calls,
        "total_local_cache_hits": run.total_local_cache_hits,
        "uncached_input_tokens": run.uncached_input_tokens,
        "cache_write_tokens": run.cache_write_tokens,
        "cache_read_tokens": run.cache_read_tokens,
        "output_tokens": run.output_tokens,
        "total_tokens": total_tokens,
        "cost_input_usd": round(run.cost_input_usd, 6),
        "cost_cache_write_usd": round(run.cost_cache_write_usd, 6),
        "cost_cache_read_usd": round(run.cost_cache_read_usd, 6),
        "cost_output_usd": round(run.cost_output_usd, 6),
        "total_cost_usd": round(run.total_cost_usd, 4),
        "cost_without_cache_usd": round(run.cost_without_cache_usd, 4),
        "cache_savings_usd": round(run.cache_savings_usd, 4),
        "started_at": run.started_at,
        "finished_at": finished_at,
        "duration_sec": duration_sec,
        "report_path": str(run.report_path),
    }

    try:
        db_path = init_usage_db(run.db_path)
        with _DB_LOCK:
            with _connect(db_path) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO prospect_runs (
                        run_id, case_id, prospect_name, carrier, state, source_channel, status,
                        workbook_generated, employees_count, dependents_count, model,
                        total_api_calls, total_local_cache_hits,
                        uncached_input_tokens, cache_write_tokens, cache_read_tokens, output_tokens, total_tokens,
                        cost_input_usd, cost_cache_write_usd, cost_cache_read_usd, cost_output_usd,
                        total_cost_usd, cost_without_cache_usd, cache_savings_usd,
                        started_at, finished_at, duration_sec
                    ) VALUES (
                        :run_id, :case_id, :prospect_name, :carrier, :state, :source_channel, :status,
                        :workbook_generated, :employees_count, :dependents_count, :model,
                        :total_api_calls, :total_local_cache_hits,
                        :uncached_input_tokens, :cache_write_tokens, :cache_read_tokens, :output_tokens, :total_tokens,
                        :cost_input_usd, :cost_cache_write_usd, :cost_cache_read_usd, :cost_output_usd,
                        :total_cost_usd, :cost_without_cache_usd, :cache_savings_usd,
                        :started_at, :finished_at, :duration_sec
                    )
                    """,
                    summary,
                )
                if run.calls:
                    conn.executemany(
                        """
                        INSERT INTO api_calls (
                            run_id, timestamp, step_name, file_name, model, cache_status,
                            uncached_input_tokens, cache_write_tokens, cache_read_tokens, output_tokens,
                            latency_sec, cost_usd
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                run.run_id, c["timestamp"], c["step_name"], c["file_name"], c["model"],
                                c["cache_status"], c["uncached_input_tokens"], c["cache_write_tokens"],
                                c["cache_read_tokens"], c["output_tokens"], c["latency_sec"], c["cost_usd"],
                            )
                            for c in run.calls
                        ],
                    )
                conn.commit()
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception:
                    pass

        if rebuild_report:
            rebuild_master_usage_report(db_path=run.db_path, report_path=run.report_path)
    except Exception as exc:
        log.warning("usage_tracker persistence/report update skipped (non-fatal): %s", exc)

    return summary


def list_runs(limit: int = 200, db_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Return recent prospect runs sorted newest-first."""
    path = init_usage_db(db_path)
    with _DB_LOCK:
        with _connect(path) as conn:
            rows = conn.execute(
                "SELECT * FROM prospect_runs ORDER BY started_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return [dict(r) for r in rows]


def get_run_detail(run_id: str, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Return a single prospect run with its step-by-step `api_calls` breakdown."""
    path = init_usage_db(db_path)
    with _DB_LOCK:
        with _connect(path) as conn:
            row = conn.execute("SELECT * FROM prospect_runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            calls = conn.execute(
                "SELECT * FROM api_calls WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
    out = dict(row)
    out["calls"] = [dict(c) for c in calls]
    return out


def get_overall_totals(db_path: Optional[Path] = None) -> dict[str, Any]:
    """Return aggregate totals across all recorded prospect runs."""
    path = init_usage_db(db_path)
    with _DB_LOCK:
        with _connect(path) as conn:
            r = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_runs,
                    COUNT(DISTINCT prospect_name) AS unique_prospects,
                    COALESCE(SUM(total_api_calls), 0) AS total_api_calls,
                    COALESCE(SUM(total_local_cache_hits), 0) AS total_local_cache_hits,
                    COALESCE(SUM(uncached_input_tokens), 0) AS uncached_input_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    ROUND(COALESCE(SUM(total_cost_usd), 0.0), 4) AS total_cost_usd,
                    ROUND(COALESCE(SUM(cost_without_cache_usd), 0.0), 4) AS cost_without_cache_usd,
                    ROUND(COALESCE(SUM(cache_savings_usd), 0.0), 4) AS cache_savings_usd
                FROM prospect_runs
                """
            ).fetchone()
    d = dict(r) if r else {}
    total_runs = d.get("total_runs", 0) or 0
    d["avg_cost_per_run_usd"] = round((d.get("total_cost_usd", 0.0) or 0.0) / total_runs, 4) if total_runs else 0.0
    p_in, p_cw, p_cr, p_out = get_model_rates_per_m()
    d["active_model"] = os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
    d["active_rates_per_m"] = {
        "input": p_in,
        "cache_write": p_cw,
        "cache_read": p_cr,
        "output": p_out,
    }
    return d


def rebuild_master_usage_report(
    db_path: Optional[Path] = None,
    report_path: Optional[Path] = None,
) -> Path:
    """Atomically rebuild the SINGLE living Excel report (`Prospect_API_Usage_Report.xlsx`) from SQLite.

    Never creates duplicate timestamped report files — always updates the same file in place.
    """
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    db_p = init_usage_db(db_path)
    out_p = _get_report_path(report_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    with _REPORT_LOCK:
        totals = get_overall_totals(db_p)
        runs = list_runs(limit=10000, db_path=db_p)
        with _DB_LOCK:
            with _connect(db_p) as conn:
                all_calls = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT c.run_id, r.prospect_name, c.timestamp, c.step_name, c.file_name,
                               c.model, c.cache_status, c.uncached_input_tokens, c.cache_write_tokens,
                               c.cache_read_tokens, c.output_tokens, c.latency_sec, c.cost_usd
                        FROM api_calls c
                        LEFT JOIN prospect_runs r ON r.run_id = c.run_id
                        ORDER BY c.id DESC
                        LIMIT 25000
                        """
                    ).fetchall()
                ]

        wb = openpyxl.Workbook()
        hdr_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        sub_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
        tot_fill = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
        hdr_font = Font(bold=True, color="FFFFFF", size=11)
        bold_font = Font(bold=True, size=11)
        title_font = Font(bold=True, size=14, color="1F4E78")

        # --- Sheet 1: Overview ---
        ws1 = wb.active
        ws1.title = "Overview"
        ws1["A1"] = "Benefits UW — Master Prospect API Usage & Cost Report"
        ws1["A1"].font = title_font
        ws1["A2"] = f"Last Updated (UTC): {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}"

        overview_rows = [
            ("Metric", "Value"),
            ("Total Prospect Runs Recorded", totals.get("total_runs", 0)),
            ("Unique Prospects Processed", totals.get("unique_prospects", 0)),
            ("Total Live Anthropic API Calls", totals.get("total_api_calls", 0)),
            ("Total Local Cache Hits ($0)", totals.get("total_local_cache_hits", 0)),
            ("Uncached Input Tokens", totals.get("uncached_input_tokens", 0)),
            ("Cache Write Tokens", totals.get("cache_write_tokens", 0)),
            ("Cache Read Tokens (90% off)", totals.get("cache_read_tokens", 0)),
            ("Output Tokens", totals.get("output_tokens", 0)),
            ("Total Tokens Processed", totals.get("total_tokens", 0)),
            ("Total Final Cost (USD)", totals.get("total_cost_usd", 0.0)),
            ("Estimated Cost Without Caching (USD)", totals.get("cost_without_cache_usd", 0.0)),
            ("Total Cache Savings (USD)", totals.get("cache_savings_usd", 0.0)),
            ("Average Cost per Prospect Run (USD)", totals.get("avg_cost_per_run_usd", 0.0)),
        ]
        for r_idx, (k, v) in enumerate(overview_rows, start=4):
            c1, c2 = ws1.cell(r_idx, 1, k), ws1.cell(r_idx, 2, v)
            if r_idx == 4:
                c1.fill = hdr_fill; c2.fill = hdr_fill
                c1.font = hdr_font; c2.font = hdr_font
            elif "Total Final Cost" in k:
                c1.fill = tot_fill; c2.fill = tot_fill
                c1.font = bold_font; c2.font = bold_font
            if "USD" in k and r_idx > 4:
                c2.number_format = "$#,##0.0000"
            elif isinstance(v, int) and r_idx > 4:
                c2.number_format = "#,##0"

        rates = totals.get("active_rates_per_m", {})
        ws1.cell(20, 1, f"Active Model Pricing ({totals.get('active_model', 'claude-opus-5-5')})").font = bold_font
        ws1.cell(20, 1).fill = sub_fill
        ws1.cell(20, 2, "USD per 1M Tokens").font = bold_font
        ws1.cell(20, 2).fill = sub_fill
        for idx_r, (lbl, rv) in enumerate([
            ("Uncached Input", rates.get("input", 5.0)),
            ("Anthropic Cache Write (1.25x)", rates.get("cache_write", 6.25)),
            ("Anthropic Cache Read (0.10x)", rates.get("cache_read", 0.50)),
            ("Output", rates.get("output", 25.0)),
        ], start=21):
            ws1.cell(idx_r, 1, lbl)
            cv = ws1.cell(idx_r, 2, rv)
            cv.number_format = "$#,##0.00"
        ws1.column_dimensions["A"].width = 40
        ws1.column_dimensions["B"].width = 22

        # --- Sheet 2: Prospect Runs ---
        ws2 = wb.create_sheet("Prospect Runs")
        run_headers = [
            "Run Date (UTC)", "Prospect Name", "Carrier", "State", "Channel", "Status",
            "Excel Delivered", "Employees", "Dependents", "Model",
            "API Calls", "Local Cache Hits", "Uncached Input", "Cache Write",
            "Cache Read", "Output Tokens", "Total Tokens",
            "Final Cost ($)", "Saved via Cache ($)", "Duration (s)", "Run ID",
        ]
        ws2.append(run_headers)
        for col_i in range(1, len(run_headers) + 1):
            cell = ws2.cell(1, col_i)
            cell.fill = hdr_fill
            cell.font = hdr_font
            cell.alignment = Alignment(horizontal="center")

        for r in runs:
            ws2.append([
                r.get("started_at", ""),
                r.get("prospect_name", ""),
                r.get("carrier", ""),
                r.get("state", ""),
                r.get("source_channel", ""),
                r.get("status", ""),
                "Yes" if r.get("workbook_generated") else "No",
                r.get("employees_count", 0),
                r.get("dependents_count", 0),
                r.get("model", ""),
                r.get("total_api_calls", 0),
                r.get("total_local_cache_hits", 0),
                r.get("uncached_input_tokens", 0),
                r.get("cache_write_tokens", 0),
                r.get("cache_read_tokens", 0),
                r.get("output_tokens", 0),
                r.get("total_tokens", 0),
                r.get("total_cost_usd", 0.0),
                r.get("cache_savings_usd", 0.0),
                r.get("duration_sec", 0.0),
                r.get("run_id", ""),
            ])

        # Grand Total row
        tot_row_idx = len(runs) + 2
        ws2.append([
            "GRAND TOTAL", f"{totals.get('total_runs', 0)} runs ({totals.get('unique_prospects', 0)} prospects)",
            "", "", "", "", "", "", "", "",
            totals.get("total_api_calls", 0),
            totals.get("total_local_cache_hits", 0),
            totals.get("uncached_input_tokens", 0),
            totals.get("cache_write_tokens", 0),
            totals.get("cache_read_tokens", 0),
            totals.get("output_tokens", 0),
            totals.get("total_tokens", 0),
            totals.get("total_cost_usd", 0.0),
            totals.get("cache_savings_usd", 0.0),
            "", "",
        ])
        for col_i in range(1, len(run_headers) + 1):
            c = ws2.cell(tot_row_idx, col_i)
            c.fill = tot_fill
            c.font = bold_font
        for row_i in range(2, tot_row_idx + 1):
            for col_i in (11, 12, 13, 14, 15, 16, 17):
                ws2.cell(row_i, col_i).number_format = "#,##0"
            for col_i in (18, 19):
                ws2.cell(row_i, col_i).number_format = "$#,##0.0000"
            ws2.cell(row_i, 20).number_format = "0.0"
        ws2.freeze_panes = "A2"
        ws2.auto_filter.ref = f"A1:{get_column_letter(len(run_headers))}{max(2, len(runs) + 1)}"
        for col_i, w in enumerate([20, 34, 13, 8, 11, 12, 14, 10, 11, 18, 10, 14, 14, 14, 14, 14, 14, 14, 16, 12, 26], start=1):
            ws2.column_dimensions[get_column_letter(col_i)].width = w

        # --- Sheet 3: API Call Breakdown ---
        ws3 = wb.create_sheet("API Call Breakdown")
        call_headers = [
            "Timestamp (UTC)", "Prospect Name", "Step Name", "File Name", "Model",
            "Cache Status", "Uncached Input", "Cache Write", "Cache Read",
            "Output Tokens", "Latency (s)", "Call Cost ($)", "Run ID",
        ]
        ws3.append(call_headers)
        for col_i in range(1, len(call_headers) + 1):
            cell = ws3.cell(1, col_i)
            cell.fill = hdr_fill
            cell.font = hdr_font
            cell.alignment = Alignment(horizontal="center")

        for c in all_calls:
            ws3.append([
                c.get("timestamp", ""),
                c.get("prospect_name", ""),
                c.get("step_name", ""),
                c.get("file_name", ""),
                c.get("model", ""),
                c.get("cache_status", ""),
                c.get("uncached_input_tokens", 0),
                c.get("cache_write_tokens", 0),
                c.get("cache_read_tokens", 0),
                c.get("output_tokens", 0),
                c.get("latency_sec", 0.0),
                c.get("cost_usd", 0.0),
                c.get("run_id", ""),
            ])
        for row_i in range(2, len(all_calls) + 2):
            for col_i in (7, 8, 9, 10):
                ws3.cell(row_i, col_i).number_format = "#,##0"
            ws3.cell(row_i, 11).number_format = "0.00"
            ws3.cell(row_i, 12).number_format = "$#,##0.0000"
        ws3.freeze_panes = "A2"
        ws3.auto_filter.ref = f"A1:{get_column_letter(len(call_headers))}{max(2, len(all_calls) + 1)}"
        for col_i, w in enumerate([20, 32, 26, 28, 18, 16, 14, 14, 14, 14, 11, 14, 26], start=1):
            ws3.column_dimensions[get_column_letter(col_i)].width = w

        # Atomic write so we maintain strictly ONE single report file (never duplicates)
        tmp_p = out_p.with_name(f".{out_p.stem}_{uuid.uuid4().hex[:6]}.tmp.xlsx")
        try:
            wb.save(str(tmp_p))
            os.replace(str(tmp_p), str(out_p))
        except PermissionError:
            # File may be open in Excel on Windows; clean up temp and log non-fatal warning
            tmp_p.unlink(missing_ok=True)
            log.warning(
                "Could not overwrite %s (currently open in Excel). DB is up to date; close Excel and next run/download will refresh it.",
                out_p.name,
            )
        except Exception:
            tmp_p.unlink(missing_ok=True)
            raise
    return out_p


def build_master_usage_report_bytes(db_path: Optional[Path] = None) -> bytes:
    """Build and return the latest master usage report `.xlsx` bytes directly from SQLite.

    Also refreshes `Prospect_API_Usage_Report.xlsx` on disk when not locked by Excel, while
    guaranteeing Web UI downloads ALWAYS receive the 100% latest data even if Excel has the file open.
    """
    import io
    import tempfile

    # Best-effort refresh of the single file on disk
    try:
        rebuild_master_usage_report(db_path=db_path)
    except Exception:
        pass

    # Build a fresh temp copy to guarantee latest bytes even if on-disk file is locked by Excel
    with tempfile.TemporaryDirectory(prefix="usage_dl_") as td:
        fresh_p = Path(td) / "Prospect_API_Usage_Report.xlsx"
        rebuild_master_usage_report(db_path=db_path, report_path=fresh_p)
        return fresh_p.read_bytes()
