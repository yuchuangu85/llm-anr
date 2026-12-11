"""Cross-source confidence fusion for trace hints.

Many trace-only hints can be promoted (or, conservatively, demoted) when
logcat / EventLog / kernel log carry corroborating evidence:

    MAIN_BINDER_WAIT_REPLY  + 'Slow binder transaction'       -> critical
    MAIN_BINDER_WAIT_REPLY  + 'system_server.*Watchdog'       -> critical
    MAIN_GC_PAUSED          + 'Background concurrent copying' -> strong
    MAIN_SP_APPLY_WAIT      + 'Slow operation: .* sp.commit'  -> strong
    MAIN_RENDER_WAIT_FENCE  + 'fence timeout' / 'SF.*Skipped' -> strong
    NATIVE_POLL_BUT_BUSY    + 'Choreographer.*Skipped'        -> critical
    NATIVE_POLL_IDLE_LIKELY + AnrManager top CPU != self      -> strong
    SYSTEM_IO_PRESSURE      + kernel 'hung_task'              -> critical

This module is intentionally read-only: it never mutates the original
hints, it returns a new list with promoted/demoted entries plus a
``corroboratingEvidence`` field that names the source signal that
triggered the promotion. The AI prompt then reads this and is told to
treat critical-confidence hints as near-certain.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

# (hint_id, [substring patterns to look for in the source text])
# Each entry promotes the hint by one confidence level if any pattern matches.
_CORROBORATION_RULES: tuple[dict[str, Any], ...] = (
    {
        "hintId": "MAIN_BINDER_WAIT_REPLY",
        "logcatRegexes": [
            r"slow\s+binder\s+transaction",
            r"BinderProxy\.transact.*took",
            r"Watchdog.*system_server",
        ],
        "evidenceLabel": "logcat: Slow binder transaction / Watchdog",
    },
    {
        "hintId": "MAIN_GC_PAUSED",
        "logcatRegexes": [
            r"Background\s+concurrent\s+copying\s+GC\s+freed",
            r"Alloc\s+concurrent\s+copying\s+GC\s+freed",
            r"WaitForGcToComplete\s+blocked",
            r"GC\s+freed.*paused",
        ],
        "evidenceLabel": "logcat: GC freed log",
    },
    {
        "hintId": "MAIN_SP_APPLY_WAIT",
        "logcatRegexes": [
            r"Slow\s+operation.*sp\.commit",
            r"Slow\s+operation.*sp\.apply",
            r"Slow\s+operation.*SharedPreferences",
            r"BackgroundThread.*sp",
        ],
        "evidenceLabel": "logcat: Slow operation SharedPreferences",
    },
    {
        "hintId": "MAIN_RENDER_WAIT_FENCE",
        "logcatRegexes": [
            r"Choreographer.*Skipped\s+\d+\s+frames",
            r"SurfaceFlinger.*Skipped",
            r"fence\s+timeout",
            r"hwui.*frame\s+dropped",
        ],
        "evidenceLabel": "logcat: Choreographer Skipped / fence timeout",
    },
    {
        "hintId": "NATIVE_POLL_BUT_BUSY",
        "logcatRegexes": [
            r"Choreographer.*Skipped\s+\d+\s+frames",
            r"Slow\s+operation:\s+.*Looper",
            r"Slow\s+message:\s+",
            r"BlockGuard.*disk",
        ],
        "evidenceLabel": "logcat: Slow Looper message / Choreographer skipped",
    },
    {
        "hintId": "MAIN_DB_BLOCKED",
        "logcatRegexes": [
            r"SQLiteDatabase.*Slow\s+operation",
            r"sqlite\s+took.*ms",
            r"Slow\s+SQL\s+query",
        ],
        "evidenceLabel": "logcat: Slow SQL query",
    },
    {
        "hintId": "MAIN_NETWORK_BLOCKED",
        "logcatRegexes": [
            r"java\.net\.SocketTimeoutException",
            r"OkHttp.*timeout",
            r"BlockGuard.*network",
        ],
        "evidenceLabel": "logcat: SocketTimeoutException / BlockGuard network",
    },
    {
        "hintId": "SYSTEM_IO_PRESSURE",
        "kernelRegexes": [
            r"hung_task",
            r"INFO:\s+task\s+\S+:\d+\s+blocked",
            r"jbd2.*blocked",
            r"f2fs.*timeout",
            r"emmc.*timeout",
        ],
        "evidenceLabel": "kernel: hung_task / IO timeout",
    },
    {
        "hintId": "SYSTEM_MEMORY_PRESSURE",
        "logcatRegexes": [
            r"lowmemorykiller.*Killing",
            r"oom_reaper:\s+reaped",
            r"Out\s+of\s+memory",
        ],
        "kernelRegexes": [
            r"oom-killer:",
            r"kswapd.*high",
        ],
        "evidenceLabel": "logcat/kernel: lowmemorykiller / oom",
    },
    {
        "hintId": "DEADLOCK_CYCLE",
        "logcatRegexes": [
            r"Watchdog",
            r"system_server.*WAITED",
        ],
        "evidenceLabel": "logcat: Watchdog / WAITED",
    },
)

_CONFIDENCE_LADDER = ("weak", "strong", "critical")


def _promote(confidence: str) -> str:
    try:
        idx = _CONFIDENCE_LADDER.index(confidence)
    except ValueError:
        return confidence
    return _CONFIDENCE_LADDER[min(idx + 1, len(_CONFIDENCE_LADDER) - 1)]


_PROCESS_SCOPED_HINTS = frozenset({
    "MAIN_BINDER_WAIT_REPLY",
    "MAIN_GC_PAUSED",
    "MAIN_SP_APPLY_WAIT",
    "MAIN_RENDER_WAIT_FENCE",
    "NATIVE_POLL_BUT_BUSY",
    "NATIVE_POLL_AMBIGUOUS",
    "MAIN_DB_BLOCKED",
    "MAIN_NETWORK_BLOCKED",
    "MAIN_JUC_LOCK_WAIT",
    "MAIN_COROUTINE_RUN_BLOCKING",
    "MAIN_NATIVE_FUTEX_WAIT",
})
_THREADTIME_PID_TAG_RE = re.compile(
    r"^\s*(?:\d{4}-)?\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\s+(?:\S+\s+)?(?P<pid>\d+)\s+\d+\s+[VDIWEFA]\s+(?P<tag>[^\s:]+)"
)
_GLOBAL_SYSTEM_TAGS = frozenset({
    "watchdog",
    "surfaceflinger",
    "inputdispatcher",
    "activitymanager",
    "anrmanager",
    "windowmanager",
    "lowmemorykiller",
    "lmkd",
})
_PKG_MENTION_RE = re.compile(r"\b(?:com|org|net|io|android|androidx)\.[a-z0-9_]+(?:\.[a-z0-9_]+)+\b")


def _line_in_entity_scope(
    line: str,
    *,
    target_pid: str | None,
    target_package: str | None,
) -> bool:
    """Return True if *line* belongs to the target process or a global system observer."""
    if not target_pid and not target_package:
        return True
    if target_package and target_package in line:
        return True
    header = _THREADTIME_PID_TAG_RE.match(line)
    if header:
        tag = header.group("tag").lower()
        if tag in _GLOBAL_SYSTEM_TAGS:
            return True
        if target_pid:
            return header.group("pid") == target_pid
    if target_package:
        mentioned = _PKG_MENTION_RE.findall(line)
        if mentioned and all(pkg != target_package and not pkg.startswith(("android.", "androidx.")) for pkg in mentioned):
            return False
    return True


def _scan_for_match(
    text: str | None,
    regexes: Iterable[str],
    *,
    target_pid: str | None = None,
    target_package: str | None = None,
    scoped: bool = False,
) -> str | None:
    if not text:
        return None
    if not scoped or (not target_pid and not target_package):
        for pattern in regexes:
            try:
                if re.search(pattern, text, re.IGNORECASE):
                    return pattern
            except re.error:
                continue
        return None
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for pattern in regexes:
        try:
            compiled.append((pattern, re.compile(pattern, re.IGNORECASE)))
        except re.error:
            continue
    for line in text.splitlines():
        if not _line_in_entity_scope(line, target_pid=target_pid, target_package=target_package):
            continue
        for pattern, regex in compiled:
            if regex.search(line):
                return pattern
    return None


_NATIVE_POLL_BUSY_LOGCAT_REGEXES: tuple[str, ...] = (
    r"Choreographer.*Skipped\s+\d+\s+frames",
    r"Slow\s+operation:\s+.*Looper",
    r"Slow\s+message:\s+",
    r"BlockGuard.*disk",
)


def _valid_anrmanager_target_cpu_pct(
    anrmanager_summary: dict[str, Any] | None,
    target_package: str | None,
) -> float | None:
    """Return target process window CPU% only when the AnrManager window is non-degenerate."""
    if not anrmanager_summary or not target_package:
        return None
    windows = anrmanager_summary.get("cpuWindows") or []
    best_pct: float | None = None
    for win in windows:
        from_ms = win.get("fromMsAgo")
        to_ms = win.get("toMsAgo")
        if from_ms is not None and to_ms is not None and from_ms == to_ms:
            continue  # 0ms degenerate CPU sampling window
        for proc in win.get("processes") or []:
            if proc.get("processName") == target_package:
                pct = float(proc.get("totalPct", 0.0) or 0.0)
                if best_pct is None or pct > best_pct:
                    best_pct = pct
    if best_pct is not None:
        return best_pct
    cpu_window = anrmanager_summary.get("cpuWindow")
    if cpu_window and cpu_window.get("fromMsAgo") == cpu_window.get("toMsAgo"):
        return None
    for proc in anrmanager_summary.get("cpuTopProcesses") or []:
        if proc.get("processName") == target_package:
            return float(proc.get("totalPct", 0.0) or 0.0)
    return None


def fuse_cross_source_evidence(
    hints: list[dict[str, Any]],
    *,
    logcat_text: str | None = None,
    event_log_text: str | None = None,
    kernel_log_text: str | None = None,
    anrmanager_summary: dict[str, Any] | None = None,
    target_package: str | None = None,
    target_pid: str | int | None = None,
    binder_correlations: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return a new hint list with confidence promoted where corroborated.

    For every rule whose ``hintId`` matches a hint in ``hints``, scan the
    relevant source text for any of the rule's regexes; if any matches,
    promote that hint's ``confidence`` by one ladder step and append a
    ``corroboratingEvidence`` entry recording (source, regex, label).

    Additionally:
    - A single-snapshot ``NATIVE_POLL_AMBIGUOUS`` hint (where ``schedstat`` is
      lifetime-cumulative) is upgraded to ``NATIVE_POLL_BUT_BUSY`` (``strong``)
      when corroborated by window-level Looper/Choreographer slow logs or high
      target-process CPU% in a valid AnrManager window.
    - Active cross-process ``binder_correlations`` (from ``binder_logs`` +
      companion/raw traces) promote ``MAIN_BINDER_WAIT_REPLY`` and emit a
      ``BINDER_PEER_CORRELATED`` hint tying client ``pid:tid`` to peer
      ``toPid:toTid`` (or peer binder pool saturation when ``toTid == "0"``).
    """

    if not hints and not binder_correlations:
        return list(hints or [])

    rules_by_id: dict[str, list[dict[str, Any]]] = {}
    for rule in _CORROBORATION_RULES:
        rules_by_id.setdefault(rule["hintId"], []).append(rule)

    target_cpu_pct = _valid_anrmanager_target_cpu_pct(anrmanager_summary, target_package)
    target_pid_str = str(target_pid) if target_pid is not None else None

    promoted: list[dict[str, Any]] = []
    for hint in hints:
        new_hint = dict(hint)
        triggered: list[dict[str, str]] = []
        is_scoped = new_hint.get("id") in _PROCESS_SCOPED_HINTS
        if new_hint.get("id") == "NATIVE_POLL_AMBIGUOUS":
            hit = _scan_for_match(
                logcat_text,
                _NATIVE_POLL_BUSY_LOGCAT_REGEXES,
                target_pid=target_pid_str,
                target_package=target_package,
                scoped=True,
            )
            if hit:
                triggered.append({
                    "source": "logcat",
                    "regex": hit,
                    "label": "logcat: Slow Looper message / Choreographer skipped",
                })
            if target_cpu_pct is not None and target_cpu_pct >= 50.0:
                triggered.append({
                    "source": "anrManager",
                    "regex": f"target_cpu>={target_cpu_pct:.1f}%",
                    "label": f"AnrManager: target process {target_package} CPU={target_cpu_pct:.1f}% in valid window",
                })
            if triggered:
                new_hint["promotedFromHintId"] = "NATIVE_POLL_AMBIGUOUS"
                new_hint["id"] = "NATIVE_POLL_BUT_BUSY"
                new_hint["severity"] = "warning"
                new_hint["confidencePromotedFrom"] = new_hint.get("confidence", "weak")
                new_hint["confidence"] = "strong"
                new_hint["schedstatScope"] = "corroborated_window"
                new_hint["corroboratingEvidence"] = (
                    list(new_hint.get("corroboratingEvidence", [])) + triggered
                )
                new_hint["message"] = (
                    f"{new_hint.get('message', '')}（已由窗口级旁证确认主线程在 ANR 窗口内存在显著负载，升级为 NATIVE_POLL_BUT_BUSY。）"
                )
            promoted.append(new_hint)
            continue
        for rule in rules_by_id.get(hint["id"], []):
            for source_name, source_text, key in (
                ("logcat", logcat_text, "logcatRegexes"),
                ("eventLog", event_log_text, "eventLogRegexes"),
                ("kernelLog", kernel_log_text, "kernelRegexes"),
            ):
                hit = _scan_for_match(
                    source_text,
                    rule.get(key, []) or [],
                    target_pid=target_pid_str if source_name == "logcat" else None,
                    target_package=target_package if source_name == "logcat" else None,
                    scoped=is_scoped and source_name == "logcat",
                )
                if hit:
                    triggered.append({
                        "source": source_name,
                        "regex": hit,
                        "label": rule.get("evidenceLabel", ""),
                    })
        if new_hint.get("id") == "MAIN_BINDER_WAIT_REPLY" and binder_correlations:
            top_corr = binder_correlations[0]
            peer_label = top_corr.get("peerProcessName") or f"pid={top_corr.get('toPid')}"
            peer_tid = top_corr.get("toTid") or "?"
            detail = (
                f"{top_corr.get('fromPid')}:{top_corr.get('fromTid')} -> "
                f"{peer_label}({top_corr.get('toPid')}:{peer_tid})"
            )
            if top_corr.get("peerPoolSaturated"):
                detail += " [peer binder pool saturated / toTid=0]"
            elif isinstance(top_corr.get("peerThread"), dict):
                pth = top_corr["peerThread"]
                frame = pth.get("javaTopFrame") or pth.get("nativeTopFrame") or pth.get("state") or "unknown"
                detail += f" [{pth.get('name') or 'peer'} state={pth.get('state') or '?'} frame={frame}]"
            triggered.append({
                "source": "binder_logs",
                "regex": f"tx={top_corr.get('transactionId')}",
                "label": f"binder_logs + trace 跨进程串联: {detail}",
            })
            new_hint["binderCorrelations"] = list(binder_correlations)
        if triggered:
            old_conf = new_hint.get("confidence", "weak")
            new_hint["confidence"] = _promote(old_conf)
            new_hint["confidencePromotedFrom"] = old_conf
            new_hint["corroboratingEvidence"] = (
                list(new_hint.get("corroboratingEvidence", [])) + triggered
            )
        promoted.append(new_hint)

    if binder_correlations and not any(h.get("id") == "BINDER_PEER_CORRELATED" for h in promoted):
        has_main_binder = any(h.get("id") == "MAIN_BINDER_WAIT_REPLY" for h in promoted)
        top = binder_correlations[0]
        peer_name = top.get("peerProcessName") or f"pid={top.get('toPid')}"
        peer_thread = top.get("peerThread") if isinstance(top.get("peerThread"), dict) else None
        peer_blocked = bool(
            top.get("peerPoolSaturated")
            or (peer_thread and (
                peer_thread.get("lockOwnerTid")
                or peer_thread.get("waitSignals")
                or str(peer_thread.get("state") or "").lower() in {"blocked", "waiting", "timedwaiting"}
            ))
        )
        edge_desc = f"{top.get('fromPid')}:{top.get('fromTid')} -> {peer_name}({top.get('toPid')}:{top.get('toTid')})"
        if top.get("peerPoolSaturated"):
            status_desc = "toTid=0，对端 Binder 线程池疑似耗尽/无空闲线程接单"
        elif peer_thread:
            frame = peer_thread.get("javaTopFrame") or peer_thread.get("nativeTopFrame") or "unknown"
            lock_note = f"，等待 tid={peer_thread['lockOwnerTid']} 持锁" if peer_thread.get("lockOwnerTid") else ""
            status_desc = f"对端线程 `{peer_thread.get('name') or '?'}` (state={peer_thread.get('state') or '?'}) 位于 `{frame}`{lock_note}"
        else:
            status_desc = "已在 binder_logs 中定位对端 PID/TID，但 trace 中未捕获该对端线程完整栈"
        promoted.append({
            "id": "BINDER_PEER_CORRELATED",
            "category": "ipc_binder",
            "severity": "critical" if (has_main_binder or peer_blocked) else "warning",
            "confidence": "critical" if (has_main_binder and peer_blocked) else "strong",
            "scope": "cross_process",
            "binderCorrelations": list(binder_correlations),
            "message": (
                f"binder_logs 与堆栈跨进程自动串联到活跃事务 tx={top.get('transactionId')} ({edge_desc})：{status_desc}。"
                "（此为快照串联线索，需结合时间窗口确认是否覆盖完整 ANR 超时。）"
            ),
            "wikiRefs": ["wiki/Binder-ANR.md"],
            "nextActions": [
                "核对对端进程及目标 Binder 线程的锁持有链或耗时调用栈",
                "确认 binder_logs 采集时刻与 ANR 锚点时间是否处于同一卡顿窗口",
            ],
        })
    return promoted


__all__ = ["fuse_cross_source_evidence"]
