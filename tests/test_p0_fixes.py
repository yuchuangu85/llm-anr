"""Regression tests for P0 fixes:
1. Classification -> prompt -> reconstruction -> acceptance loop without deadlock.
2. Stale anr_report.html cleanup on failed re-finalize & --report format consistency.
3. Monolithic AOSP dumpstate bugreport splitting & binary/size loader guards.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from anr_evidence import (
    AiContextOptions,
    build_ai_context,
    build_ai_context_artifacts,
    extract_evidence_package,
    finalize_workspace_reports,
    infer_anr_type,
    load_package_from_archive,
    load_package_from_path,
    parse_anrmanager_block,
)
from anr_evidence.anrmanager_parser import classify_anr_reason
from anr_evidence.loaders.dumpstate import read_entry_stream_safely
from tests.test_acceptance import fill_workspace

ROOT = Path(__file__).resolve().parent.parent


def _noisy_wrapped_no_focus_package() -> dict:
    return {
        "package_id": "REAL-NFW-01",
        "sources": {
            "event_log": {
                "path": "events.log",
                "content": "\n".join([
                    "05-03 10:00:48.416  1425  2212 I input_focus: [Focus leaving a63d32b com.tcl.android.launcher,reason=NO_WINDOW]",
                    "05-03 10:00:57.460  1425 29700 I am_anr  : [0,2724,com.tcl.android.launcher,684211781,Input dispatching timed out (Application does not have a focused window).]",
                ]),
            },
            "logcat": {
                "path": "logcat.txt",
                "content": "\n".join([
                    "05-03 10:00:45.000  1425  1500 I SystemServiceManager: Starting foreground service monitor",
                    "05-03 10:00:46.000  1425  1500 I Watchdog: Watchdog timeout check healthy",
                    "05-03 10:00:47.000  1425  1500 I ActivityManager: ContentProvider not responding check skipped",
                    "05-03 10:00:49.401  1425  2212 I InputDispatcher: Waiting because no window has focus but ActivityRecord{launcher} may eventually add a window. Will wait for 8000ms",
                    "05-03 10:00:57.410  1425  2212 W WindowManager: ANR in ActivityRecord{launcher}. Reason: Input dispatching timed out (Application does not have a focused window).",
                    "05-03 10:00:57.484  1425 29700 I AnrManager: dumpAnrDebugInfo begin: AnrDumpRecord{ Input dispatching timed out (Application does not have a focused window). ProcessRecord{d213217 2724:com.tcl.android.launcher/u0a85} }",
                    "05-03 10:00:57.692  1425 29700 I AnrManager: dumpAnrDebugInfo end: AnrDumpRecord{ Input dispatching timed out (Application does not have a focused window). ProcessRecord{d213217 2724:com.tcl.android.launcher/u0a85} }",
                ]),
            },
            "trace": {
                "path": "traces.txt",
                "content": "\n".join([
                    "----- pid 2724 at 2026-05-03 10:00:57.424937608+0800 -----",
                    "Cmd line: com.tcl.android.launcher",
                    '"main" prio=5 tid=1 Native',
                    "  | sysTid=2724 nice=-10 cgrp=top-app",
                    "  | state=S schedstat=( 3671714811016 544466324867 11782622 ) utm=271671 stm=95500 core=5 HZ=100",
                    "  native: #00 pc 000dfcc8  /apex/com.android.runtime/lib64/bionic/libc.so (__epoll_pwait+8)",
                    "  at android.os.MessageQueue.nativePollOnce(Native method)",
                ]),
            },
        },
    }


def _monolithic_dumpstate_text() -> str:
    return "\n".join([
        "========================================================",
        "== dumpstate: 2026-05-03 10:01:00",
        "========================================================",
        "Build: google/pixel/pixel:16/BP2A/123456:user/release-keys",
        "------ DUMPSYS PACKAGE (dumpsys package) ------",
        "Package [com.irrelevant.app] giant unrelated section",
        "------ 0.100s was the duration of 'DUMPSYS PACKAGE' ------",
        "------ SYSTEM LOG (logcat -v threadtime) ------",
        "05-03 10:00:49.401  1425  2212 I InputDispatcher: Waiting because no window has focus. Will wait for 8000ms",
        "05-03 10:00:57.410  1425  2212 W WindowManager: ANR in com.demo. Reason: Input dispatching timed out (Application does not have a focused window).",
        "------ 0.250s was the duration of 'SYSTEM LOG' ------",
        "------ EVENT LOG (logcat -b events -v threadtime) ------",
        "05-03 10:00:57.460  1425 29700 I am_anr  : [0,2724,com.demo,1,Input dispatching timed out (Application does not have a focused window).]",
        "------ 0.050s was the duration of 'EVENT LOG' ------",
        "------ KERNEL LOG (dmesg) ------",
        "05-03 10:00:56.000 <6> binder: transaction backlog",
        "------ 0.020s was the duration of 'KERNEL LOG' ------",
        "------ VM TRACES AT LAST ANR (/data/anr/anr_2026-05-03-10-00-57) ------",
        "----- pid 2724 at 2026-05-03 10:00:57.424+0800 -----",
        "Cmd line: com.demo",
        '"main" prio=5 tid=1 Native',
        "  | sysTid=2724",
        "  | state=S schedstat=( 10000000 10000000 10 ) utm=1 stm=0 core=0 HZ=100",
        "  at android.os.MessageQueue.nativePollOnce(Native method)",
        "------ 0.080s was the duration of 'VM TRACES AT LAST ANR' ------",
        "DUMP OF SERVICE meminfo:",
        "Applications Memory Usage (in Kilobytes):",
        "Uptime: 10000 Realtime: 10000",
        "Total PSS by OOM adjustment:",
        "  12345K: com.demo (pid 2724)",
    ])


class P0ClassificationAndAcceptanceTests(unittest.TestCase):
    def test_wrapped_no_focus_window_reason_classifies_as_no_focus_window(self) -> None:
        reason = "Input dispatching timed out (Application does not have a focused window)."
        self.assertEqual(classify_anr_reason(reason), "no_focus_window")
        summary = parse_anrmanager_block([
            f"05-03 10:00:57.692  1425 29700 I AnrManager: Reason: {reason}",
        ])
        hint = next(h for h in summary["derivedHints"] if h["id"] == "ANR_REASON_CLASSIFIED")
        self.assertEqual(hint["anrType"], "no_focus_window")
        self.assertEqual(hint["triggerType"], "no_focus_window")

    def test_noisy_bugreport_with_wrapped_no_focus_window_does_not_collapse_to_unknown(self) -> None:
        pkg = _noisy_wrapped_no_focus_package()
        self.assertEqual(infer_anr_type(pkg), "no_focus_window")
        extracted = extract_evidence_package(pkg)
        self.assertEqual(extracted["classification"]["detectedType"], "no_focus_window")
        self.assertEqual(extracted["classification"]["fallbackMode"], "none")

        ctx = build_ai_context(pkg, AiContextOptions())
        self.assertEqual(ctx.strategy["anrType"], "no_focus_window")
        self.assertEqual(ctx.groups[0]["strategy"]["anrType"], "no_focus_window")
        self.assertEqual(ctx.groups[0]["reconstruction"]["anrType"], "no_focus_window")
        # Prompt no longer gives invalid hint:/logcat: evidence examples
        self.assertNotIn("hint:DEADLOCK_CYCLE", ctx.ai_prompt_markdown)
        self.assertNotIn("logcat:Slow binder transaction", ctx.ai_prompt_markdown)
        # Real-world cumulative schedstat on state=S must NOT fire NATIVE_POLL_BUT_BUSY
        trace_hint_ids = [h["id"] for h in ctx.groups[0]["trace"]["traceHints"]]
        self.assertNotIn("NATIVE_POLL_BUT_BUSY", trace_hint_ids)
        self.assertIn("NATIVE_POLL_AMBIGUOUS", trace_hint_ids)

    def test_mixed_multi_anr_assigns_per_group_strategy_and_reconstruction_type(self) -> None:
        pkg = {
            "package_id": "MIXED-MULTI",
            "sources": {
                "event_log": {
                    "path": "events.log",
                    "content": "\n".join([
                        "05-03 10:00:05.000  1425  2000 I am_anr  : [0,100,com.app.one,1,Input dispatching timed out (Application does not have a focused window).]",
                        "05-03 10:05:05.000  1425  2000 I am_anr  : [0,200,com.app.two,1,Broadcast of Intent { act=com.app.two.SYNC }]",
                    ]),
                },
                "logcat": {
                    "path": "logcat.txt",
                    "content": "\n".join([
                        "05-03 10:00:05.010  1425  2000 W WindowManager: ANR in com.app.one",
                        "05-03 10:05:05.010  1425  2000 W ActivityManager: ANR in com.app.two",
                    ]),
                },
                "trace": {
                    "path": "traces.txt",
                    "content": "05-03 10:00:05.020 ----- pid 100 -----\nCmd line: com.app.one\n\"main\" prio=5 tid=1 Native\n",
                },
            },
        }
        ctx = build_ai_context(pkg, AiContextOptions())
        self.assertEqual(len(ctx.groups), 2)
        self.assertEqual(ctx.groups[0]["strategy"]["anrType"], "no_focus_window")
        self.assertEqual(ctx.groups[0]["reconstruction"]["anrType"], "no_focus_window")
        self.assertEqual(ctx.groups[1]["strategy"]["anrType"], "broadcast_timeout")
        self.assertEqual(ctx.groups[1]["reconstruction"]["anrType"], "broadcast_timeout")

    def test_noisy_no_focus_workspace_passes_finalize_without_explicit_anr_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "anr_ai_context"
            summary = build_ai_context_artifacts(_noisy_wrapped_no_focus_package(), AiContextOptions(out_dir=root))
            group = summary["groups"][0]
            self.assertEqual(group["strategy"]["anrType"], "no_focus_window")
            fill_workspace(group)
            result = finalize_workspace_reports(root)
            self.assertTrue(result["finalized"], result)
            self.assertIn("reportHtml", result["groups"][0]["artifactPaths"])
            self.assertTrue(Path(result["groups"][0]["artifactPaths"]["reportHtml"]).is_file())

    def test_failed_refinalize_removes_stale_report_html_from_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "anr_ai_context"
            summary = build_ai_context_artifacts(_noisy_wrapped_no_focus_package(), AiContextOptions(out_dir=root))
            group = summary["groups"][0]
            fill_workspace(group)
            first = finalize_workspace_reports(root)
            self.assertTrue(first["finalized"], first)
            html_path = Path(first["groups"][0]["artifactPaths"]["reportHtml"])
            self.assertTrue(html_path.exists())

            # Introduce a hard blocker (missing required section heading) and re-finalize
            analysis_path = Path(group["artifactPaths"]["analysis"])
            analysis_path.write_text(
                analysis_path.read_text(encoding="utf-8").replace("## 时间线\n", "```text\n## 时间线\n```\n", 1),
                encoding="utf-8",
            )
            second = finalize_workspace_reports(root)
            self.assertFalse(second["finalized"])
            self.assertNotIn("reportHtml", second["groups"][0]["artifactPaths"])
            self.assertFalse(html_path.exists(), "stale anr_report.html should be removed after failed re-finalize")

    def test_cli_markdown_report_preserves_timeline_and_findings_like_html(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-m", "anr_evidence", "--report", "--report-format", "markdown", "tests/fixtures/nfw_01.json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("## 9. 证据时间线", completed.stdout)
        self.assertNotIn("- 无时间线记录", completed.stdout)
        self.assertIn("## 5. 关键发现（辅助分析）", completed.stdout)
        self.assertIn("## 7. 候选因果链草稿", completed.stdout)


class P0DumpstateAndBinaryGuardTests(unittest.TestCase):
    def test_archive_loader_splits_monolithic_dumpstate_and_skips_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = Path(tmpdir) / "bugreport-pixel.zip"
            with zipfile.ZipFile(archive_path, "w") as zf:
                zf.writestr("bugreport-pixel-2026-05-03.txt", _monolithic_dumpstate_text())
                zf.writestr("heap/launcher_heap.hprof", b"JAVA PROFILE 1.0.2\x00" + b"\x00" * 4096)
                zf.writestr("screenshots/screen.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                zf.writestr("misc/blob_without_ext", b"\x00\x01\x02\x03binarypayload")

            package = load_package_from_archive(archive_path)
            sources = package["sources"]
            self.assertIn("logcat", sources)
            self.assertIn("event_log", sources)
            self.assertIn("kernel_log", sources)
            self.assertIn("trace", sources)
            self.assertIn("meminfo", sources)
            self.assertNotIn("com.irrelevant.app", sources["logcat"]["content"])
            self.assertIn("Waiting because no window has focus", sources["logcat"]["content"])
            self.assertIn("am_anr", sources["event_log"]["content"])

            ctx = build_ai_context(package, AiContextOptions())
            self.assertEqual(ctx.strategy["anrType"], "no_focus_window")
            self.assertEqual(len(ctx.groups), 1)

    def test_standalone_dumpstate_txt_loads_via_load_package_from_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bugreport_txt = Path(tmpdir) / "bugreport-pixel-2026-05-03.txt"
            bugreport_txt.write_text(_monolithic_dumpstate_text(), encoding="utf-8")
            package = load_package_from_path(bugreport_txt)
            self.assertEqual(
                set(package["sources"].keys()),
                {"logcat", "event_log", "kernel_log", "trace", "meminfo"},
            )

    def test_oversized_non_dumpstate_text_is_skipped_safely(self) -> None:
        raw = io.BytesIO(b"05-03 10:00:00.000 I Tag: line\n" * 100)
        entries = read_entry_stream_safely(raw, "huge.txt", size_bytes=1024 * 1024, max_bytes=1024)
        self.assertEqual(entries, [])


if __name__ == "__main__":
    unittest.main()
