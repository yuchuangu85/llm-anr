"""Regression tests for P1 enhancements:
1. Multi-process companion traces, fixed thread compaction priority, Android 15/16 Debug Store.
2. JUC/Coroutine/Native futex/SyncBarrier detection, AOSP ActivityManager fallback, 0ms CPU window.
3. Dumpsys (input/window/activity) and binder_logs extraction & summary rendering.
4. Monotonic dmesg calibration, multi-line continuations, cross-year rollover, entity boundaries,
   and PID/package-scoped cross-source fusion.
5. Non-input ANR typeDetails, Freezer signals, and cascade ANR group linkage.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import tempfile
import unittest
import zipfile

from anr_evidence import (
    AiContextOptions,
    build_ai_context,
    build_ai_context_artifacts,
    build_entity_map,
    finalize_workspace_reports,
    fuse_cross_source_evidence,
    load_package_from_archive,
    parse_anrmanager_block,
    preprocess_trace_content,
)
from anr_evidence.incident_scenario import build_incident_scenario
from anr_evidence.log_filter import (
    LogFilterSpec,
    extract_anrmanager_block,
    filter_timestamp_windows,
)
from anr_evidence.ai_context import _merge_analyses
from anr_evidence.trace_preprocessor import compact_trace_section, parse_debug_store
from tests.test_acceptance import fill_workspace, final_analysis, report_payload


class P1TraceAndConcurrencyTests(unittest.TestCase):
    def test_thread_compaction_prioritizes_blocked_and_render_threads_over_idle_poll(self) -> None:
        lines = [
            "----- pid 2724 at 2026-05-03 10:00:57.424+0800 -----",
            "Cmd line: com.demo",
            '"main" prio=5 tid=1 Native',
            "  | sysTid=2724",
            "  | state=S schedstat=( 1000 1000 10 )",
            "  at android.os.MessageQueue.nativePollOnce(Native method)",
            '"IdleHandler-1" prio=5 tid=10 Native',
            "  | sysTid=2730",
            "  at android.os.MessageQueue.nativePollOnce(Native method)",
            '"IdleHandler-2" prio=5 tid=11 Native',
            "  | sysTid=2731",
            "  at android.os.MessageQueue.nativePollOnce(Native method)",
            '"IdleHandler-3" prio=5 tid=12 Native',
            "  | sysTid=2732",
            "  at android.os.MessageQueue.nativePollOnce(Native method)",
            '"RenderThread" prio=7 tid=20 Native',
            "  | sysTid=2740",
            "  native: #00 pc 0 libhwui.so (dequeueBuffer)",
            '"WorkerBlocked" prio=5 tid=21 Waiting',
            "  | sysTid=2741",
            "  - parking to wait for <0x0abcdef0> (a java.util.concurrent.CountDownLatch$Sync)",
            "  at java.util.concurrent.CountDownLatch.await(CountDownLatch.java:230)",
        ]
        compacted = "\n".join(compact_trace_section(lines, max_lines=16))
        self.assertIn('"main"', compacted)
        self.assertIn('"WorkerBlocked"', compacted)
        self.assertIn('"RenderThread"', compacted)
        self.assertNotIn('"IdleHandler-3"', compacted)

    def test_companion_process_traces_retained_and_debug_store_parsed(self) -> None:
        trace = "\n".join([
            "----- pid 2724 at 2026-05-03 10:00:57.424+0800 -----",
            "Cmd line: com.demo",
            "Debug Store: 3,10,232607784::ID:0,C:P,T:196550561,N:Finish,D:tname=launcher-loader;tid=41;prid=46a664||ID:116,C:S,T:196550417,N:BcRcvReg,D:tname=main;tid=2;act=android.intent.action.DATE_CHANGED;;",
            '"main" prio=5 tid=1 Native',
            "  | sysTid=2724",
            "  | state=S schedstat=( 50000000 10000000 10 )",
            "  native: #00 pc 0 libbinder.so (android::IPCThreadState::waitForResponse+8)",
            "  at android.os.BinderProxy.transact(BinderProxy.java:550)",
            "----- pid 1425 at 2026-05-03 10:00:57.500+0800 -----",
            "Cmd line: system_server",
            '"Binder:1425_9" prio=5 tid=88 Blocked',
            "  | sysTid=29700",
            "  - waiting to lock <0x1234> held by thread 12",
            "  at com.android.server.wm.WindowManagerService.relayoutWindow(WindowManagerService.java:100)",
            "----- pid 800 at 2026-05-03 10:00:57.510+0800 -----",
            "Cmd line: /system/bin/surfaceflinger",
            '"main" prio=5 tid=1 Native',
            "  | sysTid=800",
            "  native: #00 pc 0 libsurfaceflinger.so (waitForFence)",
        ])
        result = preprocess_trace_content(trace, anchor_timestamp="05-03 10:00:57.460", process_name="com.demo")
        self.assertEqual(result["processName"], "com.demo")
        self.assertIsNotNone(result["debugStore"])
        self.assertEqual(result["debugStore"]["version"], "3")
        self.assertEqual(result["debugStore"]["eventCount"], 2)
        self.assertEqual(result["debugStore"]["events"][1]["details"]["act"], "android.intent.action.DATE_CHANGED")
        companion_names = [c["processName"] for c in result["companionProcessTraces"]]
        self.assertIn("system_server", companion_names)
        self.assertIn("/system/bin/surfaceflinger", companion_names)

        # Standalone parse_debug_store check
        self.assertIsNone(parse_debug_store(["no debug store here"]))

    def test_modern_concurrency_juc_coroutine_futex_and_sync_barrier(self) -> None:
        juc_trace = "\n".join([
            "05-03 10:00:57.424 ----- pid 100 -----",
            "Cmd line: com.demo",
            '"main" prio=5 tid=1 Waiting',
            "  | sysTid=100",
            "  - parking to wait for <0x0abc> (a java.util.concurrent.CountDownLatch$Sync)",
            "  at java.util.concurrent.locks.LockSupport.park(LockSupport.java:211)",
            "  at java.util.concurrent.CountDownLatch.await(CountDownLatch.java:230)",
        ])
        juc_res = preprocess_trace_content(juc_trace)
        self.assertIn("MAIN_JUC_LOCK_WAIT", [h["id"] for h in juc_res["traceHints"]])
        self.assertEqual(juc_res["primaryThread"]["waitObject"], "0x0abc")

        coro_trace = "\n".join([
            "05-03 10:00:57.424 ----- pid 101 -----",
            "Cmd line: com.demo",
            '"main" prio=5 tid=1 Waiting',
            "  | sysTid=101",
            "  at kotlinx.coroutines.BlockingCoroutine.joinBlocking(Builders.kt:85)",
            "  at kotlinx.coroutines.BuildersKt.runBlocking(Builders.kt:59)",
        ])
        coro_res = preprocess_trace_content(coro_trace)
        self.assertIn("MAIN_COROUTINE_RUN_BLOCKING", [h["id"] for h in coro_res["traceHints"]])

        futex_trace = "\n".join([
            "05-03 10:00:57.424 ----- pid 102 -----",
            "Cmd line: com.demo",
            '"main" prio=5 tid=1 Native',
            "  | sysTid=102",
            "  native: #00 pc 0 libc.so (__futex_wait_ex+12)",
            "  native: #01 pc 0 libart.so (art::Mutex::ExclusiveLock+40)",
        ])
        futex_res = preprocess_trace_content(futex_trace)
        self.assertIn("MAIN_NATIVE_FUTEX_WAIT", [h["id"] for h in futex_res["traceHints"]])

        # SyncBarrier suspected when main is in nativePollOnce and logcat reports barrier
        pkg = {
            "package_id": "SYNC-BARRIER",
            "sources": {
                "event_log": {"path": "events.log", "content": "05-03 10:00:57.460 1425 29700 I am_anr : [0,100,com.demo,1,Input dispatching timed out]"},
                "logcat": {"path": "logcat.txt", "content": "05-03 10:00:55.000 100 100 W MessageQueue: com.demo postSyncBarrier token=42 never removed"},
                "trace": {"path": "traces.txt", "content": "05-03 10:00:57.424 ----- pid 100 -----\nCmd line: com.demo\n\"main\" prio=5 tid=1 Native\n  | sysTid=100\n  | state=S schedstat=( 10000000 10000000 10 )\n  at android.os.MessageQueue.nativePollOnce(Native method)\n"},
            },
        }
        ctx = build_ai_context(pkg, AiContextOptions())
        self.assertIn("SYNC_BARRIER_SUSPECTED", [h["id"] for h in ctx.groups[0]["trace"]["traceHints"]])


class P1AospAnrAndDumpsysTests(unittest.TestCase):
    def test_aosp_activitymanager_anr_block_and_degenerate_cpu_window(self) -> None:
        logcat = "\n".join([
            "05-03 10:00:57.484  1425 29700 E ActivityManager: ANR in com.demo (com.demo/.MainActivity)",
            "05-03 10:00:57.484  1425 29700 E ActivityManager: PID: 2724",
            "05-03 10:00:57.484  1425 29700 E ActivityManager: Reason: Input dispatching timed out (Application does not have a focused window).",
            "05-03 10:00:57.484  1425 29700 E ActivityManager: Frozen: true",
            "05-03 10:00:57.484  1425 29700 E ActivityManager: Load: 0.0 / 0.0 / 0.0",
            "05-03 10:00:57.484  1425 29700 E ActivityManager: CPU usage from 232607772ms to 232607772ms ago:",
            "05-03 10:00:57.484  1425 29700 E ActivityManager: 0.0% TOTAL: 0.0% user + 0.0% kernel",
        ])
        block = extract_anrmanager_block(logcat, package_name="com.demo")
        self.assertEqual(len(block.lines), 7)
        summary = parse_anrmanager_block(block.lines)
        self.assertEqual(summary["anrPackage"], "com.demo")
        self.assertEqual(summary["anrPid"], 2724)
        self.assertTrue(summary["frozen"])
        self.assertTrue(summary["cpuWindowDegenerate"])
        hint_ids = [h["id"] for h in summary["derivedHints"]]
        self.assertIn("ANR_CPU_WINDOW_DEGENERATE", hint_ids)
        self.assertIn("ANR_TARGET_PROCESS_FROZEN", hint_ids)
        classified = next(h for h in summary["derivedHints"] if h["id"] == "ANR_REASON_CLASSIFIED")
        self.assertEqual(classified["triggerType"], "no_focus_window")

    def test_dumpstate_extracts_dumpsys_and_binder_logs_into_ai_context(self) -> None:
        dumpstate = "\n".join([
            "== dumpstate: 2026-05-03 10:01:00",
            "------ SYSTEM LOG (logcat -v threadtime) ------",
            "05-03 10:00:57.410  1425  2212 W WindowManager: ANR in com.demo. Reason: Input dispatching timed out (Application does not have a focused window).",
            "------ EVENT LOG (logcat -b events -v threadtime) ------",
            "05-03 10:00:57.460  1425 29700 I am_anr  : [0,2724,com.demo,1,Input dispatching timed out (Application does not have a focused window).]",
            "------ VM TRACES AT LAST ANR ------",
            "----- pid 2724 at 2026-05-03 10:00:57.424+0800 -----",
            "Cmd line: com.demo",
            '"main" prio=5 tid=1 Native',
            "  | sysTid=2724",
            "  at android.os.MessageQueue.nativePollOnce(Native method)",
            "DUMP OF SERVICE input:",
            "  FocusedApplication<displayId=0>: name='ActivityRecord{abc com.demo/.MainActivity}'",
            "  FocusedWindow<displayId=0>: name='<null>'",
            "  0: channelName='1234 com.demo/MainActivity'",
            "    WaitQueue: length=3",
            "DUMP OF SERVICE window:",
            "  mCurrentFocus=null",
            "  mFocusedApp=ActivityRecord{abc com.demo/.MainActivity}",
            "  BLASTSyncEngine: SyncGroup #99 waiting",
            "DUMP OF SERVICE activity:",
            "  ApplicationExitInfo #0: pid=2724 process=com.demo reason=ANR",
            "  Frozen: true com.demo",
            "------ BINDER TRANSACTIONS ------",
            "  outgoing transaction 888: 0000 from 2724:2724 to 1425:1566 code 14 flags 10",
        ])
        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / "bugreport.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("bugreport-2026-05-03.txt", dumpstate)
            pkg = load_package_from_archive(archive)
            for key in ("dumpsys_input", "dumpsys_window", "dumpsys_activity", "binder_logs"):
                self.assertIn(key, pkg["sources"], f"missing optional source {key}")
            ctx = build_ai_context(pkg, AiContextOptions())
            ds = ctx.groups[0]["dumpsysSummary"]
            self.assertIsNotNone(ds)
            self.assertEqual(ds["input"]["nonEmptyQueues"][0]["length"], 3)
            self.assertEqual(ds["window"]["currentFocus"][0], "null")
            self.assertTrue(ds["activity"]["anrExitInfo"])
            self.assertEqual(ds["binder"]["targetTransactions"][0]["toPid"], "1425")
            self.assertIn("### Dumpsys / Binder 诊断摘要", ctx.cache_markdown)
            self.assertIn("2724:2724 -> 1425:1566", ctx.cache_markdown)


class P1ClockEntityAndFusionScopeTests(unittest.TestCase):
    def test_monotonic_dmesg_calibration_multiline_continuations_and_cross_year(self) -> None:
        kernel = "\n".join([
            "[ 1000.000000] PM: suspend entry 2026-05-03 10:00:00.000 UTC",
            "[ 1055.200000] binder: 2724:2724 transaction failed 29189/-22",
            "[ 1200.000000] binder: unrelated much later event",
        ])
        anchor = datetime(2026, 5, 3, 10, 0, 57, 460000)
        res = filter_timestamp_windows(
            kernel,
            [(anchor, LogFilterSpec("kernel_log", before_seconds=15, after_seconds=15, include_patterns=frozenset({"binder"})), "kernel")],
        )[0]
        self.assertTrue(res.metadata.get("monotonicClockCalibrated"))
        self.assertEqual(len(res.lines), 1)
        self.assertIn("1055.200000", res.lines[0])

        # Multi-line exception continuation lines retained with parent record
        logcat = "\n".join([
            "05-03 10:00:55.000  2724  2724 E AndroidRuntime: FATAL timeout in com.demo",
            "    at com.demo.Main.onCreate(Main.java:42)",
            "Caused by: java.lang.IllegalStateException: stuck",
            "05-03 10:00:56.000  9999  9999 D Unrelated: ignore me",
        ])
        log_res = filter_timestamp_windows(
            logcat,
            [(anchor, LogFilterSpec("logcat", before_seconds=15, after_seconds=15, include_patterns=frozenset({"timeout"})), "logcat")],
        )[0]
        self.assertEqual(len(log_res.lines), 3)
        self.assertIn("at com.demo.Main.onCreate", log_res.lines[1])
        self.assertIn("Caused by:", log_res.lines[2])

        # Cross-year rollover: Dec 31 23:59:58 matches Jan 1 00:00:02 anchor
        new_year_anchor = datetime(2026, 1, 1, 0, 0, 2)
        ny_log = "12-31 23:59:58.500  1425  2212 E InputDispatcher: Input dispatching timed out"
        ny_res = filter_timestamp_windows(
            ny_log,
            [(new_year_anchor, LogFilterSpec("logcat", before_seconds=15, after_seconds=5, include_patterns=frozenset({"inputdispatcher"})), "logcat")],
        )[0]
        self.assertEqual(len(ny_res.lines), 1)

    def test_entity_linker_uses_word_boundaries_and_multi_process_map(self) -> None:
        pkg = {
            "package_id": "ENT-1",
            "sources": {
                "trace": {
                    "content": "\n".join([
                        "----- pid 2724 -----",
                        "Cmd line: com.demo",
                        '"main" prio=5 tid=1 Native',
                        "  | sysTid=2724",
                        '"worker" prio=5 tid=12 Native',
                        "  | sysTid=12",
                        "----- pid 1425 -----",
                        "Cmd line: system_server",
                    ]),
                },
                "event_log": {"content": "05-03 10:00:12.000  1425  2212 I am_uid_active: uid=0"},
                "logcat": {"content": "05-03 10:00:12.000  9999  8888 I Noise: nothing about target at 10:00:12"},
            },
        }
        em = build_entity_map(pkg)
        self.assertEqual(em.process_by_pid.get("2724"), "com.demo")
        self.assertEqual(em.process_by_pid.get("1425"), "system_server")
        # Short tid "12" and uid "0" must NOT match the unrelated logcat timestamp "10:00:12.000"
        logcat_refs_for_12 = [r for r in em.refs_by_entity.get("12", []) if r.source_kind == "logcat"]
        logcat_refs_for_0 = [r for r in em.refs_by_entity.get("0", []) if r.source_kind == "logcat"]
        self.assertEqual(logcat_refs_for_12, [])
        self.assertEqual(logcat_refs_for_0, [])

    def test_cross_source_fusion_scopes_to_target_pid_and_ignores_unrelated_apps(self) -> None:
        hints = [{"id": "NATIVE_POLL_AMBIGUOUS", "confidence": "weak", "message": "ambiguous"}]
        unrelated_logcat = "05-03 10:00:55.000  9999  9999 I Choreographer: Skipped 120 frames! com.other.app"
        not_promoted = fuse_cross_source_evidence(
            hints,
            logcat_text=unrelated_logcat,
            target_package="com.demo",
            target_pid="2724",
        )
        self.assertEqual(not_promoted[0]["id"], "NATIVE_POLL_AMBIGUOUS")

        same_pid_logcat = "05-03 10:00:55.000  2724  2724 I Choreographer: Skipped 120 frames!"
        promoted = fuse_cross_source_evidence(
            hints,
            logcat_text=same_pid_logcat,
            target_package="com.demo",
            target_pid="2724",
        )
        self.assertEqual(promoted[0]["id"], "NATIVE_POLL_BUT_BUSY")
        self.assertEqual(promoted[0]["confidence"], "strong")


class P1NonInputAndCascadeTests(unittest.TestCase):
    def test_non_input_type_details_and_freezer_signals(self) -> None:
        fgs_anchor = {"line": "05-03 10:00:57.000 I am_anr: [0,2724,com.demo,1,Timeout executing service com.demo/.SyncSvc (shortService timeout)]"}
        obs = [
            {"eventId": "evt-1", "rawLine": fgs_anchor["line"], "sourceKind": "event_log"},
            {"eventId": "evt-2", "rawLine": "05-03 10:00:52.000 I am_freeze: [2724,com.demo]", "sourceKind": "event_log"},
        ]
        scenario = build_incident_scenario("service_timeout", fgs_anchor, obs)
        self.assertEqual(scenario["typeDetails"]["serviceSubtype"], "short_service_timeout")
        self.assertEqual(scenario["typeDetails"]["serviceComponent"], "com.demo/.SyncSvc")
        self.assertTrue(scenario["typeDetails"]["freezerSignalDetected"])
        self.assertIn("evt-2", scenario["typeDetails"]["freezerCandidateObservationIds"])
        # Non-anchor phases remain unknown per conservative contract
        non_notif = [p for p in scenario["anrModel"] if p["phase"] != "notification"]
        self.assertTrue(all(p["certainty"] == "unknown" for p in non_notif))

    def test_cascade_anrs_are_linked_and_workspace_remains_finalizable(self) -> None:
        pkg = {
            "package_id": "CASCADE-01",
            "sources": {
                "event_log": {
                    "path": "events.log",
                    "content": "\n".join([
                        "05-03 10:00:57.460  1425 29700 I am_anr  : [0,2724,com.tcl.android.launcher,1,Input dispatching timed out (Application does not have a focused window).]",
                        "05-03 10:01:03.537  1425 29700 I am_anr  : [0,29610,com.smile.gifmaker,1,Timeout executing service com.smile.gifmaker/.InitService]",
                    ]),
                },
                "logcat": {
                    "path": "logcat.txt",
                    "content": "\n".join([
                        "05-03 10:00:57.410  1425  2212 W WindowManager: ANR in com.tcl.android.launcher",
                        "05-03 10:01:03.500  1425  2212 W ActivityManager: ANR in com.smile.gifmaker",
                    ]),
                },
                "trace": {
                    "path": "traces.txt",
                    "content": "05-03 10:00:57.424 ----- pid 2724 -----\nCmd line: com.tcl.android.launcher\n\"main\" prio=5 tid=1 Native\n  at android.os.MessageQueue.nativePollOnce(Native method)\n",
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "anr_ai_context"
            summary = build_ai_context_artifacts(pkg, AiContextOptions(out_dir=root))
            self.assertEqual(len(summary["groups"]), 2)
            g0, g1 = summary["groups"]
            self.assertEqual(g0["relatedGroups"][0]["groupId"], g1["id"])
            self.assertAlmostEqual(g0["relatedGroups"][0]["deltaSeconds"], 6.077, places=2)
            self.assertEqual(g1["relatedGroups"][0]["groupId"], g0["id"])
            self.assertIn("关联级联 ANR 组", Path(g0["artifactPaths"]["analysis"]).read_text(encoding="utf-8"))

            fill_workspace(g0)
            fill_workspace(g1)
            g1_payload = report_payload(g1["id"])
            g1_payload["anrType"] = "service_timeout"
            g1_payload["inputEventAssessments"] = []
            g1_path = Path(g1["artifactPaths"]["analysis"])
            g1_path.write_text(
                _merge_analyses(g1_path.read_text(encoding="utf-8"), {"final-anr": final_analysis(g1_payload)}),
                encoding="utf-8",
            )
            finalized = finalize_workspace_reports(root)
            self.assertTrue(finalized["finalized"], finalized)


if __name__ == "__main__":
    unittest.main()
