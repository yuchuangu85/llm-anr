"""Structured parsers for Android dumpsys (input/window/activity) and binder_logs.

Extracts authoritative ANR diagnostic fields that complement logcat/EventLog/trace:
- ``dumpsys input``: FocusedApplication, FocusedWindow, WaitQueue/OutboundQueue, TouchState
- ``dumpsys window``: mCurrentFocus, mFocusedApp, BLASTSyncEngine / SyncGroup, SyncBarrier
- ``dumpsys activity``: Historical Process Exit Reasons (ApplicationExitInfo), active
  broadcast/service/provider state, and CachedAppOptimizer/Freezer state
- ``binder_logs``: outgoing/incoming transactions mapping ``from pid:tid to pid:tid``
"""

from __future__ import annotations

import re
from typing import Any

_FOCUSED_APP_RE = re.compile(r"FocusedApplication(?:\s*<[^>]*>)?\s*:\s*(?P<val>.+)", re.IGNORECASE)
_FOCUSED_WIN_RE = re.compile(r"FocusedWindow(?:\s*<[^>]*>)?\s*:\s*(?P<val>.+)", re.IGNORECASE)
_FOCUSED_APPS_HEADER_RE = re.compile(r"^FocusedApplications\s*:\s*$", re.IGNORECASE)
_FOCUSED_WINS_HEADER_RE = re.compile(r"^FocusedWindows\s*:\s*$", re.IGNORECASE)
_FOCUSED_BLOCK_ENTRY_RE = re.compile(r"^\s*displayId\s*=\s*\d+.*name\s*=\s*'(?P<name>[^']+)'", re.IGNORECASE)
_DISPATCH_ENABLED_RE = re.compile(r"DispatchEnabled\s*:\s*(?P<val>\S+)", re.IGNORECASE)
_QUEUE_LEN_RE = re.compile(r"(?P<queue>WaitQueue|OutboundQueue)\s*:\s*length\s*=\s*(?P<len>\d+)", re.IGNORECASE)
_CONNECTION_RE = re.compile(r"^\s*\d+:\s*channelName='(?P<channel>[^']+)'", re.IGNORECASE)

_WM_CURRENT_FOCUS_RE = re.compile(r"\bmCurrentFocus\s*=\s*(?P<val>.+)")
_WM_FOCUSED_APP_RE = re.compile(r"\bmFocusedApp\s*=\s*(?P<val>.+)")
_WM_SYNC_GROUP_RE = re.compile(r"(?:BLASTSyncEngine|SyncGroup|mActiveSyncs).+", re.IGNORECASE)
_SYNC_BARRIER_RE = re.compile(r"(?:SyncBarrier|postSyncBarrier|barrier\s*=\s*\d+|target=null\s+barrier=)", re.IGNORECASE)

_EXIT_INFO_RE = re.compile(r"ApplicationExitInfo\b.*", re.IGNORECASE)
_FROZEN_PROC_RE = re.compile(r"(?:isFrozen\s*=\s*true|Frozen:\s*true|CachedAppOptimizer.*froze\w*|frozen\s+binder)", re.IGNORECASE)

_BINDER_TX_RE = re.compile(
    r"(?P<kind>outgoing|incoming|pending)\s+transaction\s+(?P<tx_id>\d+):\s+\S+\s+from\s+(?P<from_pid>\d+):(?P<from_tid>\d+)\s+to\s+(?P<to_pid>\d+):(?P<to_tid>\d+)(?:\s+code\s+(?P<code>\S+))?",
    re.IGNORECASE,
)


def parse_dumpsys_input(content: str) -> dict[str, Any]:
    """Parse key InputDispatcher state from ``dumpsys input``."""
    focused_apps: list[str] = []
    focused_windows: list[str] = []
    dispatch_enabled: str | None = None
    non_empty_queues: list[dict[str, Any]] = []
    raw_lines: list[str] = []
    seen_raw: set[str] = set()
    current_channel: str | None = None
    active_focus_block: str | None = None

    def _keep_raw(text: str) -> None:
        if text not in seen_raw and len(raw_lines) < 20:
            seen_raw.add(text)
            raw_lines.append(text)

    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            active_focus_block = None
            continue
        if _FOCUSED_APPS_HEADER_RE.match(line):
            active_focus_block = "apps"
            continue
        if _FOCUSED_WINS_HEADER_RE.match(line):
            active_focus_block = "windows"
            continue
        if active_focus_block is not None:
            entry_match = _FOCUSED_BLOCK_ENTRY_RE.match(line)
            if entry_match:
                if active_focus_block == "apps" and len(focused_apps) < 6:
                    focused_apps.append(line)
                    _keep_raw(line)
                elif active_focus_block == "windows" and len(focused_windows) < 6:
                    focused_windows.append(line)
                    _keep_raw(line)
                continue
            elif not raw.startswith((" ", "\t")) or line.endswith(":"):
                active_focus_block = None
        conn_match = _CONNECTION_RE.match(raw)
        if conn_match:
            current_channel = conn_match.group("channel")
        app_match = _FOCUSED_APP_RE.search(line)
        if app_match and len(focused_apps) < 6:
            focused_apps.append(app_match.group("val").strip())
            _keep_raw(line)
        win_match = _FOCUSED_WIN_RE.search(line)
        if win_match and len(focused_windows) < 6:
            focused_windows.append(win_match.group("val").strip())
            _keep_raw(line)
        disp_match = _DISPATCH_ENABLED_RE.search(line)
        if disp_match and dispatch_enabled is None:
            dispatch_enabled = disp_match.group("val").strip()
            _keep_raw(line)
        queue_match = _QUEUE_LEN_RE.search(line)
        if queue_match:
            length = int(queue_match.group("len"))
            if length > 0 and len(non_empty_queues) < 10:
                non_empty_queues.append({
                    "channel": current_channel,
                    "queue": queue_match.group("queue"),
                    "length": length,
                    "rawLine": line,
                })
                _keep_raw(line)

    return {
        "focusedApplications": focused_apps,
        "focusedWindows": focused_windows,
        "dispatchEnabled": dispatch_enabled,
        "nonEmptyQueues": non_empty_queues,
        "rawLines": raw_lines,
    }


def parse_dumpsys_window(content: str) -> dict[str, Any]:
    """Parse window focus, BLAST sync state, and sync barrier hints from ``dumpsys window``."""
    current_focus: list[str] = []
    focused_apps: list[str] = []
    sync_groups: list[str] = []
    sync_barriers: list[str] = []
    raw_lines: list[str] = []
    seen_raw: set[str] = set()

    def _keep_raw(text: str) -> None:
        if text not in seen_raw and len(raw_lines) < 20:
            seen_raw.add(text)
            raw_lines.append(text)

    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue
        cf_match = _WM_CURRENT_FOCUS_RE.search(line)
        if cf_match and len(current_focus) < 6:
            current_focus.append(cf_match.group("val").strip())
            _keep_raw(line)
        fa_match = _WM_FOCUSED_APP_RE.search(line)
        if fa_match and len(focused_apps) < 6:
            focused_apps.append(fa_match.group("val").strip())
            _keep_raw(line)
        if _WM_SYNC_GROUP_RE.search(line) and len(sync_groups) < 8:
            sync_groups.append(line)
            _keep_raw(line)
        if _SYNC_BARRIER_RE.search(line) and len(sync_barriers) < 8:
            sync_barriers.append(line)
            _keep_raw(line)

    return {
        "currentFocus": current_focus,
        "focusedApps": focused_apps,
        "syncGroups": sync_groups,
        "syncBarriers": sync_barriers,
        "rawLines": raw_lines,
    }


def parse_dumpsys_activity(content: str, *, target_package: str | None = None) -> dict[str, Any]:
    """Parse ApplicationExitInfo (ANR exits), active component hints, and Freezer state."""
    anr_exits: list[str] = []
    frozen_signals: list[str] = []
    sync_barriers: list[str] = []
    raw_lines: list[str] = []
    seen_raw: set[str] = set()

    def _keep_raw(text: str) -> None:
        if text not in seen_raw and len(raw_lines) < 20:
            seen_raw.add(text)
            raw_lines.append(text)

    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue
        lower = line.lower()
        if _EXIT_INFO_RE.search(line) and ("anr" in lower or (target_package and target_package.lower() in lower)):
            if len(anr_exits) < 10:
                anr_exits.append(line)
                _keep_raw(line)
        if _FROZEN_PROC_RE.search(line):
            if not target_package or target_package.lower() in lower or "frozen" in lower:
                if len(frozen_signals) < 10:
                    frozen_signals.append(line)
                    _keep_raw(line)
        if _SYNC_BARRIER_RE.search(line) and len(sync_barriers) < 6:
            sync_barriers.append(line)
            _keep_raw(line)

    return {
        "anrExitInfo": anr_exits,
        "frozenSignals": frozen_signals,
        "syncBarriers": sync_barriers,
        "rawLines": raw_lines,
    }


def parse_binder_logs(content: str, *, target_pid: str | int | None = None) -> dict[str, Any]:
    """Parse ``/sys/kernel/debug/binder/transactions`` or ``state`` for active IPC edges."""
    target_pid_str = str(target_pid) if target_pid is not None else None
    all_txs: list[dict[str, Any]] = []
    target_txs: list[dict[str, Any]] = []

    for raw in content.splitlines():
        match = _BINDER_TX_RE.search(raw)
        if not match:
            continue
        tx = {
            "kind": match.group("kind").lower(),
            "transactionId": match.group("tx_id"),
            "fromPid": match.group("from_pid"),
            "fromTid": match.group("from_tid"),
            "toPid": match.group("to_pid"),
            "toTid": match.group("to_tid"),
            "code": match.group("code"),
            "rawLine": raw.strip(),
        }
        if len(all_txs) < 60:
            all_txs.append(tx)
        if target_pid_str and (tx["fromPid"] == target_pid_str or tx["toPid"] == target_pid_str):
            if len(target_txs) < 20:
                target_txs.append(tx)

    raw_lines = [tx["rawLine"] for tx in (target_txs or all_txs[:10])]
    return {
        "totalParsedTransactions": len(all_txs),
        "targetPid": target_pid_str,
        "targetTransactions": target_txs,
        "sampleTransactions": all_txs[:10],
        "rawLines": raw_lines,
    }


def _find_peer_thread_in_trace(
    peer_pid: str,
    peer_tid: str,
    companion_traces: list[dict[str, Any]] | None,
    raw_trace_content: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Locate peer process name and exact thread stack (by sysTid) across companion or raw traces."""
    from .trace_preprocessor import extract_trace_threads, split_trace_sections

    def _summarize_thread(thread: dict[str, Any]) -> dict[str, Any]:
        waiting_lines = [
            ln.strip() for ln in (thread.get("rawBlock") or "").splitlines()
            if "waiting to lock" in ln or "held by thread" in ln or "parking to wait for" in ln
        ]
        return {
            "name": thread.get("threadName") or thread.get("name"),
            "tid": thread.get("tid"),
            "sysTid": thread.get("sysTid"),
            "state": thread.get("artThreadState") or thread.get("threadState"),
            "javaTopFrame": thread.get("javaTopFrame"),
            "nativeTopFrame": thread.get("nativeTopFrame"),
            "lockOwnerTid": thread.get("lockOwnerTid"),
            "waitSignals": waiting_lines[:3],
        }

    peer_name: str | None = None
    for comp in companion_traces or []:
        if str(comp.get("pid") or "") != peer_pid:
            continue
        peer_name = comp.get("processName") or peer_name
        if peer_tid != "0":
            threads = extract_trace_threads(comp.get("compactedLines") or [])
            for th in threads:
                if str(th.get("sysTid") or "") == peer_tid:
                    return peer_name, _summarize_thread(th)

    if raw_trace_content:
        for section in split_trace_sections(raw_trace_content):
            sec_pid: str | None = None
            sec_cmd: str | None = None
            for line in section[:12]:
                m_pid = re.search(r"-----\s*pid\s+(\d+)\b", line)
                if m_pid:
                    sec_pid = m_pid.group(1)
                m_cmd = re.match(r"^\s*Cmd line:\s*(.+)$", line)
                if m_cmd:
                    sec_cmd = m_cmd.group(1).strip()
            if sec_pid != peer_pid:
                continue
            peer_name = sec_cmd or peer_name
            if peer_tid != "0":
                threads = extract_trace_threads(section)
                for th in threads:
                    if str(th.get("sysTid") or "") == peer_tid:
                        return peer_name, _summarize_thread(th)
            return peer_name, None
    return peer_name, None


def correlate_binder_transactions(
    binder_summary: dict[str, Any] | None,
    *,
    target_pid: str | int | None = None,
    main_sys_tid: str | int | None = None,
    companion_traces: list[dict[str, Any]] | None = None,
    raw_trace_content: str | None = None,
) -> list[dict[str, Any]]:
    """Correlate outgoing Binder transactions from the ANR process to peer process thread stacks.

    Pairs ``outgoing`` and ``incoming`` binder_logs edges by transactionId and
    resolves ``toPid:toTid`` against companion/raw trace dumps. Marks
    ``peerPoolSaturated=True`` when ``toTid == "0"`` (queued, no free peer binder thread).
    """
    if not isinstance(binder_summary, dict):
        return []
    target_pid_str = str(target_pid) if target_pid is not None else binder_summary.get("targetPid")
    main_tid_str = str(main_sys_tid) if main_sys_tid is not None else target_pid_str
    tx_pool = list(binder_summary.get("targetTransactions") or []) or list(binder_summary.get("sampleTransactions") or [])
    if not tx_pool:
        return []

    incoming_by_id: dict[str, dict[str, Any]] = {}
    outgoing: list[dict[str, Any]] = []
    for tx in tx_pool:
        if not isinstance(tx, dict):
            continue
        kind = tx.get("kind")
        tx_id = str(tx.get("transactionId") or "")
        if kind == "incoming" and tx_id:
            incoming_by_id[tx_id] = tx
        elif kind in ("outgoing", "pending"):
            if target_pid_str and tx.get("fromPid") != target_pid_str:
                continue
            outgoing.append(tx)

    # Prioritize outgoing transactions originating from main thread (fromTid == main_sys_tid)
    outgoing.sort(key=lambda tx: (0 if (main_tid_str and tx.get("fromTid") == main_tid_str) else 1, tx.get("transactionId") or ""))

    correlations: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str, str, str]] = set()
    for tx in outgoing[:8]:
        tx_id = str(tx.get("transactionId") or "")
        paired_in = incoming_by_id.get(tx_id)
        to_pid = str((paired_in or tx).get("toPid") or tx.get("toPid") or "")
        to_tid = str((paired_in or tx).get("toTid") or tx.get("toTid") or "0")
        edge_key = (tx_id, str(tx.get("fromPid") or ""), str(tx.get("fromTid") or ""), to_pid, to_tid)
        if edge_key in seen_edges:
            continue
        seen_edges.add(edge_key)
        peer_name, peer_thread = _find_peer_thread_in_trace(
            to_pid,
            to_tid,
            companion_traces,
            raw_trace_content,
        )
        correlations.append({
            "transactionId": tx_id,
            "fromPid": str(tx.get("fromPid") or ""),
            "fromTid": str(tx.get("fromTid") or ""),
            "fromMainThread": bool(main_tid_str and str(tx.get("fromTid") or "") == main_tid_str),
            "toPid": to_pid,
            "toTid": to_tid,
            "code": tx.get("code"),
            "pairedIncoming": paired_in is not None,
            "peerPoolSaturated": to_tid == "0",
            "peerProcessName": peer_name,
            "peerThread": peer_thread,
            "rawLine": tx.get("rawLine") or "",
            "incomingRawLine": paired_in.get("rawLine") if paired_in else None,
            "certainty": "inferred",
        })
    return correlations


def extract_dumpsys_observation_lines(dumpsys_summary: dict[str, Any] | None) -> dict[str, list[str]]:
    """Return retained raw snapshot lines per optional dumpsys/binder source for reconstruction."""
    if not isinstance(dumpsys_summary, dict):
        return {}
    result: dict[str, list[str]] = {}
    mapping = (
        ("input", "dumpsysInput"),
        ("window", "dumpsysWindow"),
        ("activity", "dumpsysActivity"),
        ("binder", "binderLogs"),
    )
    for src_key, group_key in mapping:
        section = dumpsys_summary.get(src_key)
        if isinstance(section, dict) and section.get("rawLines"):
            result[group_key] = list(dict.fromkeys(str(ln) for ln in section["rawLines"] if str(ln).strip()))
    return result


def build_dumpsys_summary(
    sources: dict[str, Any],
    *,
    target_package: str | None = None,
    target_pid: str | int | None = None,
) -> dict[str, Any] | None:
    """Build a compact diagnostic summary across available dumpsys and binder_logs sources."""
    summary: dict[str, Any] = {}
    if (sources.get("dumpsys_input") or {}).get("content"):
        summary["input"] = parse_dumpsys_input(sources["dumpsys_input"]["content"])
    if (sources.get("dumpsys_window") or {}).get("content"):
        summary["window"] = parse_dumpsys_window(sources["dumpsys_window"]["content"])
    if (sources.get("dumpsys_activity") or {}).get("content"):
        summary["activity"] = parse_dumpsys_activity(sources["dumpsys_activity"]["content"], target_package=target_package)
    if (sources.get("binder_logs") or {}).get("content"):
        summary["binder"] = parse_binder_logs(sources["binder_logs"]["content"], target_pid=target_pid)
    return summary or None


__all__ = [
    "build_dumpsys_summary",
    "correlate_binder_transactions",
    "extract_dumpsys_observation_lines",
    "parse_binder_logs",
    "parse_dumpsys_activity",
    "parse_dumpsys_input",
    "parse_dumpsys_window",
]
