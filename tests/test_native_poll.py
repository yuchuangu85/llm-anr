"""Tests for the NativePollOnce hint emitter.

Validates the disambiguation between a genuinely-idle Looper, an ambiguous
single-snapshot cumulative schedstat (long-lived process), and a demonstrably
busy Looper backed by multi-snapshot delta, instant Linux state=R, or
window-level cross-source corroboration.
"""

from __future__ import annotations

import unittest

from anr_evidence import fuse_cross_source_evidence, preprocess_trace_content


def _hint(result: dict, hint_id: str) -> dict | None:
    for hint in result.get("traceHints", []) or []:
        if hint["id"] == hint_id:
            return hint
    return None


def _trace_with_main_in_native_poll(
    *,
    run_ns: int,
    wait_ns: int,
    linux_state: str = "S",
    timestamp: str = "04-12 10:00:05.100",
    pid: int = 100,
    slices: int = 100,
) -> str:
    return "\n".join([
        f"{timestamp} ----- pid {pid} -----",
        "Cmd line: com.demo",
        '"main" prio=5 tid=1 Native',
        f'  | sysTid={pid} nice=0',
        f'  | state={linux_state} schedstat=( {run_ns} {wait_ns} {slices} ) utm=0 stm=0 core=0 HZ=100',
        '  native: #00 pc 00012345  /system/lib64/libc.so (__epoll_pwait+8)',
        '  at android.os.MessageQueue.nativePollOnce(Native method)',
        '  at android.os.MessageQueue.next(MessageQueue.java:336)',
        '  at android.os.Looper.loopOnce(Looper.java:174)',
    ])


class NativePollHintTests(unittest.TestCase):
    def test_idle_likely_when_runns_and_waitns_both_tiny(self) -> None:
        trace = _trace_with_main_in_native_poll(run_ns=10_000_000, wait_ns=20_000_000)
        result = preprocess_trace_content(trace, anchor_timestamp="04-12 10:00:05.100")
        hint = _hint(result, "NATIVE_POLL_IDLE_LIKELY")
        self.assertIsNotNone(hint, "expected NATIVE_POLL_IDLE_LIKELY but got: " + str([h["id"] for h in result["traceHints"]]))
        self.assertEqual(hint["confidence"], "weak")
        self.assertEqual(hint["severity"], "info")
        self.assertEqual(hint["schedstat"]["runNs"], 10_000_000)
        self.assertEqual(hint["schedstatScope"], "cumulative_lifetime")
        self.assertIsNone(_hint(result, "NATIVE_POLL_BUT_BUSY"))

    def test_single_sleeping_snapshot_with_huge_cumulative_schedstat_is_ambiguous_not_busy(self) -> None:
        # Long-lived persistent process (e.g. Launcher with >1h lifetime CPU) parked in state=S
        trace = _trace_with_main_in_native_poll(
            run_ns=3_671_714_811_016,
            wait_ns=544_466_324_867,
            slices=11_782_622,
            linux_state="S",
        )
        result = preprocess_trace_content(trace, anchor_timestamp="04-12 10:00:05.100")
        self.assertIsNone(_hint(result, "NATIVE_POLL_BUT_BUSY"))
        hint = _hint(result, "NATIVE_POLL_AMBIGUOUS")
        self.assertIsNotNone(hint)
        self.assertEqual(hint["confidence"], "weak")
        self.assertEqual(hint["schedstatScope"], "cumulative_lifetime")
        self.assertIn("累计值", hint["message"])

    def test_busy_when_linux_state_runnable_with_large_runns(self) -> None:
        trace = _trace_with_main_in_native_poll(run_ns=500_000_000, wait_ns=10_000_000, linux_state="R")
        result = preprocess_trace_content(trace, anchor_timestamp="04-12 10:00:05.100")
        hint = _hint(result, "NATIVE_POLL_BUT_BUSY")
        self.assertIsNotNone(hint)
        self.assertEqual(hint["confidence"], "strong")
        self.assertEqual(hint["severity"], "warning")
        self.assertEqual(hint["schedstatScope"], "instant_runnable")
        self.assertIsNone(_hint(result, "NATIVE_POLL_IDLE_LIKELY"))

    def test_busy_when_two_snapshots_show_large_window_delta(self) -> None:
        t0 = _trace_with_main_in_native_poll(
            run_ns=3_000_000_000_000,
            wait_ns=500_000_000_000,
            linux_state="S",
            timestamp="04-12 10:00:01.000",
        )
        t1 = _trace_with_main_in_native_poll(
            run_ns=3_000_800_000_000,
            wait_ns=500_050_000_000,
            linux_state="S",
            timestamp="04-12 10:00:05.100",
        )
        result = preprocess_trace_content(t0 + "\n" + t1, anchor_timestamp="04-12 10:00:05.100")
        hint = _hint(result, "NATIVE_POLL_BUT_BUSY")
        self.assertIsNotNone(hint)
        self.assertEqual(hint["confidence"], "strong")
        self.assertEqual(hint["schedstatScope"], "window_delta")
        self.assertEqual(hint["schedstatDelta"]["deltaRunNs"], 800_000_000)

    def test_busy_when_two_snapshots_show_huge_wait_delta_and_significant_run_delta(self) -> None:
        t0 = _trace_with_main_in_native_poll(
            run_ns=1_000_000_000,
            wait_ns=1_000_000_000,
            linux_state="S",
            timestamp="04-12 10:00:01.000",
        )
        t1 = _trace_with_main_in_native_poll(
            run_ns=1_100_000_000,
            wait_ns=4_000_000_000,
            linux_state="S",
            timestamp="04-12 10:00:05.100",
        )
        result = preprocess_trace_content(t0 + "\n" + t1, anchor_timestamp="04-12 10:00:05.100")
        hint = _hint(result, "NATIVE_POLL_BUT_BUSY")
        self.assertIsNotNone(hint)
        self.assertEqual(hint["schedstatScope"], "window_delta")

    def test_idle_likely_when_two_snapshots_show_tiny_delta_despite_huge_lifetime_schedstat(self) -> None:
        t0 = _trace_with_main_in_native_poll(
            run_ns=3_671_714_000_000,
            wait_ns=544_466_000_000,
            linux_state="S",
            timestamp="04-12 10:00:01.000",
        )
        t1 = _trace_with_main_in_native_poll(
            run_ns=3_671_719_000_000,
            wait_ns=544_468_000_000,
            linux_state="S",
            timestamp="04-12 10:00:05.100",
        )
        result = preprocess_trace_content(t0 + "\n" + t1, anchor_timestamp="04-12 10:00:05.100")
        hint = _hint(result, "NATIVE_POLL_IDLE_LIKELY")
        self.assertIsNotNone(hint)
        self.assertEqual(hint["schedstatScope"], "window_delta")
        self.assertEqual(hint["schedstatDelta"]["deltaRunNs"], 5_000_000)

    def test_ambiguous_promotes_to_busy_with_window_corroboration_but_not_degenerate_cpu_window(self) -> None:
        trace = _trace_with_main_in_native_poll(run_ns=3_671_714_811_016, wait_ns=544_466_324_867, linux_state="S")
        base_hints = preprocess_trace_content(trace, anchor_timestamp="04-12 10:00:05.100")["traceHints"]

        degenerate_anr = {
            "cpuWindow": {"fromMsAgo": 232607772, "toMsAgo": 232607772},
            "cpuWindows": [{"fromMsAgo": 232607772, "toMsAgo": 232607772, "processes": [{"processName": "com.demo", "totalPct": 95.0}]}],
            "cpuTopProcesses": [{"processName": "com.demo", "totalPct": 95.0}],
        }
        not_promoted = fuse_cross_source_evidence(
            base_hints,
            anrmanager_summary=degenerate_anr,
            target_package="com.demo",
        )
        self.assertEqual(not_promoted[0]["id"], "NATIVE_POLL_AMBIGUOUS")

        valid_anr = {
            "cpuWindow": {"fromMsAgo": 6404, "toMsAgo": 0},
            "cpuWindows": [{"fromMsAgo": 6404, "toMsAgo": 0, "processes": [{"processName": "com.demo", "totalPct": 88.0}]}],
            "cpuTopProcesses": [{"processName": "com.demo", "totalPct": 88.0}],
        }
        promoted_by_cpu = fuse_cross_source_evidence(
            base_hints,
            anrmanager_summary=valid_anr,
            target_package="com.demo",
        )
        self.assertEqual(promoted_by_cpu[0]["id"], "NATIVE_POLL_BUT_BUSY")
        self.assertEqual(promoted_by_cpu[0]["confidence"], "strong")
        self.assertEqual(promoted_by_cpu[0]["schedstatScope"], "corroborated_window")

        promoted_by_looper = fuse_cross_source_evidence(
            base_hints,
            logcat_text="04-12 10:00:04.500 I Choreographer: Skipped 120 frames! The application may be doing too much work on its main thread.",
        )
        self.assertEqual(promoted_by_looper[0]["id"], "NATIVE_POLL_BUT_BUSY")
        self.assertEqual(promoted_by_looper[0]["promotedFromHintId"], "NATIVE_POLL_AMBIGUOUS")

    def test_ambiguous_zone_emits_weak_hint(self) -> None:
        trace = _trace_with_main_in_native_poll(run_ns=100_000_000, wait_ns=100_000_000)
        result = preprocess_trace_content(trace, anchor_timestamp="04-12 10:00:05.100")
        hint = _hint(result, "NATIVE_POLL_AMBIGUOUS")
        self.assertIsNotNone(hint)
        self.assertEqual(hint["confidence"], "weak")

    def test_no_hint_when_main_not_in_native_poll(self) -> None:
        trace = "\n".join([
            "04-12 10:00:05.100 ----- pid 100 -----",
            "Cmd line: com.demo",
            '"main" prio=5 tid=1 Runnable',
            '  | sysTid=100',
            '  at com.demo.Foo.compute(Foo.java:42)',
        ])
        result = preprocess_trace_content(trace, anchor_timestamp="04-12 10:00:05.100")
        for hid in ("NATIVE_POLL_IDLE_LIKELY", "NATIVE_POLL_BUT_BUSY", "NATIVE_POLL_AMBIGUOUS"):
            self.assertIsNone(_hint(result, hid))

    def test_busy_and_idle_are_mutually_exclusive(self) -> None:
        """Property: at most one of the three NativePoll hints fires per trace."""

        for run_ns, wait_ns, state in [
            (10_000_000, 10_000_000, "S"),
            (500_000_000, 10_000_000, "R"),
            (100_000_000, 100_000_000, "S"),
        ]:
            trace = _trace_with_main_in_native_poll(run_ns=run_ns, wait_ns=wait_ns, linux_state=state)
            result = preprocess_trace_content(trace, anchor_timestamp="04-12 10:00:05.100")
            poll_ids = [h["id"] for h in result["traceHints"] if h["id"].startswith("NATIVE_POLL")]
            self.assertEqual(len(poll_ids), 1, f"expected exactly 1 NATIVE_POLL hint for ({run_ns},{wait_ns},{state}), got {poll_ids}")


if __name__ == "__main__":
    unittest.main()
