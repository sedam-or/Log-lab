"""Tes scripts/measure_monitor_slo.py (Modul 14)."""
from pathlib import Path
from unittest import mock
import contextlib
import csv
import importlib.util
import io
import json
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "measure_monitor_slo.py"


def load_script():
    spec = importlib.util.spec_from_file_location("measure_monitor_slo", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


slo = load_script()


def make_rows(ok, total=100):
    rows = [{"index": i, "http_status": 200, "latency_ms": 50.0, "ok": 1} for i in range(ok)]
    rows += [{"index": i, "http_status": 503, "latency_ms": 60.0, "ok": 0} for i in range(ok, total)]
    return rows


class ThresholdTests(unittest.TestCase):
    def test_boundaries_pass(self):
        ev = slo.evaluate_slo(0.99, 1000.0, 5000.0)
        self.assertTrue(ev["SLI-M1"]["pass"] and ev["SLI-M2"]["pass"] and ev["SLI-M3"]["pass"])
        self.assertTrue(ev["overall_pass"])

    def test_just_beyond_each_threshold_fails(self):
        self.assertFalse(slo.evaluate_slo(0.9899, 100.0, 100.0)["SLI-M1"]["pass"])
        self.assertFalse(slo.evaluate_slo(1.0, 1000.01, 100.0)["SLI-M2"]["pass"])
        ev = slo.evaluate_slo(1.0, 10.0, 5000.01)
        self.assertFalse(ev["SLI-M3"]["pass"])
        self.assertFalse(ev["overall_pass"])

    def test_unmeasured_cycle_is_neither_pass_nor_fail(self):
        ev = slo.evaluate_slo(1.0, 10.0, None)
        self.assertIsNone(ev["SLI-M3"]["pass"])
        self.assertTrue(ev["overall_pass"])


class HelperTests(unittest.TestCase):
    def test_p95_uses_ceiling_index(self):
        self.assertEqual(slo.p95([float(i) for i in range(1, 101)]), 95.0)
        self.assertEqual(slo.p95([7.0]), 7.0)
        self.assertEqual(slo.p95([]), 0.0)

    def test_parse_cycle_durations(self):
        text = ("INFO loglab.monitor analysis_cycle duration_ms=48.21 sealed=1 rules=1 ml=1\n"
                "noise\n"
                "INFO loglab.monitor analysis_cycle duration_ms=677.81 sealed=0 rules=0 ml=116\n")
        self.assertEqual(slo.parse_cycle_durations(text), [48.21, 677.81])
        self.assertEqual(slo.parse_cycle_durations(""), [])

    def test_summarize_ignores_unanswered_requests_for_latency(self):
        rows = [{"index": 0, "http_status": 200, "latency_ms": 50.0, "ok": 1},
                {"index": 1, "http_status": 200, "latency_ms": 70.0, "ok": 1},
                {"index": 2, "http_status": 0, "latency_ms": 5000.0, "ok": 0}]
        summary = slo.summarize(rows)
        self.assertEqual((summary["total"], summary["succeeded"], summary["failed"]), (3, 2, 1))
        self.assertAlmostEqual(summary["success_rate"], 2 / 3)
        self.assertEqual(summary["max_ms"], 70.0)


class OutputTests(unittest.TestCase):
    def test_csv_and_json_files_are_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path, json_path = Path(tmp) / "sub" / "a.csv", Path(tmp) / "sub" / "a.json"
            slo.write_csv(csv_path, make_rows(3, 5))
            slo.write_json(json_path, {"k": 1})
            with csv_path.open(encoding="utf-8") as fh:
                lines = list(csv.reader(fh))
            self.assertEqual(lines[0], ["index", "http_status", "latency_ms", "ok"])
            self.assertEqual(len(lines), 6)
            self.assertEqual(json.loads(json_path.read_text()), {"k": 1})


class MainTests(unittest.TestCase):
    def run_main(self, rows, durations):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            argv = ["--monitor-url", "https://x", "--ca", str(tmp / "ca.crt"), "--count", "100",
                    "--csv-out", str(tmp / "o.csv"), "--json-out", str(tmp / "o.json"), "--settle-seconds", "0"]
            with mock.patch.object(slo, "_resolve_token_and_key", return_value=("t", b"k", "login-lab-a")), \
                    mock.patch.object(slo, "run_load", return_value=rows), \
                    mock.patch.object(slo, "read_cycle_durations", return_value=durations), \
                    mock.patch.object(slo.httpx, "Client"), contextlib.redirect_stdout(io.StringIO()):
                code = slo.main(argv)
            report = json.loads((tmp / "o.json").read_text())
            return code, report, (tmp / "o.csv").read_text()

    def test_passing_run_exits_zero(self):
        code, report, csv_text = self.run_main(make_rows(100), [10.0, 20.0])
        self.assertEqual(code, 0)
        self.assertTrue(report["evaluation"]["overall_pass"])
        self.assertEqual(report["analysis_cycle"]["samples"], 2)
        self.assertEqual(report["analysis_cycle"]["p95_ms"], 20.0)
        self.assertEqual(len(csv_text.strip().splitlines()), 101)

    def test_low_success_rate_exits_one(self):
        code, report, _ = self.run_main(make_rows(97), [10.0])
        self.assertEqual(code, 1)
        self.assertFalse(report["evaluation"]["SLI-M1"]["pass"])

    def test_slow_analysis_cycle_exits_one(self):
        code, report, _ = self.run_main(make_rows(100), [6000.0])
        self.assertEqual(code, 1)
        self.assertFalse(report["evaluation"]["SLI-M3"]["pass"])

    def test_unreadable_journal_is_unmeasured_not_failed(self):
        code, report, _ = self.run_main(make_rows(100), None)
        self.assertEqual(code, 0)
        self.assertIsNone(report["evaluation"]["SLI-M3"]["pass"])
        self.assertEqual(report["analysis_cycle"]["samples"], 0)
