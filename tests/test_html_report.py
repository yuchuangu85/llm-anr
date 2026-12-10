from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from anr_evidence import render_analysis_report_html
from tests.helpers import load_fixture

ROOT = Path(__file__).resolve().parent.parent


class HtmlReportTests(unittest.TestCase):
    def test_html_report_is_standalone_polished_and_copyable(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-m", "anr_evidence", "--report", "tests/fixtures/nfw_01.json"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        report = completed.stdout
        self.assertTrue(report.startswith("<!doctype html>"))
        self.assertIn("ANR analysis report", report)
        self.assertIn("Evidence timeline", report)
        self.assertIn("data-copy=", report)
        self.assertIn("navigator.clipboard", report)
        self.assertIn("finalJudgment=false", report)

    def test_html_escapes_untrusted_report_text(self) -> None:
        from anr_evidence.pipeline import run_until
        package = run_until(load_fixture("nfw_01.json"), 7)
        package["metadata"]["packageId"] = '<script>alert("x")</script>'
        report = render_analysis_report_html(package)
        self.assertNotIn('<script>alert("x")</script>', report)
        self.assertIn("&lt;script&gt;", report)

    def test_markdown_remains_explicit_legacy_format(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-m", "anr_evidence", "--report", "--report-format", "markdown", "tests/fixtures/nfw_01.json"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        self.assertTrue(completed.stdout.startswith("# ANR 辅助分析报告草稿"))


if __name__ == "__main__":
    unittest.main()
