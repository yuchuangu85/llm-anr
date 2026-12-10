"""Regression tests for P2 fixes:
- P2-1: Real raw-source re-probe, skill SOP injection, 4-slot workspace writer,
        CLI --run-ai-agent + --finalize-after, and Web UI workspace/HTML viewer.
- P2-2: Lightweight semantic consistency review checks (needs_review + review-record resolution).
- P2-3: Multi-type realistic eval corpus + expectedAnrType accuracy scoring.
"""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from anr_evidence import (
    AgentConfig,
    AiContextOptions,
    ProviderConfig,
    ProviderKind,
    build_ai_context,
    build_ai_context_artifacts,
    finalize_workspace_reports,
    load_relevant_skill_guidance,
    run_ai_agent_analysis,
    run_eval_directory,
    validate_workspace_reports,
    write_agent_result_to_workspace,
)
from anr_evidence.ai_agent import (
    ReProbeRequest,
    _build_manager_prompt,
    _execute_re_probe,
)
from anr_evidence.ai_context import _merge_analyses
from anr_evidence.anr_strategy import strategy_for_package
from anr_evidence.cli import main as cli_main
from anr_evidence.reconstruction import refresh_reconstruction
from anr_evidence.report_validation import (
    CONSERVATIVE_FLAGS,
    FINAL_REPORT_SECTIONS,
    validate_workspace_content,
)


def _load_web_server_module():
    path = Path(__file__).resolve().parent.parent / "scripts" / "web_server.py"
    spec = importlib.util.spec_from_file_location("web_server_p2", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample_nfw_package() -> dict:
    return {
        "package_id": "P2-NFW-01",
        "sources": {
            "event_log": {
                "path": "events.log",
                "content": (
                    "08-15 11:20:00.000  1674  2963 I wm_focused_root_task: [0,0,12,0,finishRecentsAnimation]\n"
                    "08-15 11:20:05.000  1674  2963 I am_anr  : "
                    "[0,2450,com.android.launcher3,818457605,Input dispatching timed out (Application does not have a focused window).]\n"
                ),
            },
            "trace": {
                "path": "trace.txt",
                "content": (
                    "08-15 11:20:05.120 ----- pid 2450 -----\n"
                    "Cmd line: com.android.launcher3\n"
                    "\"main\" prio=5 tid=1 Native\n"
                    "  | sysTid=2450 nice=-2\n"
                    "  | state=S schedstat=( 8000000 10000000 40 ) utm=0 stm=0 core=3 HZ=100\n"
                    "  native: #00 pc 00012345  /system/lib64/libc.so (__epoll_pwait+8)\n"
                    "  at android.os.MessageQueue.nativePollOnce(Native method)\n"
                ),
            },
            "logcat": {
                "path": "logcat.txt",
                "content": (
                    "08-15 11:19:20.000  1674  1800 D BLASTSyncEngine: SyncGroup 77 waiting on com.android.launcher3 surface\n"
                    "08-15 11:20:01.000  2450  2450 D AbsSwipeUpHandler: finishRecentsAnimation toHome=true\n"
                    "08-15 11:20:05.200  1674  2963 I AnrManager: CPU usage from 5000ms to 0ms ago:\n"
                    "08-15 11:20:05.200  1674  2963 I AnrManager:   5% 2450/com.android.launcher3: 3% user + 2% kernel\n"
                    "08-15 11:20:05.200  1674  2963 I AnrManager: 20% TOTAL: 12% user + 8% kernel\n"
                    "08-15 11:20:05.210  1674  2963 I AnrManager: dumpAnrDebugInfo end: AnrDumpRecord{ "
                    "Input dispatching timed out (Application does not have a focused window). "
                    "ProcessRecord{2450:com.android.launcher3/u0a88} }\n"
                ),
            },
            "dumpsys_input": {
                "path": "dumpsys_input.txt",
                "content": (
                    "Input Dispatcher State:\n"
                    "  FocusedApplications:\n"
                    "    displayId=0, name='ActivityRecord{abc u0 com.android.launcher3/.Launcher}', dispatchingTimeout=5000ms\n"
                    "  FocusedWindows:\n"
                    "    displayId=0, name='<none>'\n"
                ),
            },
        },
    }


def _mock_manager_json(group_id: str, event_id: str) -> str:
    payload = {
        "groupId": group_id,
        "anrType": "no_focus_window",
        "candidateChains": [
            {
                "rank": 1,
                "confidence": "medium",
                "summary": "Launcher 在 finishRecentsAnimation 期间缺少原生焦点窗口导致输入分发超时（候选）。",
                "evidenceRefs": [event_id],
                **CONSERVATIVE_FLAGS,
            }
        ],
        "candidateConclusions": [
            {
                "statement": "候选判断：无焦点窗口等待超时，主线程 trace 处于 nativePollOnce 空闲状态。",
                "confidence": "medium",
                "supportingEventIds": [event_id],
                "tentative": True,
                **CONSERVATIVE_FLAGS,
            }
        ],
        "inputEventAssessments": [
            {
                "summary": "无焦点窗口等待投递，非已发布事件 ACK 等待。",
                "mechanism": "no_focus_wait",
                "supportingEventIds": [event_id],
                "uncertainties": ["缺少具体触发 MotionEvent 的 native seq"],
                "certainty": "inferred",
                "validation": "unverified",
                "executed": False,
                **CONSERVATIVE_FLAGS,
            }
        ],
        "anrModel": [
            {
                "summary": "Recents 结束阶段焦点窗口缺失，5 秒内未恢复导致 ANR。",
                "supportingEventIds": [event_id],
                "uncertainties": ["需人工核对完整 WindowManager 状态切换"],
                "certainty": "inferred",
                "validation": "unverified",
                "executed": False,
                **CONSERVATIVE_FLAGS,
            }
        ],
        "simulationSteps": [
            {
                "summary": "候选未执行核验步骤：在手势返回桌面场景抓全量 InputDispatcher/WMS 日志。",
                "supportingEventIds": [event_id],
                "uncertainties": ["未执行复现，不保证必现"],
                "certainty": "inferred",
                "validation": "unverified",
                "executed": False,
                **CONSERVATIVE_FLAGS,
            }
        ],
        "remediationDrafts": [
            {
                "title": "核查 Recents 动画结束后的窗口焦点交接时序",
                "actionDraft": "排查 finishRecentsAnimation 后目标窗口不可见或焦点延迟恢复的原因。",
                "supportingEventIds": [event_id],
                **CONSERVATIVE_FLAGS,
            }
        ],
        "globalLimitations": ["缺少完整 SurfaceFlinger 与持续 5 秒主线程采样，结论仅作候选。"],
        **CONSERVATIVE_FLAGS,
    }
    return "```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```"


def _fill_existing_analysis(existing_text: str, payload: dict) -> str:
    sections = []
    for title in FINAL_REPORT_SECTIONS:
        sections.append(f"## {title}\n候选分析说明：已结合当前组观测事件核对。")
    sections.append("```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```")
    final_body = "\n\n".join(sections)
    return _merge_analyses(
        existing_text,
        {
            "trace": "Trace 槽位已完成候选分析。",
            "eventlog": "EventLog 槽位已完成候选分析。",
            "logcat-anrmanager": "Logcat 与 AnrManager 槽位已完成候选分析。",
            "final-anr": final_body,
        },
    )


def _build_workspace_analysis_text(
    group_id: str,
    anr_type: str,
    payload: dict,
) -> str:
    sections = []
    for title in FINAL_REPORT_SECTIONS:
        sections.append(f"## {title}\n候选分析说明：已结合当前组观测事件核对。")
    sections.append("```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```")
    final_body = "\n\n".join(sections)
    return (
        "<!-- AI_ANALYSIS_SLOT:trace -->\n"
        "Trace 槽位已完成候选分析。\n"
        "### EventLog 事件日志\n"
        "<!-- AI_ANALYSIS_SLOT:eventlog -->\n"
        "EventLog 槽位已完成候选分析。\n"
        "### Logcat 系统日志\n"
        "<!-- AI_ANALYSIS_SLOT:logcat-anrmanager -->\n"
        "Logcat 与 AnrManager 槽位已完成候选分析。\n"
        "### 完整性检查\n"
        "<!-- AI_ANALYSIS_SLOT:final-anr -->\n"
        f"{final_body}\n"
    )


def _base_valid_payload(group_id: str, anr_type: str, event_id: str, **overrides) -> dict:
    payload = {
        "groupId": group_id,
        "anrType": anr_type,
        "primaryRootCauseHintId": None,
        "primaryRootCauseDescription": "候选结论：主线程处于空闲等待或外部原因，尚需人工确认。",
        "supportingHintIds": [],
        "blockingThread": {"tid": "1", "name": "main", "frame": "android.os.MessageQueue.nativePollOnce"},
        "ownerThread": {"tid": None, "name": None, "frame": None},
        "sourceAnalyses": {
            "trace": {"summary": "Trace 已检查。", "keyEvidence": [event_id], "gaps": ["单次快照"]},
            "eventLog": {"summary": "EventLog 已检查。", "keyEvidence": [event_id], "gaps": []},
            "logcat": {"summary": "Logcat 已检查。", "keyEvidence": [event_id], "gaps": []},
        },
        "candidateChains": [
            {
                "rank": 1,
                "confidence": "medium",
                "summary": "候选链路",
                "evidence": [event_id],
                **CONSERVATIVE_FLAGS,
            }
        ],
        "inputEventAssessments": [],
        "anrModel": [
            {
                "summary": "候选发生模型",
                "supportingEventIds": [event_id],
                "uncertainties": ["需补证"],
                "certainty": "inferred",
                "validation": "unverified",
                "executed": False,
                **CONSERVATIVE_FLAGS,
            }
        ],
        "simulationSteps": [
            {
                "summary": "候选未执行复现核验计划",
                "supportingEventIds": [event_id],
                "uncertainties": ["未执行"],
                "certainty": "inferred",
                "validation": "unverified",
                "executed": False,
                **CONSERVATIVE_FLAGS,
            }
        ],
        "remediationSuggestions": ["人工确认根因后再修复。"],
        "evidenceGaps": ["缺少完整 5 秒连续采样。"],
        **CONSERVATIVE_FLAGS,
    }
    payload.update(overrides)
    return payload


class P2AgentAndWorkspaceTests(unittest.TestCase):
    def test_real_raw_source_re_probe_widens_window_and_fetches_new_tags_and_dumpsys(self) -> None:
        pkg = _sample_nfw_package()
        ctx = build_ai_context(pkg, AiContextOptions(package_name="com.android.launcher3"))
        strategy = strategy_for_package(pkg)

        # Default 15s window should NOT include the ΔT=-45s BLASTSyncEngine line
        initial_logcat = "\n".join(ctx.groups[0]["logcat"].get("lines", []))
        self.assertNotIn("BLASTSyncEngine", initial_logcat)

        req = ReProbeRequest(
            source_kinds=["logcat"],
            reason="Need wider window to catch BLASTSyncEngine sync group stall",
            additional_tags=["BLASTSyncEngine"],
            before_seconds=60,
            after_seconds=10,
        )
        new_slices = _execute_re_probe(ctx.groups, req, strategy, package=pkg)
        self.assertTrue(
            any("BLASTSyncEngine" in s.content for s in new_slices),
            "re-probe should reach raw package['sources']['logcat'] for wider window & new tag",
        )

        # Also support probing optional dumpsys_input directly from raw package
        req_dumpsys = ReProbeRequest(
            source_kinds=["dumpsys_input"],
            reason="Inspect focused window state in dumpsys_input",
            additional_tags=["FocusedWindows"],
            before_seconds=0,
            after_seconds=0,
        )
        dumpsys_slices = _execute_re_probe(ctx.groups, req_dumpsys, strategy, package=pkg)
        self.assertTrue(any("FocusedWindows" in s.content for s in dumpsys_slices))

    def test_skill_guidance_injected_into_manager_prompt(self) -> None:
        pkg = _sample_nfw_package()
        ctx = build_ai_context(pkg, AiContextOptions(package_name="com.android.launcher3"))
        strategy = strategy_for_package(pkg)

        guidance = load_relevant_skill_guidance(ctx.groups, strategy)
        skill_names = {item["name"] for item in guidance}
        self.assertIn("no-focused-window-anr-analysis", skill_names)
        self.assertIn("gesture-anr-analysis", skill_names)

        prompt = _build_manager_prompt({}, ctx.groups, None, strategy)
        self.assertIn("领域专项分析技能指引", prompt)
        self.assertIn("no-focused-window-anr-analysis", prompt)
        self.assertIn("dumpsys", prompt.lower())

    def test_write_agent_result_to_workspace_and_finalize_to_html(self) -> None:
        pkg = _sample_nfw_package()
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = Path(tmp) / "anr_ai_context"
            ctx = build_ai_context_artifacts(
                pkg,
                AiContextOptions(package_name="com.android.launcher3", out_dir=str(ws_dir)),
            )
            gid = ctx["groups"][0]["id"]
            recon = json.loads((ws_dir / gid / "anr_reconstruction.json").read_text(encoding="utf-8"))
            event_id = recon["events"][0]["eventId"]

            def fake_complete(self, messages):
                if "# Manager:" in messages[1].content:
                    return _mock_manager_json(gid, event_id), 120
                return "子智能体候选摘要：主线程位于 nativePollOnce，窗口焦点在 Recents 结束阶段缺失。", 40

            with patch("anr_evidence.ai_agent.LlmClient.complete_with_tokens", new=fake_complete):
                provider = ProviderConfig(kind=ProviderKind.OPENAI, model="gpt-4o", api_key="test-key")
                agent_res = run_ai_agent_analysis(
                    pkg,
                    provider_config=provider,
                    agent_config=AgentConfig(provider=provider, max_iterations=1),
                    ai_context_options=AiContextOptions(package_name="com.android.launcher3"),
                )

            self.assertIn(agent_res.delivery_readiness.get("status"), {"ready", "ready_with_limitations"})
            write_summary = write_agent_result_to_workspace(agent_res, ws_dir)
            self.assertEqual(len(write_summary["updatedGroups"]), 1)

            fin = finalize_workspace_reports(ws_dir)
            self.assertTrue(fin["deliverable"], f"Expected deliverable, got: {fin}")
            html_path = ws_dir / gid / "anr_report.html"
            self.assertTrue(html_path.is_file())
            self.assertIn("anr_report.html", json.dumps(fin, ensure_ascii=False))

    def test_cli_run_ai_agent_with_finalize_after(self) -> None:
        pkg = _sample_nfw_package()
        with tempfile.TemporaryDirectory() as tmp:
            fixture_path = Path(tmp) / "case.json"
            fixture_path.write_text(json.dumps(pkg, ensure_ascii=False), encoding="utf-8")
            out_dir = Path(tmp) / "ctx_out"

            def fake_complete(self, messages):
                user_msg = messages[1].content
                if "# Manager:" in user_msg:
                    import re
                    m_gid = re.search(r'"groupId":\s*"(anr-[^"]+)"', user_msg)
                    m_eid = re.search(r'"(evt-[\w-]+)"', user_msg)
                    gid = m_gid.group(1) if m_gid else "anr-01"
                    eid = m_eid.group(1) if m_eid else "evt-001"
                    return _mock_manager_json(gid, eid), 100
                return "子智能体摘要：已检查事件与堆栈，未发现主线程死锁。", 30

            buf = io.StringIO()
            argv = [
                "anr_evidence",
                "--run-ai-agent",
                "--provider", "openai",
                "--model", "gpt-4o",
                "--max-iterations", "1",
                "--finalize-after",
                "--package", "com.android.launcher3",
                "--out-dir", str(out_dir),
                str(fixture_path),
            ]
            with patch("anr_evidence.ai_agent.LlmClient.complete_with_tokens", new=fake_complete), \
                 patch.dict("os.environ", {"OPENAI_API_KEY": "dummy-key"}), \
                 patch("sys.argv", argv), \
                 patch("sys.stdout", buf):
                rc = cli_main()

            self.assertEqual(rc, 0, f"CLI failed with output: {buf.getvalue()}")
            data = json.loads(buf.getvalue())
            self.assertTrue(data["finalization"]["deliverable"])
            gid = data["workspace"]["updatedGroups"][0]["id"]
            self.assertTrue((out_dir / gid / "anr_report.html").is_file())

    def test_web_server_workspace_view_and_safe_artifact(self) -> None:
        web = _load_web_server_module()
        pkg = _sample_nfw_package()
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = Path(tmp) / "ws"
            ctx = build_ai_context_artifacts(
                pkg,
                AiContextOptions(package_name="com.android.launcher3", out_dir=str(ws_dir)),
            )
            gid = ctx["groups"][0]["id"]
            recon = json.loads((ws_dir / gid / "anr_reconstruction.json").read_text(encoding="utf-8"))
            eid = recon["events"][0]["eventId"]
            payload = _base_valid_payload(gid, "no_focus_window", eid)
            analysis_file = ws_dir / gid / "anr_analysis.md"
            analysis_file.write_text(
                _fill_existing_analysis(analysis_file.read_text(encoding="utf-8"), payload),
                encoding="utf-8",
            )
            fin = finalize_workspace_reports(ws_dir)
            self.assertTrue(fin["deliverable"])

            ws_view = web._load_workspace_view(ws_dir)
            self.assertIsNotNone(ws_view)
            self.assertTrue(ws_view["deliverable"])
            self.assertTrue(ws_view["groups"][0]["hasReportHtml"])

            rendered = web.render_workspace_view(ws_view)
            self.assertIn("打开正式 HTML 报告", rendered)
            self.assertIn("anr_reconstruction.md", rendered)

            # Safe artifact lookup succeeds for valid file
            resolved = web._safe_workspace_artifact(str(ws_dir), gid, "anr_report.html")
            self.assertEqual(resolved, (ws_dir / gid / "anr_report.html").resolve())

            # Path traversal and disallowed files must be rejected
            self.assertIsNone(web._safe_workspace_artifact(str(ws_dir), "../ws", "anr_report.html"))
            self.assertIsNone(web._safe_workspace_artifact(str(ws_dir), gid, "secret.txt"))

            # Symlinks must be rejected even if pointing inside workspace
            sym_path = ws_dir / gid / "acceptance.json"
            target_copy = ws_dir / gid / "acceptance_copy.json"
            target_copy.write_text(sym_path.read_text(encoding="utf-8"), encoding="utf-8")
            sym_path.unlink()
            sym_path.symlink_to(target_copy)
            self.assertIsNone(web._safe_workspace_artifact(str(ws_dir), gid, "acceptance.json"))


class P2SemanticConsistencyTests(unittest.TestCase):
    def _make_recon(self, gid: str, anr_type: str, source_hints: list[str]) -> tuple[dict, str]:
        eid = "evt-001"
        recon = {
            "groupId": gid,
            "anrType": anr_type,
            "rootCausePatternHints": [],
            "sourceHintIds": source_hints,
            "evidenceCompleteness": {"complete": True},
            "events": [
                {
                    "eventId": eid,
                    "source": "event_log",
                    "rawLine": "08-15 11:20:05.000 1674 2963 I am_anr : [0,100,com.demo,1,Input dispatching timed out]",
                }
            ],
        }
        return recon, eid

    def test_idle_deadlock_conflict_triggers_needs_review_and_negation_passes(self) -> None:
        recon, eid = self._make_recon("anr-01", "no_focus_window", ["NATIVE_POLL_IDLE_LIKELY"])
        bad_payload = _base_valid_payload(
            "anr-01",
            "no_focus_window",
            eid,
            primaryRootCauseDescription="主线程死锁导致窗口无法响应。",
        )
        res = validate_workspace_content(
            _build_workspace_analysis_text("anr-01", "no_focus_window", bad_payload),
            recon,
            expected_group_id="anr-01",
        )
        self.assertEqual(res["status"], "needs_review")
        self.assertEqual(res["checks"]["semanticConsistency"], "needs_review")
        self.assertTrue(any(i["code"] == "SEMANTIC_IDLE_DEADLOCK_CONFLICT" for i in res["reviewItems"]))

        # Negated wording ("排除死锁") must NOT trigger false positive
        ok_payload = _base_valid_payload(
            "anr-01",
            "no_focus_window",
            eid,
            primaryRootCauseDescription="主线程处于 nativePollOnce 空闲状态，已排除死锁可能。",
        )
        res_ok = validate_workspace_content(
            _build_workspace_analysis_text("anr-01", "no_focus_window", ok_payload),
            recon,
            expected_group_id="anr-01",
        )
        self.assertFalse(any(i["code"] == "SEMANTIC_IDLE_DEADLOCK_CONFLICT" for i in res_ok["reviewItems"]))

    def test_unaddressed_deadlock_cycle_triggers_needs_review(self) -> None:
        recon, eid = self._make_recon("anr-01", "input_dispatching_timeout", ["DEADLOCK_CYCLE"])
        payload = _base_valid_payload(
            "anr-01",
            "input_dispatching_timeout",
            eid,
            primaryRootCauseDescription="疑似普通主线程耗时。",
            blockingThread={"tid": "1", "name": "main", "frame": "com.demo.App.run"},
        )
        res = validate_workspace_content(
            _build_workspace_analysis_text("anr-01", "input_dispatching_timeout", payload),
            recon,
            expected_group_id="anr-01",
        )
        self.assertEqual(res["status"], "needs_review")
        self.assertTrue(any(i["code"] == "SEMANTIC_UNADDRESSED_DEADLOCK_CYCLE" for i in res["reviewItems"]))

    def test_degenerate_cpu_window_unnoted_triggers_needs_review(self) -> None:
        recon, eid = self._make_recon("anr-01", "no_focus_window", ["ANR_CPU_WINDOW_DEGENERATE"])
        payload = _base_valid_payload(
            "anr-01",
            "no_focus_window",
            eid,
            primaryRootCauseDescription="系统 CPU 空闲（0%），无负载压力。",
            evidenceGaps=["缺少完整事件流。"],
        )
        res = validate_workspace_content(
            _build_workspace_analysis_text("anr-01", "no_focus_window", payload),
            recon,
            expected_group_id="anr-01",
        )
        self.assertEqual(res["status"], "needs_review")
        self.assertTrue(any(i["code"] == "SEMANTIC_DEGENERATE_CPU_WINDOW_UNNOTED" for i in res["reviewItems"]))

        # Acknowledging the 0ms degenerate window clears the review item
        ack_payload = _base_valid_payload(
            "anr-01",
            "no_focus_window",
            eid,
            primaryRootCauseDescription="AnrManager CPU 显示 0%，但采样窗口已退化为 0ms，无法判定 CPU 空闲。",
            evidenceGaps=["CPU 采样窗口退化（0ms）。"],
        )
        res_ack = validate_workspace_content(
            _build_workspace_analysis_text("anr-01", "no_focus_window", ack_payload),
            recon,
            expected_group_id="anr-01",
        )
        self.assertFalse(any(i["code"] == "SEMANTIC_DEGENERATE_CPU_WINDOW_UNNOTED" for i in res_ack["reviewItems"]))

    def test_blocking_frame_conflict_triggers_needs_review_and_review_record_resolves(self) -> None:
        pkg = {
            "package_id": "P2-SEM-REV",
            "sources": {
                "event_log": {
                    "path": "events.log",
                    "content": "08-15 11:20:05.000  1674  2963 I am_anr  : [0,100,com.demo,1,Input dispatching timed out]\n",
                },
                "trace": {
                    "path": "trace.txt",
                    "content": (
                        "08-15 11:20:05.100 ----- pid 100 -----\n"
                        "Cmd line: com.demo\n"
                        "\"main\" prio=5 tid=1 Native\n"
                        "  | sysTid=100 nice=0\n"
                        "  | state=S schedstat=( 12000000 10000000 20 ) utm=1 stm=0 core=0 HZ=100\n"
                        "  at android.os.BinderProxy.transactNative(Native method)\n"
                        "  at com.demo.Api.fetch(Api.java:42)\n"
                    ),
                },
                "logcat": {"path": "logcat.txt", "content": ""},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = Path(tmp) / "ws"
            ctx = build_ai_context_artifacts(pkg, AiContextOptions(package_name="com.demo", out_dir=str(ws_dir)))
            gid = ctx["groups"][0]["id"]
            recon = json.loads((ws_dir / gid / "anr_reconstruction.json").read_text(encoding="utf-8"))
            eid = recon["events"][0]["eventId"]
            payload = _base_valid_payload(
                gid,
                "input_dispatching_timeout",
                eid,
                primaryRootCauseHintId="MAIN_BINDER_WAIT_REPLY",
                primaryRootCauseDescription="候选结论：主线程存在跨进程 Binder 阻塞。",
                blockingThread={"tid": "1", "name": "main", "frame": "android.os.MessageQueue.nativePollOnce"},
            )
            analysis_file = ws_dir / gid / "anr_analysis.md"
            analysis_file.write_text(
                _fill_existing_analysis(analysis_file.read_text(encoding="utf-8"), payload),
                encoding="utf-8",
            )
            refresh_reconstruction(ws_dir)
            pre = validate_workspace_reports(ws_dir)
            grp = pre["groups"][0]["deliveryReadiness"]
            self.assertEqual(grp["status"], "needs_review", f"Unexpected readiness: {grp}")
            sem_item = next(i for i in grp["reviewItems"] if i["code"] == "SEMANTIC_BLOCKING_FRAME_CONFLICT")

            review_records = {
                "reviews": [
                    {
                        "source": "external-review",
                        "reviewer": "qa-engineer",
                        "groupId": gid,
                        "scope": "核对 blockingThread.frame 与 Binder 阻塞恢复",
                        "rationale": "人工核对确认 Binder 阻塞后在二次快照恢复到 nativePollOnce。",
                        "evidenceRevision": grp["evidenceRevision"],
                        "analysisDigest": grp["analysisDigest"],
                        "issueIds": [sem_item["issueId"]],
                        "decision": "accepted_with_limitations",
                    }
                ]
            }
            fin = finalize_workspace_reports(ws_dir, review_records=review_records)
            self.assertTrue(fin["deliverable"], f"Review record should resolve needs_review: {fin}")


class P2EvalUpgradeTests(unittest.TestCase):
    def test_expanded_eval_corpus_achieves_perfect_anr_type_accuracy(self) -> None:
        eval_dir = Path(__file__).resolve().parent / "fixtures" / "eval"
        agg = run_eval_directory(eval_dir)
        self.assertGreaterEqual(agg.total, 20)
        self.assertEqual(agg.pass_rate, 1.0)
        self.assertEqual(agg.anr_type_accuracy, 1.0)
        self.assertEqual(agg.to_dict()["anrTypeAccuracy"], 1.0)


if __name__ == "__main__":
    unittest.main()
