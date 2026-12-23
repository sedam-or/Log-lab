#!/usr/bin/env python3
"""Ukur SLI/SLO Monitor LogLab (Modul 14).

Uji beban ke POST /api/v1/events, tulis CSV per request dan JSON ringkasan.
Exit code 0 bila SLO lulus, 1 bila gagal. SLI-M3 (siklus analisis) dibaca dari journal
service; bila tidak terbaca, SLI-M3 dicatat tidak terukur (bukan lulus palsu).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from loglab.peer_sim import (_load_or_init_stream, _resolve_token_and_key, _save_stream, _send_json,
                             build_event, pseudonym, utc_now, validate_receipt)

SLO_M1_MIN = 0.99
SLO_M2_MAX_MS = 1000.0
SLO_M3_MAX_MS = 5000.0
CYCLE_RE = re.compile(r"analysis_cycle duration_ms=([0-9.]+)")
CSV_FIELDS = ("index", "http_status", "latency_ms", "ok")


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))]


def evaluate_slo(success_rate: float, p95_ms: float, cycle_p95_ms: float | None = None) -> dict:
    m1 = success_rate >= SLO_M1_MIN
    m2 = p95_ms <= SLO_M2_MAX_MS
    m3 = None if cycle_p95_ms is None else cycle_p95_ms <= SLO_M3_MAX_MS
    return {"SLI-M1": {"value": success_rate, "limit": ">= 0.99", "pass": m1},
            "SLI-M2": {"value": p95_ms, "limit": "<= 1000.0 ms", "pass": m2},
            "SLI-M3": {"value": cycle_p95_ms, "limit": "<= 5000.0 ms", "pass": m3},
            "overall_pass": bool(m1 and m2 and m3 is not False)}


def parse_cycle_durations(text: str) -> list[float]:
    return [float(x) for x in CYCLE_RE.findall(text)]


def read_cycle_durations(since: str) -> list[float] | None:
    """duration_ms siklus analisis dari journal sejak `since`; coba tanpa sudo, lalu sudo -n."""
    cmd = ["journalctl", "-u", "loglab-monitor.service", "--since", since, "--no-pager", "-o", "cat"]
    for prefix in ([], ["sudo", "-n"]):
        try:
            out = subprocess.run(prefix + cmd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        values = parse_cycle_durations(out.stdout)
        if out.returncode == 0 and values:
            return values
    return None


def db_counts(db_path: Path) -> dict:
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return {"snapshots": db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
                    "analysis_results": db.execute("SELECT COUNT(*) FROM analysis_results").fetchone()[0]}
        finally:
            db.close()
    except (sqlite3.Error, OSError) as exc:
        return {"error": type(exc).__name__}


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    succeeded = sum(r["ok"] for r in rows)
    lat = sorted(r["latency_ms"] for r in rows if r["http_status"] > 0)
    return {"total": total, "succeeded": succeeded, "failed": total - succeeded,
            "success_rate": succeeded / total if total else 0.0,
            "p50_ms": round(lat[len(lat) // 2], 2) if lat else 0.0,
            "p95_ms": round(p95(lat), 2), "max_ms": round(max(lat), 2) if lat else 0.0}


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def write_json(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def run_load(client: httpx.Client, token: str, key: bytes, source_id: str, count: int, rps: float,
             state_file: Path | None) -> list[dict]:
    """Kirim `count` event pada `rps`; kembalikan satu baris per request (CSV)."""
    stream_id, sequence = _load_or_init_stream(state_file)
    client_token = pseudonym(key, "client", "slo-load")
    interval = 1.0 / rps if rps > 0 else 0.0
    t_start = time.monotonic()
    rows: list[dict] = []
    for idx in range(count):
        if interval > 0 and idx > 0:
            wait = t_start + idx * interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        is_fail = idx % 5 == 0
        event = build_event(
            source_id=source_id, stream_id=stream_id, sequence=sequence, occurred_at=utc_now(),
            event_type="login.failure" if is_fail else "login.success",
            account_token=pseudonym(key, "account", f"load-user-{(idx % 6) + 1:02d}"), client_token=client_token,
            reason_code="INVALID_CREDENTIALS" if is_fail else "SUCCESS")
        code, ok, t0 = 0, False, time.monotonic()
        ms = 0.0
        try:
            code, body, ms = _send_json(client, "/api/v1/events", event, token)
            if code == 200:
                validate_receipt(body, event)
                ok = True
        except (httpx.HTTPError, ValueError):
            ok = False
            if code == 0:
                ms = (time.monotonic() - t0) * 1000.0
        rows.append({"index": idx, "http_status": code, "latency_ms": round(ms, 2), "ok": int(ok)})
        sequence += 1
    committed = sequence - 1
    _send_json(client, "/api/v1/source-status", {
        "source_id": source_id, "stream_id": stream_id, "committed_sequence": committed,
        "acknowledged_sequence": committed, "pending_count": 0, "held_count": 0, "rejected_count": 0,
        "offered_count": committed, "accepted_local_count": committed, "source_time": utc_now()}, token)
    _save_stream(state_file, stream_id, sequence)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ukur SLI/SLO Monitor LogLab (Modul 14).")
    parser.add_argument("--monitor-url", required=True)
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--token")
    parser.add_argument("--db", type=Path, help="DB Monitor (hanya baca) untuk hitungan snapshot")
    parser.add_argument("--count", type=int, default=300)
    parser.add_argument("--rps", type=float, default=5.0)
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--settle-seconds", type=float, default=6.0, help="tunggu siklus analisis sebelum baca journal")
    parser.add_argument("--csv-out", type=Path, required=True)
    parser.add_argument("--json-out", type=Path, required=True)
    args = parser.parse_args(argv)
    token, key, source_id = _resolve_token_and_key(args, need_pseudo=True)
    before = db_counts(args.db) if args.db else None
    since = (datetime.now() - timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S")
    with httpx.Client(base_url=args.monitor_url, verify=str(args.ca), timeout=5.0) as client:
        rows = run_load(client, token, key, source_id, args.count, args.rps, args.state_file)
    time.sleep(args.settle_seconds)
    durations = read_cycle_durations(since)
    cycle_p95 = round(p95(durations), 2) if durations else None
    summary = summarize(rows)
    report = {"monitor_url": args.monitor_url, "count": args.count, "rps": args.rps, "journal_since": since,
              "summary": summary,
              "analysis_cycle": {"samples": len(durations or []), "p95_ms": cycle_p95,
                                 "max_ms": round(max(durations), 2) if durations else None},
              "db": {"before": before, "after": db_counts(args.db) if args.db else None},
              "evaluation": evaluate_slo(summary["success_rate"], summary["p95_ms"], cycle_p95)}
    write_csv(args.csv_out, rows)
    write_json(args.json_out, report)
    print(json.dumps(report, indent=2))
    return 0 if report["evaluation"]["overall_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
