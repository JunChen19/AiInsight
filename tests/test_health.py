import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
import health


class HealthTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.summary = self.directory / "summary.md"
        for p in (patch.object(health.config, "DATA_DIR", self.directory),
                  patch.dict(os.environ, GITHUB_ACTIONS="true", GITHUB_STEP_SUMMARY=str(self.summary))):
            p.start()
            self.addCleanup(p.stop)

    def test_errors_redacted_and_reset_on_recovery(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertLogs("pipeline", "WARNING") as logs:
            for count in (1, 2):
                h = health.Health()
                h.report("Feed", [], "429 Client Error https://test/?token=secretvalue")
                h.finish()
                self.assertEqual(h.rows["Feed"]["consecutive_errors"], count)
                self.assertEqual(bool(h.rows["Feed"]["alerts"]), count == 2)
        self.assertIn("::warning::Feed HTTP 429", output.getvalue())
        for data in (h.path.read_text("utf-8"), self.summary.read_text("utf-8"),
                     output.getvalue(), str(logs.output)):
            self.assertNotIn("secretvalue", data)
        h = health.Health()
        h.report("Feed", [])
        self.assertEqual(h.rows["Feed"]["consecutive_errors"], 0)
        self.assertIsNone(h.rows["Feed"]["error"])

    @patch("health.log.warning")
    @patch("builtins.print")
    def test_stale_even_if_same_items_returned_and_stage_counts_accumulate(self, _print, _warn):
        for day in (1, 8, 9):
            with patch.object(health, "now_utc", return_value=f"2026-12-{day:02}T00:00:00Z"):
                h = health.Health()
            pub = 9 if day == 9 else 1
            items = [{"source_name": "Feed", "published": f"2026-12-{pub:02}T00:00:00Z"}]
            h.report("Feed", items)
            h.report("Empty", [])
            h.stage("送审", items)
            h.stage("送审", items)
            h.finish()
            self.assertEqual(bool(h.rows["Feed"]["alerts"]), day == 8)
            self.assertEqual(bool(h.rows["Empty"]["alerts"]), day >= 8)
            self.assertEqual(h.rows["Feed"]["stages"]["送审"], 2)
            self.assertEqual(h.rows["Empty"]["stages"]["送审"], 0)
        self.assertEqual(self.summary.read_text("utf-8").count("## 采集统计"), 3)
