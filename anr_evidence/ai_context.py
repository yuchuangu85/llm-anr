"""Build grouped ANR markdown context and AI prompt artifacts."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import copy
import json
from pathlib import Path
import re
from typing import Any

from .am_anr import package_name_from_am_anr_line
from .anr_strategy import ANR_TYPE_STRATEGIES, AnrTypeStrategy, strategy_for_anr_type, strategy_for_package
from .anrmanager_parser import classify_anr_reason, parse_anrmanager_block
from .constants import TIME_ANCHOR_PRECEDENCE
from .cross_source_fusion import fuse_cross_source_evidence
from .dumpsys_parser import (
    build_dumpsys_summary,
    correlate_binder_transactions,
    extract_dumpsys_observation_lines,
)
from .root_cause_hints import (
    infer_root_cause_pattern_hints_from_ids,
    infer_root_cause_pattern_hints_from_texts,
    merge_root_cause_pattern_hints,
    root_cause_hint_details,
)
from .log_filter import (
    LogFilterSpec,
    default_patterns_for_source,
    filter_known_anchor_window,
    filter_timestamp_windows,
    iter_text_lines,
    timestamped_context_before_windows,
    parse_log_timestamp,
    timestamp_to_raw,
)
from .sources import MeminfoFilterOptions, SourceFilterContext, SourceFilterOptions, filter_logcat_anrmanager_block, filter_meminfo_source
from .trace_preprocessor import preprocess_trace_content
from .evidence_slice import build_ess_from_ai_context_result, write_ess_jsonl
from .time_norm import compute_delta_t_for_group
from .reconstruction import build_reconstruction, index_source_locations, write_reconstruction_artifacts
from .report_validation import FINAL_REPORT_SECTIONS, analysis_digest, markdown_records

ANRMANAGER_PRE_CONTEXT_SECONDS = 12

ANR_REPORT_REQUIREMENTS = """所有 ANR 类型均须填写“ANR 发生模型”和“模拟操作步骤”，包括 broadcast/service/provider/job/watchdog/unknown。两节必须有候选内容或具体缺口及补证计划，不能因非 input 写不适用，也不能令 anrModel、simulationSteps 一律为空数组。仅“超时输入事件”是 input 专项；非 input 在该节写“不适用（input 专项）”，inputEventAssessments=[]。保留原四槽，不新增第五个槽位；unknown 列出分类/触发点缺口和补证计划，不猜成 input。
- 超时输入事件：区分 reason 描述事件与真正最早到期条目；分别列事件类型、action、keyCode、native seq、eventId、device、source、display、window、channel。未知字段用 null，不能把 reason 队首事件等同于真正最早到期条目，也不能把 Java 序号、日志 eventId、重建 eventId、窗口 token 与原生 seq 混用。无焦点分支是等待投递事件，不是 ACK 超时；未发布事件的 native seq/channel 可未知或不适用。
- ANR 发生模型（所有类型）：分别描述计时起点/有效阈值/截止或触发条件、阻塞或等待区间、通知/最终归因，以及清理/恢复。按 anr_strategy.py 分型：broadcast 检查 BroadcastQueue、onReceive、goAsync/finishReceiver；service 检查执行超时、前后台和生命周期回调；provider 区分 publish 冷启动与 query/CRUD Binder 链；job 检查 onStartJob/onStopJob；watchdog 检查 system_server 的 Handler/monitor；unknown 先列分类与触发点缺口，不套 input。支撑日志为 observed，机制解释为 inferred，缺失节点为 unknown；整体模型是候选，不把教学节点填成 observed。禁止假定固定 5 秒或其他固定超时、倒推未观测起点、跨时钟硬算时长或将快照当作持续阻塞；finish 返回、handled=false、单个 FINISHED 都不能证明连接恢复。
- 模拟操作步骤（所有类型）：按当前 ANR 类型提出有前置条件、编号动作、预期观察、采集核验、缺失参数的人工核验计划；候选未执行，不保证复现。无证据不编造坐标、业务入口、设备/窗口配置或故障注入；参数不足时 actions 可为空，但 simulationSteps 须描述具体缺口和补证计划，不能补造可执行步骤。不自动运行设备命令，不执行 adb/设备输入/故障注入；replay 仍仅表示回归重跑，不是设备操作或事故真实回放。
- 公共派生 incidentScenario（anr-incident-scenario-v1）对所有类型包含 anrModel、simulationSteps、missingParameters、evidenceGaps，顶层 certainty=inferred、validation=unverified、executed=false 及保守 flags；inputAnr 保留 input 专项身份并复用模型。已有派生摘要只作证据受限参考，不是新增观测，不能替代实际来源核验。
- 非 input 的 incidentScenario.anrModel 顶层是候选；模板节点除精确 anchor ANR 上报以外均为 unknown。关键词只生成 candidateObservationIds，仅保留在 JSON，不升级 observed，不把候选节点写成已观测的 Markdown 时间线，也不证明计时已开始或完成；已有 evidenceGaps 必须保留。AI 候选模型/步骤仍为 inferred / unverified，不能把来源关键词改写为已观测机制。
- JobService：jobFinished 不等于 onStartJob/onStopJob 按时返回；必须分别核验回调返回、异步任务完成与对应超时路径。用户发起任务的 setNotification 是另一分支，不用 jobFinished、回调返回或普通 JobService 超时替代其证据；任务类型和配置未知时列缺口，不虚构触发条件。
- JSON 尾部新增 inputEventAssessments、anrModel、simulationSteps 三个候选数组，每个元素包含 summary、supportingEventIds 或 evidenceRefs、uncertainties；模型和步骤（事件评估也按候选处理）固定 certainty=inferred、validation=unverified、executed=false、requiresHumanConfirmation=true。
- supportingEventIds 只引用当前组重建的真实 eventId（不是输入日志 eventId）；evidenceRefs 使用当前组唯一精确匹配的完整 rawLine。没有可用引用时留空并列 uncertainties，不伪造 ID。AI 引用存在不代表事实或因果成立，不升级为事实或 observed；模型内部可引用 observed 支撑，但候选本身仍为 inferred / unverified。
- AI 三数组独立保存在重建 aiClaims，不覆盖 incidentScenario/inputAnr 或修改 observed 事件；referenceValidation 只有引用解析结果，validation 始终 unverified、executed=false，引用解析成功不等于内容或因果已验证。
- 顶层保留 finalJudgment=false、notRootCauseYet=true、requiresHumanConfirmation=true；所有示例占位符须替换，未知字段保持 null。"""

ANR_CANDIDATE_FIELDS = """  "inputEventAssessments": [
    {
      "summary": "<reason 描述事件与真正最早到期条目的区别；无焦点为等待投递事件>",
      "reasonEvent": {"type": null, "action": null, "keyCode": null, "nativeSeq": null, "eventId": null, "deviceId": null, "source": null, "displayId": null, "window": null, "channel": null},
      "earliestExpiredEntry": null,
      "supportingEventIds": [],
      "uncertainties": ["<身份、分支或最早到期条目的缺口>"],
      "certainty": "inferred",
      "validation": "unverified",
      "executed": false,
      "requiresHumanConfirmation": true
    }
  ],
  "anrModel": [
    {
      "summary": "<按当前 ANR 类型给出候选模型；证据不足则列分类/触发点等具体缺口>",
      "phases": [
        {"phase": "timing", "summary": "<起点、有效阈值与触发条件待核验>", "certainty": "unknown", "candidateObservationIds": []},
        {"phase": "blocking", "summary": "<等待/阻塞待核验；快照不证明持续时长>", "certainty": "unknown", "candidateObservationIds": []},
        {"phase": "notification", "summary": "<通知与归因待核验；不把关键词当机制证据>", "certainty": "unknown", "candidateObservationIds": []},
        {"phase": "recovery", "summary": "<清理与恢复分别核验>", "certainty": "unknown", "candidateObservationIds": []}
      ],
      "supportingEventIds": [],
      "uncertainties": ["<缺失节点、时钟或因果关系>"],
      "certainty": "inferred",
      "validation": "unverified",
      "executed": false,
      "requiresHumanConfirmation": true
    }
  ],
  "simulationSteps": [
    {
      "summary": "<按当前 ANR 类型给出人工核验计划或具体补证计划，不保证复现>",
      "preconditions": [],
      "actions": [{"step": 1, "action": "<仅填写证据支持且参数已知的动作；否则留空 actions>"}],
      "expectedObservations": [],
      "captureChecks": [],
      "missingParameters": ["<缺失的版本、触发入口、组件身份、时序或配置；不得补造>"],
      "evidenceRefs": [],
      "uncertainties": ["<尚未执行及待核验的参数/机制>"],
      "certainty": "inferred",
      "validation": "unverified",
      "executed": false,
      "requiresHumanConfirmation": true
    }
  ],"""


@dataclass(frozen=True)
class AiContextOptions:
    out_dir: str | Path | None = None
    event_before_seconds: int | None = None
    logcat_before_seconds: int | None = None
    logcat_after_seconds: int | None = None
    meminfo_before_seconds: int | None = None
    meminfo_after_seconds: int | None = None
    group_tolerance_seconds: int | None = None
    package_name: str | None = None
    anr_type: str | None = None
    build_ess: bool = False
    delta_t_normalized: bool = False


@dataclass(frozen=True)
class AiContextResult:
    """Side-effect-free AI context result shared by CLI and Web adapters."""

    package_id: str | None
    options: AiContextOptions
    strategy: dict[str, Any]
    groups: list[dict[str, Any]]
    events: list[dict[str, Any]]
    cache_markdown: str
    ai_prompt_markdown: str

    def summary(self, artifact_paths: dict[str, str] | None = None) -> dict[str, Any]:
        return {
            "packageId": self.package_id,
            "strategy": self.strategy,
            "artifactPaths": artifact_paths or {},
            "groupCount": len(self.groups),
            "events": self.events,
            "groups": [
                {
                    "id": group["id"],
                    "anchor": group.get("anchor"),
                    **_group_identity_metadata(group),
                    "fallbackUsed": group.get("fallbackUsed", False),
                    "strategy": group.get("strategy"),
                    "relatedGroups": group.get("relatedGroups", []),
                    "rootCausePatternHints": group.get("rootCausePatternHints", []),
                    "completeness": group["completeness"],
                }
                for group in self.groups
            ],
        }


def build_ai_context(package: dict[str, Any], options: AiContextOptions) -> AiContextResult:
    """Build AI context without writing files. Suitable for CLI and Web adapters."""

    strategy = strategy_for_package(package, options.anr_type)
    resolved = _resolve_options(options, strategy)
    events = [_event("source_loaded", "loaded", packageId=package.get("package_id"), sourceKinds=sorted(package.get("sources", {}).keys()))]
    events.append(_event("anr_type_selected", "completed", anrType=strategy.anr_type, label=strategy.label))
    groups, group_events = _build_groups(
        package,
        resolved,
        strategy,
        explicit_anr_type=options.anr_type,
        raw_options=options,
    )
    events.extend(group_events)
    locations = index_source_locations(package, groups)
    paths = {kind: data.get("path", kind) for kind, data in package.get("sources", {}).items()}
    for group in groups:
        group["reconstruction"] = build_reconstruction(group, source_paths=paths, source_locations=locations)
        group["reconstruction"].update(_group_identity_metadata(group))
        _enrich_optional_evidence(group, resolved)
    cache_md = _render_cache_markdown(package, groups, resolved, strategy)
    events.append(_event("cache_rendered", "completed", groupCount=len(groups)))
    prompt_md = _render_ai_prompt(cache_md, groups, strategy)
    events.append(_event("prompt_generated", "completed", groupCount=len(groups)))
    return AiContextResult(
        package_id=package.get("package_id"),
        options=resolved,
        strategy=_strategy_summary(strategy),
        groups=groups,
        events=events,
        cache_markdown=cache_md,
        ai_prompt_markdown=prompt_md,
    )


def build_ai_context_artifacts(package: dict[str, Any], options: AiContextOptions) -> dict[str, Any]:
    """Create anr_analysis.md per ANR group and index.json for AI-assisted ANR analysis.

    Artifact generation intentionally avoids rendering a monolithic cache/prompt
    for every group before writing files.  Large multi-ANR inputs can retain
    megabytes of rendered markdown otherwise; rendering each group directly
    keeps peak memory proportional to one group plus the shared source package.
    """

    out_dir = Path(options.out_dir or "anr_ai_context")
    out_dir.mkdir(parents=True, exist_ok=True)

    strategy = strategy_for_package(package, options.anr_type)
    resolved = _resolve_options(AiContextOptions(
        out_dir=out_dir,
        event_before_seconds=options.event_before_seconds,
        logcat_before_seconds=options.logcat_before_seconds,
        logcat_after_seconds=options.logcat_after_seconds,
        meminfo_before_seconds=options.meminfo_before_seconds,
        meminfo_after_seconds=options.meminfo_after_seconds,
        group_tolerance_seconds=options.group_tolerance_seconds,
        package_name=options.package_name,
        anr_type=options.anr_type,
        build_ess=options.build_ess,
        delta_t_normalized=options.delta_t_normalized,
    ), strategy)
    events = [_event("source_loaded", "loaded", packageId=package.get("package_id"), sourceKinds=sorted(package.get("sources", {}).keys()))]
    events.append(_event("anr_type_selected", "completed", anrType=strategy.anr_type, label=strategy.label))
    groups, group_events = _build_groups(
        package,
        resolved,
        strategy,
        explicit_anr_type=options.anr_type,
        raw_options=options,
    )
    previous_index = _read_json_object(out_dir / "index.json")
    previous_groups = _resolve_artifact_group_ids(groups, group_events, out_dir, previous_index)
    events.extend(group_events)
    locations = index_source_locations(package, groups)
    paths = {kind: data.get("path", kind) for kind, data in package.get("sources", {}).items()}

    # Clean stale legacy files from the top-level output directory.
    for stale in ("cache.md", "ai_prompt.md", "summary.json", "analysis.md"):
        stale_path = out_dir / stale
        if stale_path.exists():
            stale_path.unlink()
    index_groups: list[dict[str, Any]] = []
    for group, previous in zip(groups, previous_groups):
        group_dir = out_dir / group["id"]
        group_dir.mkdir(parents=True, exist_ok=True)
        # Only migrate directories whose input identity was verified above.
        for stale_name in ("cache.md", "ai_prompt.md", "analysis.md", "summary.json"):
            stale_child = group_dir / stale_name
            if stale_child.exists():
                stale_child.unlink()
        analysis_path = group_dir / "anr_analysis.md"
        logcat_path = group_dir / "logcat.txt"
        logcat_lines = group.get("logcat", {}).get("lines", [])
        logcat_path.write_text(("\n".join(logcat_lines) + "\n") if logcat_lines else "", encoding="utf-8")
        group_for_render = _with_logcat_artifact_reference(group, logcat_path.name)
        group_for_render["reconstructionArtifactFilename"] = "anr_reconstruction.md"
        artifact_paths = {
            "analysis": str(analysis_path),
            "logcat": str(logcat_path),
        }
        # Keep generated workspaces focused on evidence and analysis slots.
        # The reusable analysis instructions live in docs/anr-ai-analysis-guide.md
        # and are printed by the script entrypoint instead of being duplicated
        # before every ``ANR AI Context Cache`` document.
        existing = _read_existing_analyses(analysis_path) if analysis_path.exists() else {}
        _preserved_analysis_revision(group, previous, existing)
        group_strategy = ANR_TYPE_STRATEGIES.get((group.get("strategy") or {}).get("anrType"), strategy)
        group_resolved = _resolve_options(AiContextOptions(
            out_dir=out_dir,
            event_before_seconds=options.event_before_seconds,
            logcat_before_seconds=options.logcat_before_seconds,
            logcat_after_seconds=options.logcat_after_seconds,
            meminfo_before_seconds=options.meminfo_before_seconds,
            meminfo_after_seconds=options.meminfo_after_seconds,
            group_tolerance_seconds=options.group_tolerance_seconds,
            package_name=options.package_name,
            anr_type=options.anr_type,
            build_ess=options.build_ess,
            delta_t_normalized=options.delta_t_normalized,
        ), group_strategy)
        anr_analysis_md = _render_cache_markdown(
            package,
            [group_for_render],
            group_resolved,
            group_strategy,
            include_analysis_slots=True,
        )
        if existing:
            anr_analysis_md = _merge_analyses(anr_analysis_md, existing)
        analysis_slots = _analysis_slot_statuses_from_text(anr_analysis_md)
        analysis_path.write_text(anr_analysis_md + "\n", encoding="utf-8")
        reconstruction = build_reconstruction(
            group, source_paths=paths, source_locations=locations, ai_analyses=existing,
            artifact_texts={"anr_analysis.md": anr_analysis_md, "logcat.txt": "\n".join(logcat_lines)},
        )
        reconstruction.update(_group_identity_metadata(group))
        for warning in group.get("analysisWarnings", []):
            if warning not in reconstruction["warnings"]:
                reconstruction["warnings"].append(warning)
        artifact_paths.update(write_reconstruction_artifacts(reconstruction, group_dir))
        if resolved.build_ess:
            ess_path = group_dir / "evidence.jsonl"
            write_ess_jsonl(build_ess_from_ai_context_result([group]), ess_path)
            artifact_paths["evidenceSlices"] = str(ess_path)
        if resolved.delta_t_normalized:
            time_path = group_dir / "time_normalized.json"
            time_path.write_text(json.dumps({kind: [asdict(line) for line in values] for kind, values in compute_delta_t_for_group(group).items()}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            artifact_paths["timeNormalized"] = str(time_path)
        index_groups.append({
            "id": group["id"],
            "anchor": group.get("anchor"),
            **_group_identity_metadata(group),
            "fallbackUsed": group.get("fallbackUsed", False),
            "strategy": group.get("strategy"),
            "relatedGroups": group.get("relatedGroups", []),
            "completeness": group["completeness"],
            "rootCausePatternHints": group.get("rootCausePatternHints", []),
            "rootCausePatternHintDetails": group.get("rootCausePatternHintDetails", []),
            "analysisSlots": analysis_slots,
            "analysisComplete": all(status == "filled" for status in analysis_slots.values()),
            "deliveryReadiness": {"status": "blocked", "reason": "REPORT_REQUIRES_VALIDATION"},
            "warningCount": _group_warning_count(group),
            "artifactPaths": artifact_paths,
            "anrManager": {
                "anchor": group.get("anrManager", {}).get("anchor"),
                "metadata": group.get("anrManager", {}).get("metadata", {}),
            },
        })

    events.append(_event("cache_rendered", "completed", groupCount=len(groups)))
    events.append(_event("prompt_generated", "completed", groupCount=len(groups)))
    index_path = out_dir / "index.json"
    index = {
        "packageId": package.get("package_id"),
        "strategy": _strategy_summary(strategy),
        "artifactPaths": {"index": str(index_path)},
        "groupCount": len(groups),
        "events": events,
        "groups": index_groups,
    }
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return index

def _single_group_summary(result: AiContextResult, group: dict[str, Any], artifact_paths: dict[str, str]) -> dict[str, Any]:
    return {
        "packageId": result.package_id,
        "strategy": result.strategy,
        "artifactPaths": artifact_paths,
        "groupCount": 1,
        "events": [
            event
            for event in result.events
            if event.get("details", {}).get("groupId") in {None, group["id"]}
        ],
        "groups": [
            {
                "id": group["id"],
                "anchor": group.get("anchor"),
                **_group_identity_metadata(group),
                "fallbackUsed": group.get("fallbackUsed", False),
                "strategy": group.get("strategy"),
                "rootCausePatternHints": group.get("rootCausePatternHints", []),
                "completeness": group["completeness"],
            }
        ],
    }


def _group_identity_metadata(group: dict[str, Any]) -> dict[str, Any]:
    return {
        key: copy.deepcopy(group[key])
        for key in ("inputIdentity", "evidenceRevision", "analysisRevision", "analysisWarnings")
        if key in group
    }


def _json_digest(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _identity_digest(identity: dict[str, Any]) -> str:
    normalized = copy.deepcopy(identity)
    anchor = normalized.get("anchor")
    if isinstance(anchor, dict) and isinstance(anchor.get("line"), str):
        anchor["line"] = _anchor_dedupe_key(anchor["line"])
    return _json_digest(normalized)


def _input_identity(package_id: str | None, package_name: str | None, anchor: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "packageId": package_id,
        "packageName": package_name,
        "anchor": {key: anchor.get(key) for key in ("sourceKind", "timestamp", "line")} if anchor else None,
    }


def _prepare_group_identities(package: dict[str, Any], groups: list[dict[str, Any]], options: AiContextOptions) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    for group in groups:
        anchor = group.get("anchor")
        identity = _input_identity(package.get("package_id"), (anchor or {}).get("packageName") or options.package_name, anchor)
        if not anchor:
            identity.update({key: group.get(key) for key in ("inferredAnrTime", "inferredAnrTimeSource")})
        digest = _identity_digest(identity)
        # Nearby duplicate collapse runs first; identical interleaved rows at
        # the same timestamp must not become additional incidents either.
        if digest in unique:
            continue
        unique[digest] = group
        counts[group["id"]] = counts.get(group["id"], 0) + 1
        group["inputIdentity"] = identity
        evidence = {key: group.get(key) for key in (
            "anchor", "inferredAnrTime", "inferredAnrTimeSource", "strategy", "trace", "eventLog", "logcat",
            "kernelLog", "anrManager", "meminfo", "completeness", "rootCausePatternHints", "rootCausePatternHintDetails",
        )}
        evidence["sourcePaths"] = {kind: source.get("path", kind) for kind, source in package.get("sources", {}).items()}
        group["evidenceRevision"] = _json_digest(evidence)
        group["analysisRevision"] = {"evidenceRevision": group["evidenceRevision"], "status": "pending"}
    for digest, group in unique.items():
        if counts[group["id"]] > 1:
            group["id"] = f"{group['id']}-{digest[:16]}"
    return list(unique.values())


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _legacy_input_identity(package_id: Any, anchor: Any) -> dict[str, Any] | None:
    if not isinstance(package_id, str) or package_id.lower() in {"", "unknown", "none"} or not isinstance(anchor, dict):
        return None
    if not all(isinstance(anchor.get(key), str) and anchor[key] for key in ("sourceKind", "timestamp", "line")):
        return None
    package_name = anchor.get("packageName") or package_name_from_am_anr_line(anchor["line"])
    return _input_identity(package_id, package_name, anchor)


def _legacy_markdown_identity(directory: Path) -> dict[str, Any] | None:
    try:
        text = (directory / "anr_analysis.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    # Read only generated metadata before the first evidence/AI section.
    metadata, separator, header = text.partition(f"\n## {directory.name}\n")
    if not separator:
        return None
    header = header.split("\n### Trace", 1)[0].split("\n```", 1)[0].split("<!-- AI_ANALYSIS_SLOT:", 1)[0]
    package = re.search(r"^- Package: `([^`]+)`$", metadata, re.MULTILINE)
    anchor = {}
    for label, key in (("Source", "sourceKind"), ("Timestamp", "timestamp"), ("Line", "line")):
        match = re.search(rf"^- {label}: `(.+)`$", header, re.MULTILINE)
        if match:
            anchor[key] = match.group(1)
    return _legacy_input_identity(package.group(1) if package else None, anchor)


def _existing_group_state(directory: Path, index: dict[str, Any], identity: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    if directory.is_symlink() or not directory.is_dir():
        return False, {}
    entries = [entry for entry in index.get("groups", []) if isinstance(entry, dict) and entry.get("id") == directory.name]
    report = _read_json_object(directory / "anr_reconstruction.json")
    identities = []
    metadata = [(entry, index.get("packageId")) for entry in entries]
    metadata.append((report, report.get("packageId")))
    for value, package_id in metadata:
        stored = value.get("inputIdentity")
        if isinstance(stored, dict):
            identities.append(stored)
        else:
            legacy = _legacy_input_identity(package_id, value.get("anchor"))
            if legacy:
                identities.append(legacy)
    legacy = _legacy_markdown_identity(directory)
    if legacy:
        identities.append(legacy)
    matches = bool(identities) and all(_identity_digest(stored) == _identity_digest(identity) for stored in identities)
    previous = {**(entries[0] if entries else {}), **report} if matches else {}
    return matches, previous


def _resolve_artifact_group_ids(
    groups: list[dict[str, Any]], events: list[dict[str, Any]], out_dir: Path, index: dict[str, Any],
) -> list[dict[str, Any]]:
    previous_groups = []
    replacements = {}
    reserved: set[str] = set()
    for group in groups:
        original_id = group["id"]
        digest = _identity_digest(group["inputIdentity"])
        candidates = [original_id, f"{original_id}-{digest[:16]}"]
        collision = 0
        available = None
        previous = {}
        # Prefer an existing same-identity directory even if the plain ID is
        # now free. The index may describe another input's most recent run.
        while True:
            matched = None
            for candidate in candidates:
                if candidate in reserved:
                    continue
                directory = out_dir / candidate
                matches, state = _existing_group_state(directory, index, group["inputIdentity"])
                if matches:
                    matched, previous = candidate, state
                    break
                if available is None and not directory.exists() and not directory.is_symlink():
                    available = candidate
            if matched is not None or available is not None:
                group["id"] = matched or available
                break
            # A fully occupied hash path is still not permission to overwrite.
            collision += 1
            candidates = [f"{original_id}-{digest}-{collision}"]
        reserved.add(group["id"])
        replacements[original_id] = group["id"]
        previous_groups.append(previous)
    for event in events:
        details = event.get("details", {})
        if details.get("groupId") in replacements:
            details["groupId"] = replacements[details["groupId"]]
    return previous_groups


def _preserved_analysis_revision(group: dict[str, Any], previous: dict[str, Any], analyses: dict[str, str]) -> None:
    if not analyses:
        return
    revision = previous.get("analysisRevision")
    baseline = revision.get("evidenceRevision") if isinstance(revision, dict) else previous.get("evidenceRevision")
    current = group["evidenceRevision"]
    group["analysisRevision"] = {"evidenceRevision": baseline, "status": "unverified"}
    group["analysisRevision"]["analysisDigest"] = analysis_digest(analyses)
    if baseline != current:
        group["analysisRevision"]["status"] = "stale" if baseline else "unknown"
        group["analysisWarnings"] = [{
            "code": "ai-evidence-revision-changed" if baseline else "ai-evidence-revision-unknown",
            "message": (
                f"Preserved AI text was not revalidated against current evidence revision {current}; "
                f"its previous evidence revision is {baseline or 'unknown'}. "
                "It remains an unverified candidate, not a newly observed fact."
            ),
        }]


def _group_warning_count(group: dict[str, Any]) -> int:
    return sum(
        len(group.get(section, {}).get("warnings", []))
        for section in ("trace", "eventLog", "logcat", "anrManager", "meminfo")
    ) + len(group.get("analysisWarnings", []))


def _with_logcat_artifact_reference(group: dict[str, Any], filename: str) -> dict[str, Any]:
    """Return a shallow render copy that points Markdown to external logcat evidence."""

    rendered = dict(group)
    logcat = dict(group.get("logcat", {}))
    logcat["artifactFilename"] = filename
    rendered["logcat"] = logcat
    return rendered


def _resolve_options(options: AiContextOptions, strategy: AnrTypeStrategy) -> AiContextOptions:
    return AiContextOptions(
        out_dir=options.out_dir,
        event_before_seconds=options.event_before_seconds if options.event_before_seconds is not None else strategy.event_before_seconds,
        logcat_before_seconds=options.logcat_before_seconds if options.logcat_before_seconds is not None else strategy.logcat_before_seconds,
        logcat_after_seconds=options.logcat_after_seconds if options.logcat_after_seconds is not None else strategy.logcat_after_seconds,
        meminfo_before_seconds=options.meminfo_before_seconds,
        meminfo_after_seconds=options.meminfo_after_seconds,
        group_tolerance_seconds=options.group_tolerance_seconds if options.group_tolerance_seconds is not None else strategy.group_tolerance_seconds,
        package_name=options.package_name,
        anr_type=strategy.anr_type,
        build_ess=options.build_ess,
        delta_t_normalized=options.delta_t_normalized,
    )


def _enrich_optional_evidence(group: dict[str, Any], options: AiContextOptions) -> None:
    if options.build_ess:
        group["evidenceSlices"] = [asdict(item) for item in build_ess_from_ai_context_result([group])]
    if options.delta_t_normalized:
        group["timeNormalized"] = {kind: [asdict(item) for item in values] for kind, values in compute_delta_t_for_group(group).items()}


def _resolve_group_strategy(
    anchor: dict[str, Any],
    anrmanager_summary: dict[str, Any] | None,
    fallback_strategy: AnrTypeStrategy,
    explicit_anr_type: str | None,
) -> AnrTypeStrategy:
    """Resolve the ANR type strategy for one anchor group.

    Explicit ``--anr-type`` always wins. Otherwise, classify this group's own
    anchor line (and AnrManager reason if needed) so mixed or noisy multi-ANR
    bugreports do not collapse every group to ``unknown``.
    """
    if explicit_anr_type:
        return fallback_strategy
    classified = classify_anr_reason(anchor.get("line"))
    if classified == "unknown" and anrmanager_summary:
        classified = classify_anr_reason(anrmanager_summary.get("anrReason"))
    if classified != "unknown":
        return strategy_for_anr_type(classified, fallback=fallback_strategy)
    return fallback_strategy


def _build_groups(
    package: dict[str, Any],
    options: AiContextOptions,
    strategy: AnrTypeStrategy,
    *,
    explicit_anr_type: str | None = None,
    raw_options: AiContextOptions | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    sources = package.get("sources", {})
    events: list[dict[str, Any]] = []
    anchors = _event_anchors(sources.get("event_log", {}).get("content", ""), options.package_name)
    fallback_used = False
    if not anchors and not options.package_name:
        fallback_used = True
        anchors = _fallback_anchors(sources, options.package_name, strategy)
    if not anchors:
        trace = _trace_context(sources.get("trace"), None, package_name=options.package_name)
        inferred_anr_dt = _trace_selected_timestamp(trace)
        warning = (
            {"code": "target-am-anr-not-found", "message": f"No EventLog am_anr line matched package `{options.package_name}`."}
            if options.package_name
            else {"code": "missing-anchor", "message": "No ANR anchor was found."}
        )
        root_cause_hints = _root_cause_pattern_hints_for_group(
            trace,
            [],
            [],
            [],
            None,
            [],
        )
        group = {
            "id": _unanchored_group_id(inferred_anr_dt),
            "anchor": None,
            "inferredAnrTime": timestamp_to_raw(inferred_anr_dt) if inferred_anr_dt else None,
            "inferredAnrTimeSource": "trace" if inferred_anr_dt else None,
            "fallbackUsed": fallback_used,
            "strategy": _strategy_summary(strategy),
            "rootCausePatternHints": root_cause_hints,
            "rootCausePatternHintDetails": root_cause_hint_details(root_cause_hints),
            "trace": trace,
            "eventLog": {"lines": [], "warnings": [warning]},
            "logcat": {"lines": [], "warnings": [warning]},
            "completeness": _completeness(sources, trace.get("lines", []), [], None),
        }
        _prepare_group_identities(package, [group], options)
        events.extend(_group_step_events(group))
        return [group], events

    anchors = _collapse_nearby_anchors(anchors, options.group_tolerance_seconds)
    groups = []
    # Anchor-independent work hoisted out of the per-anchor loop.  Trace
    # preprocessing is shared via cache, and logcat timestamp-window filtering
    # is done as a single streaming pass over the source text instead of
    # materializing a large (timestamp, line) tuple table.
    trace_preprocess_cache: dict[Any, Any] = {}
    kernel_log_content = sources.get("kernel_log", {}).get("content", "")
    kernel_log_lines = list(iter_text_lines(kernel_log_content)) if kernel_log_content else []
    logcat_content = sources.get("logcat", {}).get("content", "")
    effective_package_names = [options.package_name or anchor.get("packageName") for anchor in anchors]
    anrmanager_results = [
        filter_logcat_anrmanager_block(
            sources.get("logcat", {}),
            SourceFilterContext(anchor_dt=anchor["timestamp"], package_name=effective_package_names[index]),
            SourceFilterOptions(package_name=effective_package_names[index]),
        )
        for index, anchor in enumerate(anchors)
    ]
    anrmanager_summaries = [
        parse_anrmanager_block(result.lines) if result.lines else None
        for result in anrmanager_results
    ]
    group_strategies = [
        _resolve_group_strategy(anchor, anrmanager_summaries[index], strategy, explicit_anr_type)
        for index, anchor in enumerate(anchors)
    ]
    group_options_list = [
        _resolve_options(raw_options, group_strategies[index]) if raw_options is not None else options
        for index in range(len(anchors))
    ]
    logcat_results = filter_timestamp_windows(
        logcat_content,
        [
            (
                anchor["timestamp"],
                LogFilterSpec(
                    source_kind="logcat",
                    before_seconds=group_options_list[index].logcat_before_seconds,
                    after_seconds=group_options_list[index].logcat_after_seconds,
                    include_patterns=group_strategies[index].logcat_patterns,
                    package_name=effective_package_names[index],
                    package_filter_scope="system_or_package",
                ),
                "logcat-ai-context",
            )
            for index, anchor in enumerate(anchors)
        ],
    )
    kernel_results = filter_timestamp_windows(
        kernel_log_content,
        [(anchor["timestamp"], LogFilterSpec(
            source_kind="kernel_log", before_seconds=group_options_list[index].logcat_before_seconds,
            after_seconds=group_options_list[index].logcat_after_seconds,
            include_patterns=default_patterns_for_source("kernel_log"),
        ), "kernel-reconstruction-context") for index, anchor in enumerate(anchors)],
    )
    anrmanager_pre_context_anchors = [
        _anrmanager_pre_context_anchor(result.metadata)
        for result in anrmanager_results
    ]
    anrmanager_pre_contexts = timestamped_context_before_windows(
        logcat_content,
        anrmanager_pre_context_anchors,
        ANRMANAGER_PRE_CONTEXT_SECONDS,
    )

    for index, anchor in enumerate(anchors):
        anchor_dt = anchor["timestamp"]
        effective_package_name = effective_package_names[index]
        group_strategy = group_strategies[index]
        group_options = group_options_list[index]
        event_lines, event_warnings = _event_window(sources.get("event_log", {}).get("content", ""), anchor, group_options, group_strategy)
        trace = _trace_context(sources.get("trace"), anchor_dt, package_name=effective_package_name, cache=trace_preprocess_cache)
        logcat_result = logcat_results[index]

        # Extract the AnrManager diagnostic block (memory pressure, CPU usage,
        # AnrDumpRecord, addErrorToDropBox) for the target or inferred package.
        # Merge raw logcat context immediately preceding the selected
        # AnrManager dump, then the AnrManager block, then the generic
        # signal-filtered anchor window.  The generic window is intentionally
        # pattern/package-filtered, so without this explicit pre-context slice
        # ordinary framework/vendor lines in the 12s before AnrManager can be
        # lost even though they explain the dump trigger.
        anrmanager_result = anrmanager_results[index]
        anrmanager_lines = anrmanager_result.lines
        anrmanager_pre_context_anchor = anrmanager_pre_context_anchors[index]
        anrmanager_pre_context_lines = anrmanager_pre_contexts[index]
        anrmanager_summary = anrmanager_summaries[index]
        meminfo_result = filter_meminfo_source(
            sources.get("meminfo", {}),
            SourceFilterContext(anchor_dt=anchor_dt, package_name=effective_package_name),
            MeminfoFilterOptions(
                package_name=effective_package_name,
                high_processes=_top_process_names_from_anrmanager(anrmanager_summary),
                high_pids=_top_pids_from_anrmanager(anrmanager_summary),
                top_n=5,
                include_all_snapshots=False,
                window_before_seconds=options.meminfo_before_seconds if options.meminfo_before_seconds is not None else 5,
                window_after_seconds=options.meminfo_after_seconds if options.meminfo_after_seconds is not None else 5,
            ),
        ) if sources.get("meminfo", {}).get("content") else None
        merged_logcat_lines = _dedupe_lines(
            anrmanager_pre_context_lines,
            anrmanager_lines,
            logcat_result.lines,
        )
        logcat_metadata = {
            "anrManagerPreContextSeconds": ANRMANAGER_PRE_CONTEXT_SECONDS,
            "anrManagerPreContextAnchor": timestamp_to_raw(anrmanager_pre_context_anchor) if anrmanager_pre_context_anchor else None,
            "anrManagerPreContextRetainedLineCount": len(anrmanager_pre_context_lines),
        }

        # Cross-source confidence fusion: promote trace/AnrManager hints
        # whose findings are corroborated by logcat / event_log / kernel
        # log signals (e.g. MAIN_BINDER_WAIT_REPLY + "Slow binder
        # transaction" -> critical) and correlate active binder_logs edges
        # with peer process trace stacks.
        anchor_pid_match = re.search(r"\bam_anr\s*:\s*\[\s*\d+\s*,\s*(\d+)\s*,", anchor.get("line") or "")
        target_pid = (
            (trace.get("metadata") or {}).get("pid")
            or (anrmanager_summary or {}).get("anrPid")
            or (anchor_pid_match.group(1) if anchor_pid_match else None)
        )
        main_sys_tid = (
            ((trace.get("metadata") or {}).get("mainThread") or {}).get("sysTid")
            or target_pid
        )
        dumpsys_summary = build_dumpsys_summary(
            sources,
            target_package=effective_package_name,
            target_pid=target_pid,
        )
        binder_correlations = correlate_binder_transactions(
            (dumpsys_summary or {}).get("binder"),
            target_pid=target_pid,
            main_sys_tid=main_sys_tid,
            companion_traces=trace.get("companionProcessTraces"),
            raw_trace_content=(sources.get("trace") or {}).get("content"),
        )
        if binder_correlations and dumpsys_summary is not None:
            dumpsys_summary["binderCorrelations"] = binder_correlations
        if trace.get("traceHints") or binder_correlations:
            trace["traceHints"] = fuse_cross_source_evidence(
                list(trace.get("traceHints") or []),
                logcat_text="\n".join(merged_logcat_lines),
                event_log_text="\n".join(event_lines),
                kernel_log_text=kernel_log_content,
                anrmanager_summary=anrmanager_summary,
                target_package=effective_package_name,
                target_pid=target_pid,
                binder_correlations=binder_correlations,
            )
        sync_barrier_hint = _detect_sync_barrier_hint(
            trace,
            merged_logcat_lines,
            dumpsys_summary,
        )
        if sync_barrier_hint is not None:
            trace.setdefault("traceHints", []).append(sync_barrier_hint)

        root_cause_hints = _root_cause_pattern_hints_for_group(
            trace,
            event_lines,
            merged_logcat_lines,
            kernel_log_lines,
            anrmanager_summary,
            meminfo_result.lines if meminfo_result else [],
        )
        dumpsys_obs = extract_dumpsys_observation_lines(dumpsys_summary)

        group = {
            "id": _group_id(anchor_dt),
            "anchor": {
                "sourceKind": anchor["sourceKind"],
                "timestamp": timestamp_to_raw(anchor_dt),
                "line": anchor["line"],
                "packageName": effective_package_name,
            },
            "fallbackUsed": fallback_used or anchor.get("fallback", False),
            "strategy": _strategy_summary(group_strategy),
            "rootCausePatternHints": root_cause_hints,
            "rootCausePatternHintDetails": root_cause_hint_details(root_cause_hints),
            "trace": trace,
            "eventLog": {"lines": event_lines, "warnings": event_warnings},
            "logcat": {"lines": merged_logcat_lines, "warnings": logcat_result.warnings, "metadata": logcat_metadata},
            "kernelLog": {"lines": kernel_results[index].lines, "warnings": kernel_results[index].warnings},
            "anrManager": {
                "lines": anrmanager_lines,
                "warnings": anrmanager_result.warnings,
                "anchor": anrmanager_result.metadata.get("matchedAnchor"),
                "metadata": anrmanager_result.metadata,
                "summary": anrmanager_summary,
            },
            "meminfo": {
                "lines": meminfo_result.lines if meminfo_result else [],
                "warnings": meminfo_result.warnings if meminfo_result else [],
                "metadata": meminfo_result.metadata if meminfo_result else {},
            },
            "dumpsysSummary": dumpsys_summary,
            "completeness": _completeness(sources, trace.get("lines", []), merged_logcat_lines, event_lines, meminfo_result.lines if meminfo_result else []),
        }
        for obs_key, obs_lines in dumpsys_obs.items():
            group[obs_key] = {"lines": obs_lines, "warnings": []}
        groups.append(group)
    groups = _prepare_group_identities(package, groups, options)
    _link_cascade_related_groups(groups)
    events.append(_event("grouped", "completed", groupCount=len(groups), fallbackUsed=fallback_used))
    for group in groups:
        events.extend(_group_step_events(group))
    return groups, events


def _root_cause_pattern_hints_for_group(
    trace: dict[str, Any],
    event_lines: list[str],
    logcat_lines: list[str],
    kernel_lines: list[str],
    anrmanager_summary: dict[str, Any] | None,
    meminfo_lines: list[str],
) -> list[str]:
    structured_hints = list(trace.get("deadlockHints", []) or [])
    structured_hints.extend(trace.get("traceHints", []) or [])
    if anrmanager_summary:
        structured_hints.extend(anrmanager_summary.get("derivedHints", []) or [])
    return merge_root_cause_pattern_hints(
        infer_root_cause_pattern_hints_from_ids(structured_hints),
        infer_root_cause_pattern_hints_from_texts(
            [
                "\n".join(trace.get("lines", []) or []),
                "\n".join(event_lines),
                "\n".join(logcat_lines),
                "\n".join(kernel_lines),
                "\n".join(meminfo_lines),
            ]
        ),
    )


def _group_step_events(group: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _event("trace_filtered", "completed", groupId=group["id"], retainedLineCount=len(group["trace"].get("lines", [])), warningCount=len(group["trace"].get("warnings", []))),
        _event("event_log_filtered", "completed", groupId=group["id"], retainedLineCount=len(group["eventLog"].get("lines", [])), warningCount=len(group["eventLog"].get("warnings", []))),
        _event("logcat_filtered", "completed", groupId=group["id"], retainedLineCount=len(group["logcat"].get("lines", [])), warningCount=len(group["logcat"].get("warnings", []))),
        _event("meminfo_filtered", "completed", groupId=group["id"], retainedLineCount=len(group.get("meminfo", {}).get("lines", [])), warningCount=len(group.get("meminfo", {}).get("warnings", []))),
        _event("completeness_checked", "completed", groupId=group["id"], complete=group["completeness"].get("complete")),
    ]


def _anrmanager_pre_context_anchor(metadata: dict[str, Any]) -> datetime | None:
    """Prefer the AnrManager block start as the raw-log context anchor."""

    for key in ("blockStartTimestamp", "anchorTimestamp"):
        value = metadata.get(key)
        if isinstance(value, str):
            parsed = parse_log_timestamp(value)
            if parsed is not None:
                return parsed
    return None


def _dedupe_lines(*line_groups: list[str]) -> list[str]:
    """Merge line groups while preserving first occurrence order."""

    merged: list[str] = []
    seen: set[str] = set()
    for group in line_groups:
        for line in group:
            normalized = line.strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            merged.append(normalized)
    return merged


def _top_process_names_from_anrmanager(summary: dict[str, Any] | None, limit: int = 5) -> tuple[str, ...]:
    if not summary:
        return ()
    names: list[str] = []
    seen: set[str] = set()
    for proc in summary.get("highCpuProcessesOver90") or []:
        name = proc.get("processName")
        if name and str(name) not in seen:
            names.append(str(name))
            seen.add(str(name))
    for proc in (summary.get("cpuTopProcesses") or [])[:limit]:
        name = proc.get("processName")
        if name and str(name) not in seen:
            names.append(str(name))
            seen.add(str(name))
    return tuple(names)


def _top_pids_from_anrmanager(summary: dict[str, Any] | None, limit: int = 5) -> tuple[int, ...]:
    if not summary:
        return ()
    pids: list[int] = []
    seen: set[int] = set()
    for proc in summary.get("highCpuProcessesOver90") or []:
        pid = proc.get("pid")
        if pid is not None and int(pid) not in seen:
            pids.append(int(pid))
            seen.add(int(pid))
    for proc in (summary.get("cpuTopProcesses") or [])[:limit]:
        pid = proc.get("pid")
        if pid is not None and int(pid) not in seen:
            pids.append(int(pid))
            seen.add(int(pid))
    return tuple(pids)


def _event(step: str, status: str, **details: Any) -> dict[str, Any]:
    return {"step": step, "status": status, "details": details}


def _collapse_nearby_anchors(anchors: list[dict[str, Any]], tolerance_seconds: int) -> list[dict[str, Any]]:
    if not anchors:
        return []
    ordered = sorted(anchors, key=lambda anchor: anchor["timestamp"])
    collapsed = [ordered[0]]
    tolerance = timedelta(seconds=tolerance_seconds)
    for anchor in ordered[1:]:
        previous = collapsed[-1]
        if (
            anchor["timestamp"] - previous["timestamp"] <= tolerance
            and anchor.get("dedupeKey")
            and anchor.get("dedupeKey") == previous.get("dedupeKey")
        ):
            continue
        collapsed.append(anchor)
    return collapsed


def _event_anchors(content: str, package_name: str | None) -> list[dict[str, Any]]:
    anchors = []
    for index, line in enumerate(iter_text_lines(content)):
        if "am_anr" not in line.lower():
            continue
        if package_name and package_name not in line:
            continue
        ts = parse_log_timestamp(line)
        if ts is None:
            continue
        inferred_package_name = package_name_from_am_anr_line(line)
        anchors.append({
            "sourceKind": "event_log",
            "timestamp": ts,
            "line": line.strip(),
            "lineIndex": index,
            "dedupeKey": _anchor_dedupe_key(line),
            "packageName": package_name or inferred_package_name,
        })
    return anchors


def _fallback_anchors(sources: dict[str, Any], package_name: str | None, strategy: AnrTypeStrategy) -> list[dict[str, Any]]:
    predicates = strategy.fallback_anchor_patterns
    for source_kind in TIME_ANCHOR_PRECEDENCE:
        if source_kind == "event_log":
            continue
        source = sources.get(source_kind)
        if not source:
            continue
        anchors = []
        for index, line in enumerate(iter_text_lines(source.get("content", ""))):
            if package_name and package_name not in line:
                continue
            ts = parse_log_timestamp(line)
            if ts is None:
                continue
            lower = line.lower()
            if any(pattern in lower for pattern in predicates.get(source_kind, ())):
                anchors.append({
                    "sourceKind": source_kind,
                    "timestamp": ts,
                    "line": line.strip(),
                    "lineIndex": index,
                    "fallback": True,
                    "dedupeKey": _anchor_dedupe_key(line),
                })
        if anchors:
            return anchors
    return []


def _anchor_dedupe_key(line: str) -> str:
    without_ts = re.sub(r"\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3}", "", line)
    return re.sub(r"\s+", " ", without_ts).strip().lower()


def _event_window(content: str, anchor: dict[str, Any], options: AiContextOptions, strategy: AnrTypeStrategy) -> tuple[list[str], list[dict[str, str]]]:
    if not content:
        return [], [{"code": "missing-event-log", "message": "EventLog source is missing."}]
    # EventLog filtering follows docs/hermes-gemma-algorithm-design.md: anchor on the target
    # ``am_anr`` line, then retain every documented EventLog tag in the
    # preceding 12s window.  The package filter applies to anchor discovery,
    # not to contextual pre-window lines, because lifecycle/focus evidence may
    # belong to system_server, the next app, or other processes.
    result = filter_known_anchor_window(
        content,
        anchor_line=anchor["line"],
        anchor_dt=anchor["timestamp"],
        anchor_line_index=anchor.get("lineIndex"),
        spec=LogFilterSpec(
            source_kind="event_log",
            before_seconds=options.event_before_seconds,
            include_patterns=default_patterns_for_source("event_log"),
            package_filter_scope="anchor",
        ),
    )
    return result.lines, result.warnings


def _trace_context(
    source: dict[str, Any] | None,
    anchor_dt: datetime | None,
    *,
    package_name: str | None = None,
    cache: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    if not source or not source.get("content"):
        return {
            "lines": [],
            "warnings": [{"code": "missing-trace", "message": "Trace source is missing."}],
            "metadata": {},
            "lockGraph": None,
            "deadlockHints": [],
        }
    preprocessed = preprocess_trace_content(
        source.get("content", ""),
        anchor_timestamp=timestamp_to_raw(anchor_dt) if anchor_dt else None,
        process_name=package_name,
        max_lines=120,
        cache=cache,
    )
    deadlock_hints = copy.deepcopy(preprocessed.get("deadlockHints", []) or [])
    trace_hints = copy.deepcopy(preprocessed.get("traceHints", []) or [])
    lock_graph = copy.deepcopy(preprocessed.get("lockGraph")) if preprocessed.get("lockGraph") else None
    compacted_lines = list(preprocessed.get("compactedLines", []))
    debug_store = copy.deepcopy(preprocessed.get("debugStore")) if preprocessed.get("debugStore") else None
    companion_traces = copy.deepcopy(preprocessed.get("companionProcessTraces", []) or [])
    return {
        "lines": compacted_lines,
        "warnings": [],
        "metadata": _trace_metadata(source, preprocessed, lock_graph, deadlock_hints, trace_hints, compacted_lines, anchor_dt),
        "lockGraph": lock_graph,
        "deadlockHints": deadlock_hints,
        "traceHints": trace_hints,
        "debugStore": debug_store,
        "companionProcessTraces": companion_traces,
    }


_SYNC_BARRIER_LOG_RE = re.compile(r"(?:SyncBarrier|postSyncBarrier|barrier\s*=\s*\d+|target=null\s+barrier=)", re.IGNORECASE)


def _detect_sync_barrier_hint(
    trace: dict[str, Any],
    logcat_lines: list[str],
    dumpsys_summary: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Detect suspected MessageQueue SyncBarrier leak when main is in nativePollOnce."""
    hint_ids = {h.get("id") for h in (trace.get("traceHints") or []) if isinstance(h, dict)}
    if not (hint_ids & {"NATIVE_POLL_AMBIGUOUS", "NATIVE_POLL_IDLE_LIKELY", "NATIVE_POLL_BUT_BUSY"}):
        return None
    evidence: list[str] = []
    for line in logcat_lines:
        if _SYNC_BARRIER_LOG_RE.search(line):
            evidence.append(line.strip())
            if len(evidence) >= 3:
                break
    if dumpsys_summary:
        for sec in ("window", "activity"):
            barriers = (dumpsys_summary.get(sec) or {}).get("syncBarriers") or []
            evidence.extend(barriers[:2])
    if not evidence:
        return None
    return {
        "id": "SYNC_BARRIER_SUSPECTED",
        "category": "main_block",
        "severity": "warning",
        "confidence": "strong",
        "scope": "thread",
        "anchorTid": ((trace.get("metadata") or {}).get("mainThread") or {}).get("tid"),
        "evidence": evidence[:5],
        "message": (
            "主线程停在 nativePollOnce，同时日志/dumpsys 出现 SyncBarrier 同步屏障信号："
            "需重点排查 MessageQueue 同步屏障泄漏（postSyncBarrier 未成对 removeSyncBarrier，导致同步消息被无限阻塞）。"
        ),
        "wikiRefs": ["wiki/ANR-trace文件分析.md"],
        "nextActions": [
            "核对 postSyncBarrier 与 removeSyncBarrier 的 token 是否配对释放",
            "检查主线程 Looper/ViewRootImpl 异步渲染路径是否在非主线程误操作 View 触发屏障泄漏",
        ],
    }


def _link_cascade_related_groups(groups: list[dict[str, Any]], *, max_gap_seconds: float = 15.0) -> None:
    """Link temporally adjacent ANR groups as candidate cascade pairs (e.g. scapegoat -> real hanger)."""
    parsed_dts: list[datetime | None] = []
    for group in groups:
        ts_str = (group.get("anchor") or {}).get("timestamp")
        parsed_dts.append(parse_log_timestamp(ts_str) if isinstance(ts_str, str) else None)
        group["relatedGroups"] = []
    for i, group in enumerate(groups):
        dt_i = parsed_dts[i]
        if dt_i is None:
            continue
        for j, other in enumerate(groups):
            if i == j or parsed_dts[j] is None:
                continue
            delta = (parsed_dts[j] - dt_i).total_seconds()
            if abs(delta) <= max_gap_seconds:
                group["relatedGroups"].append({
                    "groupId": other["id"],
                    "packageName": (other.get("anchor") or {}).get("packageName"),
                    "anrType": (other.get("strategy") or {}).get("anrType"),
                    "deltaSeconds": round(delta, 3),
                    "relation": "cascade_candidate",
                })


def _trace_metadata(
    source: dict[str, Any],
    preprocessed: dict[str, Any],
    lock_graph: dict[str, Any] | None,
    deadlock_hints: list[dict[str, Any]],
    trace_hints: list[dict[str, Any]],
    compacted_lines: list[str],
    anchor_dt: datetime | None,
) -> dict[str, Any]:
    """Build AI-visible structured trace metadata.

    The raw trace block remains the baseline evidence.  This metadata is a
    compact field-by-field reading aid modelled after ``ANR-trace文件分析.md``:
    it exposes thread header fields, scheduling context, stack summaries and
    owner/peer hints so the analysis can be as detailed as a manual trace read
    without forcing the model to rediscover every value from free text.
    """

    selected_dt = _first_timestamp(compacted_lines)
    delta_ms = None
    if anchor_dt and selected_dt:
        delta_ms = int((selected_dt - anchor_dt).total_seconds() * 1000)
    thread_summary = preprocessed.get("threadSummary") or {}
    return {
        "sourcePath": source.get("path", "trace"),
        "sectionCount": preprocessed.get("sectionCount"),
        "selectedSectionIndex": preprocessed.get("selectedSectionIndex"),
        "selectedSectionTimestamp": timestamp_to_raw(selected_dt) if selected_dt else None,
        "anchorTimestamp": timestamp_to_raw(anchor_dt) if anchor_dt else None,
        "selectedSectionDeltaFromAnchorMs": delta_ms,
        "processName": preprocessed.get("processName"),
        "pid": preprocessed.get("pid"),
        "mainThread": _summarize_thread(preprocessed.get("primaryThread")),
        "ownerThread": _summarize_thread(preprocessed.get("ownerThread")),
        "threadSummary": {
            "threadCount": thread_summary.get("threadCount"),
            "suspiciousThreadCount": thread_summary.get("suspiciousThreadCount"),
            "mainThreadBlocked": thread_summary.get("mainThreadBlocked"),
            "lockContentionDetected": thread_summary.get("lockContentionDetected"),
            "ownerThreadTid": thread_summary.get("ownerThreadTid"),
            "ownerThreadName": thread_summary.get("ownerThreadName"),
            "dominantBlockHint": thread_summary.get("dominantBlockHint"),
            "threadStateCounts": thread_summary.get("threadStateCounts", {}),
            "blockHintCounts": thread_summary.get("blockHintCounts", {}),
        },
        "cpuSummary": preprocessed.get("cpuSummary"),
        "binderSummary": preprocessed.get("binderSummary"),
        "renderSummary": preprocessed.get("renderSummary"),
        "suspendSummary": preprocessed.get("suspendSummary"),
        "suspiciousThreads": [_summarize_thread(thread) for thread in (preprocessed.get("suspiciousThreads", []) or [])[:5]],
        "deadlockHintCount": len(deadlock_hints),
        "deadlockCycleCount": len((lock_graph or {}).get("cycles", []) or []),
        "traceHintCount": len(trace_hints),
    }


def _first_timestamp(lines: list[str]) -> datetime | None:
    for line in lines:
        ts = parse_log_timestamp(line)
        if ts:
            return ts
    return None


def _summarize_thread(thread: dict[str, Any] | None) -> dict[str, Any] | None:
    if not thread:
        return None
    return {
        "threadName": thread.get("threadName"),
        "tid": thread.get("tid"),
        "prio": thread.get("prio"),
        "daemon": thread.get("daemon"),
        "artThreadState": thread.get("artThreadState"),
        "javaThreadState": thread.get("javaThreadState"),
        "sysTid": thread.get("sysTid"),
        "group": thread.get("group"),
        "sCount": thread.get("sCount"),
        "dsCount": thread.get("dsCount"),
        "ucsCount": thread.get("ucsCount"),
        "flags": thread.get("flags"),
        "obj": thread.get("obj"),
        "self": thread.get("self"),
        "nice": thread.get("nice"),
        "cgrp": thread.get("cgrp"),
        "sched": thread.get("sched"),
        "handle": thread.get("handle"),
        "linuxState": thread.get("linuxState"),
        "schedstat": thread.get("schedstat"),
        "schedstatParsed": thread.get("schedstatParsed"),
        "utm": thread.get("utm"),
        "stm": thread.get("stm"),
        "core": thread.get("core"),
        "hz": thread.get("hz"),
        "heldMutexes": thread.get("heldMutexes"),
        "threadState": thread.get("threadState"),
        "blockHint": thread.get("blockHint"),
        "binderCallKind": thread.get("binderCallKind"),
        "binderDriverFrame": thread.get("binderDriverFrame"),
        "renderCallKind": thread.get("renderCallKind"),
        "renderDriverFrame": thread.get("renderDriverFrame"),
        "waitObject": thread.get("waitObject"),
        "lockOwnerTid": thread.get("lockOwnerTid"),
        "heldLocks": thread.get("heldLocks"),
        "waitingLocks": thread.get("waitingLocks"),
        "nativeTopFrame": thread.get("nativeTopFrame"),
        "javaTopFrame": thread.get("javaTopFrame"),
        "looperFrame": thread.get("looperFrame"),
        "suspicionScore": thread.get("suspicionScore"),
        "suspicionReasons": thread.get("suspicionReasons"),
    }


def _completeness(
    sources: dict[str, Any],
    trace_lines: list[str],
    logcat_lines: list[str],
    event_lines: list[str] | None,
    meminfo_lines: list[str] | None = None,
) -> dict[str, Any]:
    required = {
        "trace": bool(sources.get("trace", {}).get("content")),
        "event_log": bool(sources.get("event_log", {}).get("content")),
        "logcat": bool(sources.get("logcat", {}).get("content")),
    }
    retained = {
        "trace": bool(trace_lines),
        "event_log": bool(event_lines),
        "logcat": bool(logcat_lines),
    }
    missing_sources = [kind for kind, available in required.items() if not available]
    empty_filtered = [kind for kind, has_lines in retained.items() if required.get(kind) and not has_lines]
    complete = not missing_sources and not empty_filtered
    return {
        "complete": complete,
        "missingSources": missing_sources,
        "emptyFilteredSources": empty_filtered,
        "retainedLineCounts": {
            kind: len(lines)
            for kind, lines in {
                "trace": trace_lines,
                "event_log": event_lines or [],
                "logcat": logcat_lines,
                "meminfo": meminfo_lines or [],
            }.items()
        },
    }


_ANALYSIS_SLOT_BOUNDARIES = {
    "trace": "\n### EventLog 事件日志",
    "eventlog": "\n### Logcat 系统日志",
    "logcat": "\n### 完整性检查",
    "logcat-anrmanager": "\n### 完整性检查",
    "final-anr": None,
}
_ANALYSIS_SLOT_IDS = ("trace", "eventlog", "logcat-anrmanager", "final-anr")


def _analysis_slot_body_span(text: str, slot_id: str) -> tuple[int, int] | None:
    marker = f"<!-- AI_ANALYSIS_SLOT:{slot_id} -->"
    marker_index = text.find(marker)
    if marker_index < 0:
        return None
    start = marker_index + len(marker)
    if start < len(text) and text[start] == "\n":
        start += 1
    boundary = _ANALYSIS_SLOT_BOUNDARIES.get(slot_id)
    if boundary is None:
        end = len(text)
    else:
        boundary_index = text.find(boundary, start)
        end = boundary_index if boundary_index >= 0 else len(text)
    return start, end


def _read_existing_analyses_from_text(text: str) -> dict[str, str]:
    """Extract filled AI analysis slot bodies from rendered Markdown.

    The final analysis slot is expected to contain Markdown headings such as
    ``## Timeline``.  Parsing by "next heading" would therefore drop the most
    important conclusion during regeneration.  Instead, use the known staged
    workflow boundaries between Trace/EventLog/Logcat/Final slots.
    """

    results: dict[str, str] = {}
    for slot_id in (*_ANALYSIS_SLOT_IDS, "logcat"):
        span = _analysis_slot_body_span(text, slot_id)
        if not span:
            continue
        start, end = span
        body = text[start:end].strip()
        # Check if the body is still a template (unfilled) by looking for template markers
        is_template = (
            "_Pending AI analysis" in body
            or "待 AI 分析填写" in body
            or "_请用" in body  # New template format markers
            or "_用 3-5 条 bullet 写明：ANR 类型、直接阻塞点、最可信根因链、降级/不支持方向。_" in body
            or "_列出" in body
            or "_评估" in body
            or _get_analysis_slot_template(slot_id).strip() in body
        )
        if body and not is_template:
            results[slot_id] = body
    return results


def _analysis_slot_statuses_from_text(text: str) -> dict[str, str]:
    filled = _read_existing_analyses_from_text(text)
    return {
        slot_id: "filled" if slot_id in filled else "pending"
        for slot_id in _ANALYSIS_SLOT_IDS
    }


def _read_existing_analyses(filepath: Path) -> dict[str, str]:
    """Extract existing AI analysis content from a previously generated file.

    Returns a dict mapping slot_id (e.g. ``trace``) to the analysis text
    below the ``<!-- AI_ANALYSIS_SLOT:... -->`` marker.  Slots still showing
    the pending placeholder are treated as empty.
    """
    if not filepath.exists():
        return {}
    text = filepath.read_text(encoding="utf-8")
    return _read_existing_analyses_from_text(text)


def _merge_analyses(new_content: str, existing: dict[str, str]) -> str:
    """Replace pending placeholders in *new_content* with preserved analysis text."""
    # Preserve user-filled analysis from the previous per-source layout when
    # regenerating into the fixed four-stage workflow.
    if "logcat-anrmanager" not in existing and "logcat" in existing:
        existing["logcat-anrmanager"] = existing["logcat"]
    for slot_id, body in existing.items():
        span = _analysis_slot_body_span(new_content, slot_id)
        if not span:
            continue
        start, end = span
        new_content = new_content[:start] + body.rstrip() + "\n\n" + new_content[end:].lstrip("\n")
    return new_content


def _render_cache_markdown(
    package: dict[str, Any],
    groups: list[dict[str, Any]],
    options: AiContextOptions,
    strategy: AnrTypeStrategy,
    *,
    include_analysis_slots: bool = False,
    document_title: str = "ANR AI Context Cache",
) -> str:
    lines = [
        f"# {document_title}",
        "",
    ]
    if include_analysis_slots:
        lines.extend([
            "## 分析位置指南",
            "- Trace 专项分析：填写本文件中的 `#### AI Analysis — Trace 堆栈`。",
            "- EventLog 专项分析：填写本文件中的 `#### AI Analysis — EventLog 事件日志`。",
            "- Logcat/AnrManager 专项分析：读取同目录 `logcat.txt` 后，填写 `#### AI Analysis — Logcat / AnrManager`。",
            "- 最终综合分析：填写本文件中的 `#### AI Analysis — 最终 ANR 综合分析`，并追加结构化 JSON 尾部。",
            "- 详细分析规范：`docs/anr-ai-analysis-guide.md`（命令输出会提示完整路径）。",
            "",
        ])
    lines.extend([
        "## 运行元数据",
        f"- Package: `{package.get('package_id', 'unknown')}`",
        f"- ANR type strategy: `{strategy.anr_type}` ({strategy.label})",
        f"- Event window: `{options.event_before_seconds}s-before/0s-after`",
        f"- Logcat window: `{options.logcat_before_seconds}s-before/{options.logcat_after_seconds}s-after`",
        f"- Group tolerance: `{options.group_tolerance_seconds}s`",
        f"- Package filter: `{options.package_name or 'none'}`",
        "",
    ])
    for group in groups:
        anchor = group.get("anchor")
        title = group["id"]
        lines.extend([f"## {title}", ""])
        if group.get("reconstructionArtifactFilename"):
            lines.extend(["- 独立过程重建：[anr_reconstruction.md](anr_reconstruction.md)。填写四个分析槽位后运行 `python3 scripts/reconstruct_anr.py <当前 ANR 目录>` 更新；原分析槽位不变。", ""])
        if anchor:
            lines.extend([
                "### 锚点",
                f"- Source: `{anchor['sourceKind']}`",
                f"- Timestamp: `{anchor['timestamp']}`",
                f"- Line: `{anchor['line']}`",
                f"- Fallback anchor: `{group.get('fallbackUsed', False)}`",
                f"- Strategy: `{group.get('strategy', {}).get('anrType', strategy.anr_type)}`",
            ])
            _append_root_cause_pattern_hint_section(lines, group.get("rootCausePatternHintDetails", []))
            _append_related_groups_section(lines, group.get("relatedGroups", []))
            lines.append("")
        else:
            lines.extend(["### 锚点", "- 未找到匹配的 EventLog `am_anr` 锚点。"])
            if group.get("inferredAnrTime"):
                lines.extend([
                    f"- Inferred ANR time: `{group['inferredAnrTime']}` (source: `{group.get('inferredAnrTimeSource', 'unknown')}`)",
                    "- Folder id uses this inferred ANR time to avoid a timeless `anr-unanchored` directory.",
                ])
            _append_root_cause_pattern_hint_section(lines, group.get("rootCausePatternHintDetails", []))
            _append_related_groups_section(lines, group.get("relatedGroups", []))
            lines.append("")
        _append_deadlock_section(lines, group["trace"].get("lockGraph"), group["trace"].get("deadlockHints", []))
        _append_trace_hints_section(lines, group["trace"].get("traceHints", []), group["trace"].get("deadlockHints", []))
        annotated_trace_lines = _inject_hint_markers(
            group["trace"].get("lines", []),
            group["trace"].get("deadlockHints", []),
        )
        _append_section(lines, "Trace 堆栈", annotated_trace_lines, group["trace"].get("warnings", []))
        _append_debug_store_section(lines, group["trace"].get("debugStore"))
        _append_companion_traces_section(lines, group["trace"].get("companionProcessTraces", []))
        if include_analysis_slots:
            _append_analysis_slot(
                lines,
                "Trace 堆栈",
                "trace",
                "anr-trace-analysis",
                [
                    "只分析 Trace / 死锁检测 / Trace 线索。",
                    "输出 main thread、直接 trace blocker、相关线程/hints、Trace-only conclusion、gaps、confidence。",
                ],
            )
        _append_section(lines, "EventLog 事件日志", group["eventLog"].get("lines", []), group["eventLog"].get("warnings", []))
        if include_analysis_slots:
            _append_analysis_slot(
                lines,
                "EventLog 事件日志",
                "eventlog",
                "anr-eventlog-analysis",
                [
                    "只分析 EventLog 与 Anchor；按 am_anr 基准计算 ΔT 并解释 pre-ANR tag 序列。",
                    "输出 Anchor/am_anr、pre-ANR sequence、state-machine interpretation、EventLog-only conclusion、gaps、confidence。",
                ],
            )
        logcat_artifact = group["logcat"].get("artifactFilename")
        if include_analysis_slots and logcat_artifact:
            _append_logcat_artifact_reference(
                lines,
                logcat_artifact,
                group["logcat"].get("lines", []),
                group["logcat"].get("warnings", []),
                group["logcat"].get("metadata", {}),
            )
        else:
            _append_section(
                lines,
                "Logcat 系统日志",
                group["logcat"].get("lines", []),
                group["logcat"].get("warnings", []),
            )
        anrmanager = group.get("anrManager")
        if anrmanager and anrmanager.get("lines"):
            _append_anrmanager_summary(lines, anrmanager.get("summary"))
        meminfo = group.get("meminfo")
        if meminfo and meminfo.get("lines"):
            _append_section(lines, "Meminfo 目标/高负载跟进", meminfo["lines"], meminfo.get("warnings", []))
        _append_dumpsys_summary_section(lines, group.get("dumpsysSummary"))
        if include_analysis_slots:
            _append_analysis_slot(
                lines,
                "Logcat / AnrManager",
                "logcat-anrmanager",
                "anr-logcat-analysis",
                [
                    "先读取同目录 `logcat.txt` 中的过滤后 Logcat，再结合 AnrManager 摘要 与 Meminfo 目标/高负载跟进。",
                    "输出 trigger line、dump lifecycle、window/focus/surface sequence、load/PSI/meminfo、Logcat-only conclusion、gaps、confidence。",
                ],
            )
        completeness = group["completeness"]
        lines.extend([
            "### 完整性检查",
            f"- 完整: `{completeness['complete']}`",
            f"- 缺失来源: `{', '.join(completeness['missingSources']) or 'none'}`",
            f"- 空过滤来源: `{', '.join(completeness['emptyFilteredSources']) or 'none'}`",
            f"- 保留行数: `{completeness['retainedLineCounts']}`",
            "",
        ])
        if include_analysis_slots:
            _append_analysis_slot(
                lines,
                "最终 ANR 综合分析",
                "final-anr",
                "anr-analysis",
                [
                    "仅在 Trace、EventLog、Logcat/AnrManager 三段专项分析完成后填写。",
                    "综合分析必须写回本槽位；按固定步骤输出综合结论、时间线、证据、阻塞点、候选链、超时输入事件、发生模型、模拟步骤、质量、建议和 fenced JSON tail。",
                ],
            )
    return "\n".join(lines).rstrip()


def _append_logcat_artifact_reference(
    lines: list[str],
    filename: str,
    content_lines: list[str],
    warnings: list[dict[str, str]],
    metadata: dict[str, Any] | None = None,
) -> None:
    """Render a compact pointer to the external filtered logcat artifact."""

    lines.extend(["### Logcat 系统日志"])
    if warnings:
        lines.append(f"- Warnings: `{'; '.join(w['code'] for w in warnings)}`")
    lines.append(f"- 过滤后的 Logcat 已单独保存为：`{filename}`")
    lines.append(f"- Retained lines: `{len(content_lines)}`")
    if metadata:
        pre_count = metadata.get("anrManagerPreContextRetainedLineCount")
        pre_anchor = metadata.get("anrManagerPreContextAnchor")
        if pre_count is not None:
            lines.append(f"- AnrManager pre-context retained lines: `{pre_count}`")
        if pre_anchor:
            lines.append(f"- AnrManager pre-context anchor: `{pre_anchor}`")
    lines.extend([
        "- 分析本段时请读取同目录下该文件；`anr_analysis.md` 不再内联大段 logcat 文本。",
        "",
    ])


def _render_inline_analysis_markdown(package: dict[str, Any], groups: list[dict[str, Any]], options: AiContextOptions, strategy: AnrTypeStrategy) -> str:
    """Render a reviewer-friendly file where AI conclusions sit beside evidence."""

    body = _render_cache_markdown(
        package,
        groups,
        options,
        strategy,
        include_analysis_slots=True,
        document_title="ANR Inline Analysis Workspace",
    )
    instructions = "\n".join([
        "> 使用方式：按 Trace → EventLog → Logcat/AnrManager → Final ANR 顺序填写四个 `#### AI Analysis — ...` 小节。",
        "> 保留上方对应 evidence 代码块，方便人工在同一位置核对原始过滤日志和结论。",
        "> 前三段只做专项分析；Final ANR 段负责跨源汇总、候选根因链、证据质量、修复建议和 JSON tail。",
        "> 若某来源证据不足，请在对应专项分析位写明 `_本来源无有效结论_` 以及缺口。",
        "",
    ])
    return body.replace("## 运行元数据", instructions + "## 运行元数据", 1)


def _append_section(
    lines: list[str],
    title: str,
    content_lines: list[str],
    warnings: list[dict[str, str]],
    *,
    include_analysis_slot: bool = False,
) -> None:
    lines.extend([f"### {title}"])
    if warnings:
        lines.append(f"- Warnings: `{'; '.join(w['code'] for w in warnings)}`")
    if content_lines:
        lines.append("```text")
        lines.extend(content_lines)
        lines.append("```")
    else:
        lines.append("_无保留行。")
    lines.append("")
    if include_analysis_slot:
        _append_analysis_slot(lines, title)


def _append_analysis_slot(
    lines: list[str],
    title: str,
    slot_id: str | None = None,
    skill_name: str | None = None,
    instructions: list[str] | None = None,
) -> None:
    slot_id = slot_id or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    lines.extend([
        f"#### AI Analysis — {title}",
        f"<!-- AI_ANALYSIS_SLOT:{slot_id} -->",
    ])
    if skill_name:
        lines.append(f"> Skill: `{skill_name}`")
    for instruction in instructions or []:
        lines.append(f"> - {instruction}")

    # Provide slot-specific output templates
    template = _get_analysis_slot_template(slot_id)
    lines.extend([
        "",
        template,
        "",
    ])


def _get_analysis_slot_template(slot_id: str) -> str:
    """Return a detailed output template for each analysis slot."""

    templates = {
        "trace": """##### 本段专项结论
_请用 2-3 句话总结 Trace 专项结论：主线程状态、直接阻塞点、相关线程/hints。_

##### 关键证据
_列出支持上述结论的关键 Trace 证据：_
- _主线程：tid/state/top frames_
- _死锁检测结果（如有）_
- _Trace 线索（如有）_
- _相关 owner/peer 线程（如有）_

##### 缺口
_列出 Trace 分析中的证据缺口：_
- _例如：缺少 owner 线程栈、schedstat 不足以判断负载等_

##### 置信度
_评估本段分析的置信度：strong / medium / weak，并说明原因。_""",

        "eventlog": """##### 本段专项结论
_请用 2-3 句话总结 EventLog 专项结论：ANR anchor、pre-ANR 时间线、关键状态转换。_

##### 关键证据
_按时间顺序列出关键 EventLog 证据：_
- _am_anr 行及其 ΔT=0 基准_
- _pre-ANR 窗口内的关键 tag（生命周期/焦点/输入等）_
- _状态机转换序列_

##### 缺口
_列出 EventLog 分析中的证据缺口：_
- _例如：缺少 input 事件、窗口焦点变化不明确等_

##### 置信度
_评估本段分析的置信度：strong / medium / weak，并说明原因。_""",

        "logcat-anrmanager": """##### 本段专项结论
_请用 2-3 句话总结 Logcat/AnrManager 专项结论：触发点、dump 生命周期、负载/PSI 状态。_

##### 关键证据
_列出关键 Logcat/AnrManager 证据：_
- _触发点（InputDispatcher / WindowManager / etc.）_
- _AnrManager reason / CPU / PSI / 高负载进程_
- _窗口/焦点/surface 序列（如有）_
- _Meminfo 跟进（如有）_

##### 缺口
_列出 Logcat/AnrManager 分析中的证据缺口：_
- _例如：缺少完整 dump 流程、CPU/PSI 数据不全等_

##### 置信度
_评估本段分析的置信度：strong / medium / weak，并说明原因。_""",

        "final-anr": """## 综合分析结论
_用 3-5 条 bullet 写明：ANR 类型、直接阻塞点、最可信根因链、降级/不支持方向。_

## 时间线
_按时间顺序整合 trace、EventLog、logcat 的关键事件。_

## Trace 证据分析
_按 Trace 分析要求展开主线程/相关线程/Trace 线索。_

## EventLog 证据分析
_按 EventLog 分析要求展开 12 秒 pre-ANR tag 证据。_

## Logcat 与 AnrManager 证据分析
_按 Logcat 与 AnrManager 分析要求展开 WMS/Input/AM/AnrManager。_

## 直接阻塞点
_判断直接阻塞点，并说明对应证据；如有死锁检测 hint 命中，请优先采纳并引用 hint id。_

## 候选根因链
_给出候选根因链路，按置信度排序。每条链路包含：触发类型 → 直接阻塞点 → 上游诱因 → 责任边界 → 证据强度。_

## 超时输入事件
_分别填写 reason 描述事件与真正最早到期条目；无焦点只描述等待投递事件。非 input 写不适用。_

## ANR 发生模型
_所有 ANR 类型必填：按当前分型区分 observed 支撑、inferred 机制与 unknown 缺口，描述计时/触发、阻塞/等待、通知、恢复；缺证时列具体缺口，不能因非 input 写不适用。_

## 模拟操作步骤
_所有 ANR 类型必填：给出前置条件、编号动作、预期观察、采集核验和缺失参数；缺证时给具体补证计划。候选未执行、不保证复现，不能因非 input 写不适用。_

""" + ANR_REPORT_REQUIREMENTS + """

## 证据质量
_标注证据强弱、矛盾点、缺失信息、fallback/过滤问题。_

## 修复建议
_输出详细结论和下一步排查建议。_

## 结构化 JSON 尾部
_追加 fenced JSON 代码块，包含 anrType、primaryRootCauseHintId、candidateChains 等字段。_
```json
{
  "anrType": "input_dispatching_timeout | no_focus_window | broadcast_timeout | service_timeout | content_provider_timeout | job_scheduler_timeout | system_watchdog_swt | unknown",
  "primaryRootCauseHintId": "DEADLOCK_CYCLE | MAIN_BINDER_WAIT_REPLY | null",
  "primaryRootCauseDescription": "<≤80字概述>",
  "supportingHintIds": [],
  "blockingThread": {"tid": "1", "name": "main", "frame": "..."},
  "ownerThread": {"tid": null, "name": null, "frame": null},
  "candidateChains": [
    {"rank": 1, "confidence": "strong", "summary": "...", "evidence": []}
  ],
""" + ANR_CANDIDATE_FIELDS + """
  "remediationSuggestions": [],
  "evidenceGaps": [],
  "finalJudgment": false,
  "notRootCauseYet": true,
  "requiresHumanConfirmation": true
}
```"""
    }

    template = templates.get(slot_id, "_待 AI 分析填写。请替换为本段专项结论、关键证据、缺口和置信度。_")
    if slot_id == "final-anr":
        records, _, _ = markdown_records(template)
        headings = [(record, record["text"][3:]) for record in records if record["text"].startswith("## ")]
        bodies = {title: template[record["end"]:(headings[index + 1][0]["start"] if index + 1 < len(headings) else len(template))].strip() for index, (record, title) in enumerate(headings)}
        template = "\n\n".join(f"## {title}\n{bodies[title]}" for title in (*FINAL_REPORT_SECTIONS, "结构化 JSON 尾部"))
    return template


def _append_deadlock_section(
    lines: list[str],
    lock_graph: dict[str, Any] | None,
    deadlock_hints: list[dict[str, Any]],
) -> None:
    """Render a structured Deadlock Detection block above the raw Trace.

    The goal is to surface high-confidence machine-derived conclusions
    (cycles, chains, owner-sleeping contention) before the AI starts
    parsing raw thread dumps, so the LLM can anchor its analysis on
    structured evidence rather than re-deriving it from text.
    """

    has_graph = bool(lock_graph and (lock_graph.get("edges") or lock_graph.get("cycles")))
    if not deadlock_hints and not has_graph:
        return

    lines.append("### 死锁检测")
    if not has_graph:
        lines.append("- 未检测到锁等待边（无 `- waiting to lock ... held by thread N` 行）。")
    else:
        cycles = lock_graph.get("cycles", []) or []
        edges = lock_graph.get("edges", []) or []
        lines.append(f"- Lock graph: `{len(lock_graph.get('nodes', []))}` nodes, `{len(edges)}` edges, `{len(cycles)}` cycle(s).")
        for index, cycle in enumerate(cycles, start=1):
            kind = "self-loop" if cycle.get("selfLoop") else f"size {cycle.get('size', len(cycle.get('tids', []))) }"
            lines.append(f"  - Cycle #{index}: tids `{cycle.get('tids')}` ({kind}).")
        if edges:
            lines.append("- Edges (waiter → owner @ lock):")
            for edge in edges[:8]:
                lines.append(
                    f"  - `tid={edge['waiterTid']}` → `tid={edge['ownerTid']}` @ `{edge.get('lockObject')}`"
                )
            if len(edges) > 8:
                lines.append(f"  - …+{len(edges) - 8} more edges (truncated)")
    if deadlock_hints:
        lines.append("- Hints:")
        for hint in deadlock_hints:
            lines.append(
                f"  - `[{hint.get('id')} / {hint.get('confidence')} / {hint.get('severity')}]` {hint.get('message')}"
            )
            for action in hint.get("nextActions", [])[:2]:
                lines.append(f"    - next: {action}")
    else:
        lines.append("- Hints: none (graph present but no cycle / chain / owner-sleeping pattern matched).")
    lines.append("")


def _append_related_groups_section(lines: list[str], related_groups: list[dict[str, Any]]) -> None:
    if not related_groups:
        return
    lines.append("- 关联级联 ANR 组（候选，时间差 ≤15s，可能共享上游根因或存在替罪羊归责）：")
    for item in related_groups[:5]:
        delta = item.get("deltaSeconds")
        sign = "+" if isinstance(delta, (int, float)) and delta > 0 else ""
        lines.append(
            f"  - `{item.get('groupId')}` (`{item.get('packageName') or 'unknown'}`, "
            f"type=`{item.get('anrType') or 'unknown'}`, ΔT=`{sign}{delta}s`)"
        )


def _append_debug_store_section(lines: list[str], debug_store: dict[str, Any] | None) -> None:
    if not debug_store or not debug_store.get("events"):
        return
    lines.append("### Android Debug Store（近期线程事件）")
    lines.append(
        f"- Version: `{debug_store.get('version')}` · BaseTimestampMs: `{debug_store.get('baseTimestampMs')}` · "
        f"Events: `{debug_store.get('eventCount')}`"
    )
    for event in debug_store["events"][:8]:
        details = event.get("details") or {}
        detail_str = ", ".join(f"{k}={v}" for k, v in list(details.items())[:4])
        lines.append(
            f"- `T={event.get('timestampMs')}` `{event.get('name') or event.get('category')}`"
            + (f" ({detail_str})" if detail_str else "")
        )
    lines.append("")


def _append_companion_traces_section(lines: list[str], companions: list[dict[str, Any]]) -> None:
    if not companions:
        return
    lines.append("### 关联对端进程 Trace（Companion Processes）")
    lines.append("- 同份 Trace 转储中保留的关键对端进程片段（用于跨进程 Binder / 渲染 / 转场联合排查）：")
    for comp in companions:
        lines.append(
            f"- **{comp.get('processName') or 'unknown'}** (pid=`{comp.get('pid')}`, "
            f"threads=`{comp.get('threadCount')}`, ts=`{comp.get('timestamp') or 'unknown'}`)"
        )
        lines.append("```text")
        lines.extend(comp.get("compactedLines") or [])
        lines.append("```")
    lines.append("")


def _append_dumpsys_summary_section(lines: list[str], summary: dict[str, Any] | None) -> None:
    if not summary:
        return
    lines.append("### Dumpsys / Binder 诊断摘要")
    inp = summary.get("input") or {}
    if inp:
        if inp.get("focusedApplications"):
            lines.append(f"- Input FocusedApplication: `{'; '.join(inp['focusedApplications'][:2])}`")
        if inp.get("focusedWindows"):
            lines.append(f"- Input FocusedWindow: `{'; '.join(inp['focusedWindows'][:2])}`")
        if inp.get("nonEmptyQueues"):
            for q in inp["nonEmptyQueues"][:4]:
                lines.append(f"- Input {q['queue']} non-empty: channel=`{q.get('channel') or 'unknown'}` length=`{q['length']}`")
    win = summary.get("window") or {}
    if win:
        if win.get("currentFocus"):
            lines.append(f"- Window mCurrentFocus: `{'; '.join(win['currentFocus'][:2])}`")
        if win.get("focusedApps"):
            lines.append(f"- Window mFocusedApp: `{'; '.join(win['focusedApps'][:2])}`")
        if win.get("syncGroups"):
            lines.append(f"- Window BLAST/SyncGroups: `{win['syncGroups'][0]}`")
    act = summary.get("activity") or {}
    if act:
        if act.get("anrExitInfo"):
            lines.append(f"- ApplicationExitInfo (ANR): `{act['anrExitInfo'][0]}`")
        if act.get("frozenSignals"):
            lines.append(f"- Activity/Freezer Frozen signals: `{act['frozenSignals'][0]}`")
    binder = summary.get("binder") or {}
    if binder:
        txs = binder.get("targetTransactions") or binder.get("sampleTransactions") or []
        for tx in txs[:5]:
            lines.append(
                f"- Binder {tx['kind']} tx `{tx['transactionId']}`: "
                f"`{tx['fromPid']}:{tx['fromTid']} -> {tx['toPid']}:{tx['toTid']}` (code=`{tx.get('code')}`)"
            )
    correlations = summary.get("binderCorrelations") or []
    if correlations:
        lines.append("- **Binder 跨进程串联线索（候选快照关联）**：")
        for corr in correlations[:4]:
            peer = corr.get("peerProcessName") or f"pid={corr.get('toPid')}"
            if corr.get("peerPoolSaturated"):
                detail = "toTid=0（对端 Binder 线程池疑似耗尽/排队）"
            elif isinstance(corr.get("peerThread"), dict):
                pth = corr["peerThread"]
                frame = pth.get("javaTopFrame") or pth.get("nativeTopFrame") or "unknown"
                detail = f"对端线程 `{pth.get('name') or '?'}` state=`{pth.get('state') or '?'}` frame=`{frame}`"
            else:
                detail = "未在 trace 中匹配到对端线程栈"
            lines.append(
                f"  - tx `{corr.get('transactionId')}`: `{corr.get('fromPid')}:{corr.get('fromTid')}` -> "
                f"`{peer}({corr.get('toPid')}:{corr.get('toTid')})` · {detail}"
            )
    lines.append("")


def _append_root_cause_pattern_hint_section(lines: list[str], details: list[dict[str, str]]) -> None:
    if not details:
        lines.append("- Root-cause pattern hints: `none`")
        return
    lines.append("- Root-cause pattern hints (candidate only):")
    for detail in details:
        lines.append(f"  - `{detail.get('id')}` — {detail.get('label')} (非最终根因，只作为证据提示)")


def _append_anrmanager_summary(lines: list[str], summary: dict[str, Any] | None) -> None:
    """Render structured AnrManager fields above the raw block.

    Surface the gold-standard AOSP-side numbers (CPU window totals, top
    processes, PSI memory pressure, ANR reason) and any system-level
    derived hints so the AI doesn't have to re-parse them from text.
    """

    if not summary:
        return
    interesting = (
        summary.get("anrReason")
        or summary.get("load")
        or summary.get("cpuTotal")
        or any(
            (section.get("some") or section.get("full"))
            for section in (summary.get("pressure") or {}).values()
            if isinstance(section, dict)
        )
        or summary.get("cpuTopProcesses")
        or summary.get("highCpuProcessesOver90")
        or summary.get("derivedHints")
    )
    if not interesting:
        return

    lines.append("### AnrManager 摘要")
    if summary.get("anrReason"):
        lines.append(f"- Reason: `{summary['anrReason']}`")
        if summary.get("anrPackage"):
            lines.append(f"- Process: `pid={summary.get('anrPid')} {summary.get('anrPackage')}`")
    load = summary.get("load")
    if load:
        lines.append(f"- Load: `{load.get('load1')} / {load.get('load5')} / {load.get('load15')}`")
    cpu_total = summary.get("cpuTotal")
    if cpu_total:
        iowait = cpu_total.get("iowaitPct")
        iowait_str = f" / iowait `{iowait}%`" if iowait is not None else ""
        lines.append(
            f"- CPU TOTAL: `{cpu_total.get('totalPct')}%` "
            f"(user `{cpu_total.get('userPct')}%` / kernel `{cpu_total.get('kernelPct')}%`{iowait_str})"
        )
    cpu_window = summary.get("cpuWindow")
    if cpu_window:
        lines.append(
            f"- CPU window: from `{cpu_window.get('fromMsAgo')}ms` to `{cpu_window.get('toMsAgo')}ms` ago"
        )
    top = summary.get("cpuTopProcesses") or []
    if top:
        lines.append("- Top CPU processes:")
        for proc in top[:5]:
            lines.append(
                f"  - `{proc['totalPct']}%` pid=`{proc['pid']}` `{proc['processName']}` "
                f"(user `{proc['userPct']}%` / kernel `{proc['kernelPct']}%`)"
            )
    high_cpu = summary.get("highCpuProcessesOver90") or []
    if high_cpu:
        lines.append("- CPU >90% processes:")
        for proc in high_cpu:
            lines.append(
                f"  - `{proc['totalPct']}%` pid=`{proc['pid']}` `{proc['processName']}` "
                f"(user `{proc['userPct']}%` / kernel `{proc['kernelPct']}%`)"
            )
    for pressure_name, pressure in (summary.get("pressure") or {}).items():
        if not isinstance(pressure, dict):
            continue
        psi_some = pressure.get("some")
        psi_full = pressure.get("full")
        if psi_some:
            lines.append(
                f"- PSI {pressure_name}.some: avg10=`{psi_some.get('avg10')}` "
                f"avg60=`{psi_some.get('avg60')}` avg300=`{psi_some.get('avg300')}`"
            )
        if psi_full:
            lines.append(
                f"- PSI {pressure_name}.full: avg10=`{psi_full.get('avg10')}` "
                f"avg60=`{psi_full.get('avg60')}` avg300=`{psi_full.get('avg300')}`"
            )
    if summary.get("tracesFilePath"):
        lines.append(f"- DropBox tracesFile: `{summary['tracesFilePath']}`")
    derived = summary.get("derivedHints") or []
    if derived:
        lines.append("- Derived hints:")
        for hint in derived:
            lines.append(
                f"  - `[{hint.get('id')} / {hint.get('confidence')} / {hint.get('severity')}]` {hint.get('message')}"
            )
    lines.append("")


def _append_trace_hints_section(
    lines: list[str],
    trace_hints: list[dict[str, Any]],
    deadlock_hints: list[dict[str, Any]],
) -> None:
    """Render every trace_hint that is NOT already covered by Deadlock Detection.

    Deadlock hints are surfaced separately (with cycles + edges); this section
    handles the rest (NativePollOnce truth/false, future SP/IO/Binder/Render
    hints, etc.) so they share a uniform AI-visible schema.
    """

    deadlock_ids = {id(h) for h in deadlock_hints or []}
    others = [h for h in (trace_hints or []) if id(h) not in deadlock_ids]
    if not others:
        return
    lines.append("### Trace 线索")
    for hint in others:
        promoted_from = hint.get("confidencePromotedFrom")
        promo_str = f" (↑ from `{promoted_from}` via cross-source corroboration)" if promoted_from else ""
        lines.append(
            f"- `[{hint.get('id')} / {hint.get('confidence')} / {hint.get('severity')}]`{promo_str} {hint.get('message')}"
        )
        sched = hint.get("schedstat")
        if sched:
            lines.append(f"  - schedstat: runNs=`{sched.get('runNs')}` waitNs=`{sched.get('waitNs')}`")
        for ev in hint.get("corroboratingEvidence") or []:
            lines.append(f"  - corroborated by `{ev.get('source')}`: {ev.get('label')} (regex: `{ev.get('regex')}`)")
        for action in (hint.get("nextActions") or [])[:2]:
            lines.append(f"  - next: {action}")
    lines.append("")


def _inject_hint_markers(
    trace_lines: list[str],
    deadlock_hints: list[dict[str, Any]],
) -> list[str]:
    """Append ``▸ HINT[id, confidence]: ...`` annotation lines below matching trace lines.

    Original lines are NEVER modified; the annotation is added as a separate
    line directly below the matched anchor so the AI (and humans) can still
    grep for the original ``- waiting to lock`` text. Anchors are identified
    by the lock object id appearing in any ``- waiting to lock <obj> held by
    thread N`` line that maps to a hint edge.
    """

    if not trace_lines or not deadlock_hints:
        return trace_lines

    markers_by_index: dict[int, list[str]] = {}
    for hint in deadlock_hints:
        edges = hint.get("edges", []) or []
        if not edges:
            continue
        for edge in edges:
            lock_obj = edge.get("lockObject")
            waiter_tid = edge.get("waiterTid")
            owner_tid = edge.get("ownerTid")
            if not lock_obj:
                continue
            for index, line in enumerate(trace_lines):
                if f"waiting to lock <{lock_obj}>" not in line:
                    continue
                indent = line[: len(line) - len(line.lstrip())]
                marker = (
                    f"{indent}  ▸ HINT[{hint.get('id')}, {hint.get('confidence')}]: "
                    f"tid={waiter_tid} → tid={owner_tid} (lock {lock_obj})"
                )
                bucket = markers_by_index.setdefault(index, [])
                if marker not in bucket:
                    bucket.append(marker)

    if not markers_by_index:
        return trace_lines

    out: list[str] = []
    for index, line in enumerate(trace_lines):
        out.append(line)
        for marker in markers_by_index.get(index, []):
            out.append(marker)
    return out


def _render_ai_prompt(cache_md: str, groups: list[dict[str, Any]], strategy: AnrTypeStrategy, *, evidence_analysis_md: str | None = None) -> str:
    completeness_summary = [f"- `{group['id']}` complete=`{group['completeness']['complete']}`" for group in groups]
    unified = evidence_analysis_md is not None
    return "\n".join([
        "# AI Prompt: Android ANR Root Cause Analysis",
        "",
        "你是 Android ANR 根因分析专家。请只基于下面的证据进行分析，明确区分证据、推断和缺失信息。",
        f"当前分析分支: `{strategy.anr_type}` ({strategy.label})。不同 ANR 类型的过滤窗口和证据重点可能不同，不要把 input timeout 结论套用到其他类型。",
        "",
        "## 类型特化关注点",
        *[f"- {item}" for item in strategy.analysis_focus],
        "",
        "## 根因模式提示约束",
        "- `rootCausePatternHints[]` 只表示候选根因模式提示，不等于最终根因。",
        "- `deadlock` / `memory_leak_oom_pressure` / `high_load_anr` 可以与任意 trigger type 并存，也可以出现在 unknown trigger 下。",
        "- 输出最终结论时必须用 Trace/EventLog/Logcat/AnrManager/Meminfo 证据交叉验证，不能只凭 hint 下结论。",
        "",
        "## 死锁检测速查表",
        "- 每个 `## anr-*` 分组下若存在 `### 死锁检测` 小节，则其内容为程序化锁图分析（基于 Tarjan SCC）的结论，可信度高于对栈帧的自由解读。",
        "- `[DEADLOCK_CYCLE / strong / critical]` = 等锁环成立且环上节点全部 Blocked，符合 Coffman 四要件，可直接作为根因。",
        "- `[DEADLOCK_LIKELY / medium / warning]` = 环存在但部分节点不在 Blocked，建议跨 trace 复核再下结论。",
        "- `[DEADLOCK_SELF / medium / warning]` = 同一线程等待自己已持有的锁，多见于 reentrant / unmatched unlock。",
        "- `[LOCK_OWNER_BLOCKED / strong / warning]` = 链式阻塞（≥2 跳但未成环），先解链末端 owner，链上其它锁会依次释放。",
        "- `[LOCK_OWNER_SLEEPING / strong / warning]` = owner 持锁后 sleep/timed_wait（典型：SP/IO 同步落盘），属于设计/性能问题，不是死锁。",
        "- `[LOCK_CONTENTION_BLOCKED / strong / warning]` = 普通锁竞争（owner 仍在执行）。",
        "- 若你给出的死锁结论与 `### 死锁检测` 不一致，请显式说明依据并解释冲突原因。",
        "- Trace 块内形如 `▸ HINT[id, confidence]: tid=X → tid=Y (lock 0x...)` 的行是程序化注解（不是原始日志），用于把对应 hint 锚定到具体栈帧；可直接引用，但不要把它当作 AOSP 输出。",
        "- `### Trace 线索` 小节包含非死锁类的程序化 hint，遵循同样的 [id / confidence / severity] 约定。",
        "- 特别注意 NativePollOnce 类 hint：",
        "  - `[NATIVE_POLL_BUT_BUSY / strong / warning]` = 主线程虽停在 nativePollOnce，但存在**窗口级忙碌证据**（同进程多份 Trace 快照 `schedstat` 增量显著、快照瞬间 Linux `state=R`，或经 AnrManager/Looper 慢消息旁证确认）；不要误判为完全空闲。",
        "  - `[NATIVE_POLL_IDLE_LIKELY / weak / info]` = 主线程累计 `schedstat` 极小，**很可能消息队列空闲，trace 是替罪羊**；真实根因通常在系统压力 / 跨进程等待 / 渲染 GPU / 焦点窗口未就绪等其它源。",
        "  - `[NATIVE_POLL_AMBIGUOUS / weak / info]` = 单份快照的 `schedstat` 为线程生命周期累计值，无法单独证明 ANR 窗口内主线程持续忙碌；必须结合多份快照增量、AnrManager 窗口 CPU% 与 Looper 慢消息旁证综合判断。",
        "- 如果有以 `MAIN_*` 开头的 hint，说明主线程栈直接命中了已知模式：",
        "  - `MAIN_BINDER_WAIT_REPLY` = 主线程在 BinderProxy.transact / waitForResponse → 跨进程等回包；务必一并查 server 进程栈。",
        "  - `MAIN_SP_APPLY_WAIT` = SharedPreferences commit/apply / QueuedWork.waitToFinish → SP fsync 卡。",
        "  - `MAIN_IO_BLOCKED` / `MAIN_DB_BLOCKED` / `MAIN_NETWORK_BLOCKED` = 主线程同步 IO / SQLite / Socket。",
        "  - `MAIN_GC_PAUSED` = 主线程被 GC 暂停（WaitForGcToComplete / Runtime.gc）。",
        "  - `MAIN_RENDER_WAIT_FENCE` = 主线程在 ThreadedRenderer 同步 GPU 帧 / 等 fence。",
        "  - 一条主线程可同时命中多个 MAIN_* hint，没有互斥要求；按 confidence 优先级综合。",
        "- 若分组下有 `### AnrManager Summary` 小节，里面的 `Reason` / `Load` / `PSI memory|cpu|io` / `CPU TOTAL` / `CPU >90% processes` / `Top CPU processes` 是 AOSP 端权威字段，比从 trace 自由推断更可靠：",
        "  - AnrManager 负载归因顺序必须是：先看 `Load` 与 PSI 判断系统 CPU/IO/内存压力；再看 `CPU TOTAL`/`iowait`，若 `CPU TOTAL >=90%` 必须标记**整机/任务负载重**；再列出所有 `CPU >90% processes`。若这些进程包含目标包，必须明确标记为**目标应用自身极高负载**并联动目标包 meminfo/ANR metadata/PSI/GC/LMK/OOM 证据；若目标包 CPU `>85%`（例如 114%），即使 TOTAL 未到 90%，也要明确标记为**应用自身负载过高**。若 PSS/RSS/Anon RSS 偏高或 trace 出现 GC 等待，应把它归为应用负载问题，**大概率为内存泄漏或内存膨胀导致的 GC/分配抖动**（仍需 heap/GC 证据最终确认）。若其它进程 `>90%` 或高负载，则同样检查该进程内存/IO 证据，并把它归为外部系统压力或跨进程影响候选。",
        "  - 没有目标包/其它高负载进程的内存证据时，不能直接下“内存泄漏”或“OOM”结论，只能标记为待确认缺口。",
        "  - `[ANR_REASON_CLASSIFIED]` 的标准 `triggerType` 字段是 AOSP 给出的 ANR 类型（无焦点窗口优先于泛化输入分发超时，provider 使用标准名 `content_provider_timeout`），应作为分析分支判定的首选依据。",
        "  - `[SYSTEM_CPU_SATURATED / strong / warning]` 出现时，主线程「卡」更可能是被调度饿死，而非应用代码问题。",
        "  - `[HIGH_CPU_PROCESS_OVER_90 / strong / warning]` 出现时，必须逐个检查 `CPU >90%` 进程；若命中目标包，目标包 meminfo 是必查项。",
        "  - `[ANR_PROCESS_CPU_CRITICAL / strong / critical]` 出现时，目标进程 CPU `>90%`，应优先按应用自身极高负载排查。",
        "  - `[SYSTEM_IO_PRESSURE / strong / warning]` 出现时，任何主线程同步 IO 都会被显著放大。",
        "  - `[SYSTEM_MEMORY_PRESSURE / strong / warning]` 出现时，主线程 STW / GC 暴涨需作为候选根因。",
        "",
        "## 四阶段强制分析流程",
        "必须按固定顺序填写四个分析位：Trace → EventLog → Logcat/AnrManager → Final ANR。Final ANR 只能在前三段专项分析完成后整合，不能跳过 source-specific analysis 直接给综合结论。",
        "综合分析必须写回当前 `anr_analysis.md` 的 `#### AI Analysis — 最终 ANR 综合分析` 分析位；不得只在聊天回复中输出。建议先写 `## 综合分析结论`，再写时间线、阻塞点、候选根因链、证据质量、修复建议和 JSON tail。",
        "",
        "1. `anr-trace-analysis`：只分析 Trace / 死锁检测 / Trace 线索，输出 Trace-only conclusion。",
        "2. `anr-eventlog-analysis`：只分析 EventLog 与 `am_anr` anchor，输出 EventLog-only timeline/state-machine conclusion。",
        "3. `anr-logcat-analysis`：分析 Logcat + AnrManager + Meminfo follow-up，输出 trigger/dump/load conclusion。",
        "4. `anr-analysis`：按固定步骤交叉验证前三段，将综合分析与 JSON tail 写入最终 Markdown 槽位。",
        "",
        "## 内联分析位置",
        "- 下文 `## 证据与分析` 区域中固定包含四个分析位：`#### AI Analysis — Trace 堆栈`、`#### AI Analysis — EventLog 事件日志`、`#### AI Analysis — Logcat / AnrManager`、`#### AI Analysis — 最终 ANR 综合分析`。" if unified else "- 当前 ANR 目录会生成 `anr_analysis.md`：它把过滤后的日志证据和四个固定分析位放在同一位置。",
        "- 你的 Markdown 分析结果必须写入对应分析位；前三段只做专项分析，Final ANR 段才放跨源汇总、候选根因链、Evidence quality、remediation 和 JSON tail。",
        "- Final ANR 综合结论必须落盘在同一文件的 `#### AI Analysis — 最终 ANR 综合分析` 下；回复用户前先确认该槽位不再是 pending。",
        "- 填完四槽后按验收指南运行 `python3 -m anr_evidence --finalize <组目录>`，优先返回通过组在 `artifactPaths.reportHtml` 中的 `anr_report.html` 链接，Markdown 保留为分析与证据底稿。",
        "- 如果某一来源没有足够证据，在对应专项分析位写 `_本来源无有效结论_` 并列出缺口；Final ANR 必须引用这些缺口。",
        "",
        "### Trace 分析要求",
        "- 写明 trace 文件/分组、pid/process、选中的 trace section、dump 时间与 ANR anchor 的关系。",
        "- 必须以原始 Trace 代码块、死锁检测 与 Trace 线索 为证据；工具内部 metadata 仅供程序使用，不在 Markdown 中单独输出。",
        "- 展开主线程：thread name/tid/sysTid/prio、ART/Java/Linux state、group/sCount/dsCount/obj/self、nice/cgrp/sched/core、top native/java/looper frames、schedstat/utm/stm/HZ、held mutexes、waitObject/lockOwnerTid、是否命中 Deadlock / Trace 线索。",
        "- 判断主线程当前直接阻塞类型：lock/binder/io/db/network/render/nativePoll/idle-or-ambiguous；说明“能证明什么”和“不能证明什么”。",
        "- 若存在锁/Binder/owner 线程，列出 owner/peer 线程证据；没有则明确写缺口。",
        "- 若 `ownerThread`、`binderSummary`、`renderSummary`、`suspendSummary`、`cpuSummary` 存在，必须分别说明其与主线程阻塞的关系；若只能作为旁证或放大因素，也要明确降级。",
        "",
        "### Trace 字段解读检查表",
        "- 线程头：解释 `\"main\" prio=... tid=... <state>` 中 name/prio/tid/ART state；`tid` 是 ART 线程标识，`sysTid` 才是 Linux 线程号，主线程 sysTid 通常等于 pid。",
        "- 线程对象/组：解释 `group/sCount/dsCount/ucsCount/flags/obj/self`；`dsCount` 只可提示调试器挂起历史，不能单独定责。",
        "- 调度上下文：解释 `sysTid/nice/cgrp/sched/handle` 与 `state/schedstat/utm/stm/core/HZ`；`schedstat` 三元组按 runNs/waitNs/timeSlices 解读，`waitNs >> runNs` 支持调度等待但需要 CPU/Load 旁证。",
        "- 状态映射：把 ART state 映射为 Java 语义（RUNNABLE/NATIVE、BLOCKED/MONITOR、WAITING/WAIT/VMWAIT、TIMED_WAITING/TIMED_WAIT、SUSPENDED、ZOMBIE/TERMINATED、UNKNOWN），并结合 Linux state R/S/D 判断是执行、睡眠、不可中断等待还是采样不明。",
        "- 栈帧：分别列 top native frame、top Java frame、looper frame；`nativePollOnce` 只能说明该快照在等消息/epoll，必须结合 schedstat、ANR 类型和 logcat 判断是否“替罪羊”。",
        "- 锁/等待：对 `waiting to lock <obj> held by thread N`、`waiting on <obj>`、`sleeping on <obj>`、`locked <obj>` 写清 waiter → owner → lockObject；若 owner 线程缺失或 owner 未阻塞，不能升级为死锁。",
        "- 自动分类规则要保守落地：CPU 执行超时需要 main RUNNABLE/R + 持续时间/CPU 旁证；锁竞争需要 main BLOCKED/MONITOR + owner 线程；Binder 需要 waitForResponse/talkWithDriver + 对端；Input 需要 InputDispatcher/Slow dispatch；GC/STW 需要多线程 SUSPENDED/GC 旁证；Render/GPU 需要 main/RenderThread/SF 或 fence 证据。",
        "",
        "### EventLog 分析要求",
        "- 以 `am_anr` 行作为基准，写明 timestamp、pid、process、reason。",
        "- 对 12 秒 pre-ANR 窗口内保留的 `am_*` / `wm_*` / `input_*` / power/battery/ssm tag 按时间顺序解释。",
        "- 对每条关键 EventLog 写明相对 ANR 的 ΔT、所属类别（进程/Activity 生命周期/窗口/焦点/输入/内存等）和它对根因链的意义。",
        "- 不要求上下文行都包含目标包名；要解释 next app、system_server 或其它进程事件如何影响 ANR。",
        "",
        "### Logcat 与 AnrManager 分析要求",
        "- 若 `### Logcat 系统日志` 只给出 `logcat.txt` 文件名，必须先读取同目录下该文件，再分析 InputDispatcher、WindowManager、ActivityManager、AnrManager 的关键行。",
        "- 分析 InputDispatcher、WindowManager、ActivityManager、AnrManager 的关键行，尤其真实触发点和 dump/kill/restart 流程。",
        "- 对窗口/focus/surface/transition 事件写清顺序：focus from/to、relayout、surface show/hide、finishDrawing/reportDrawFinished、window death。",
        "- 分析 AnrManager CPU/PSI/Load/trace dump 字段；必须按“Load/PSI → CPU TOTAL/iowait → CPU >90% processes → 目标包 Top 负载 → 高负载进程内存证据（meminfo/PSI/GC/LMK/OOM）→ 外部进程压力”顺序归因；若 `CPU TOTAL >=90%`，必须写成整机/任务负载重；若目标包 CPU `>90%`，必须写成目标应用自身极高负载并查目标包 meminfo；若目标包 CPU `>85%`，必须写成应用自身负载过高，并结合目标包内存提示判断是否大概率内存泄漏/内存膨胀；若缺失或只有部分 block，也要写明缺口。",
        "- 若 cache 中存在 `### Meminfo 目标/高负载跟进`，必须在 AnrManager 负载分析之后引用该节，验证目标包和 AnrManager `CPU >90%` / Top 高负载进程的 PSS/RSS/系统内存状态。",
        "- 区分 ANR 触发前证据、dump 期间证据、ANR 后恢复/重启证据，避免把后置日志当根因。",
        "",
        "### 跨源综合要求",
        "- 明确列出 Trace ↔ EventLog ↔ Logcat 是否相互印证、是否矛盾，以及哪个来源是 primary evidence。",
        "- 若某来源缺失、过滤为空、时间不一致或 fallback anchor 被使用，必须在 Evidence quality 中标红说明。",
        "",
        "### Final ANR 固定步骤要求",
        "Final ANR 段必须按以下顺序整合：",
        "1. 确认 ANR 类型与 anchor（优先 EventLog `am_anr` 与 AnrManager reason/hint）。",
        "2. 汇总 Trace 直接阻塞点：线程、状态、栈、等待对象、owner/peer、Trace 线索。",
        "3. 汇总 EventLog 时间线：ANR 前窗口、生命周期、焦点/输入/进程变化。",
        "4. 汇总 Logcat/AnrManager：真实触发点、dump 生命周期、负载/PSI/meminfo、恢复/kill。",
        "5. 交叉验证三源：一致、矛盾、缺失、fallback anchor 或时间偏差。",
        "6. 输出 Direct blocking point：只写证据能直接支持的阻塞点。",
        "7. 输出 Candidate root-cause chains：触发类型 → 直接阻塞点 → 上游诱因 → 责任边界 → 证据强度。",
        "8. 输出 Evidence quality、Remediation suggestions，并追加保守 JSON tail。",
        "",
        "## 必需输出",
        "在 `#### AI Analysis — 最终 ANR 综合分析` 中必须使用以下 Markdown 标题，且每节至少包含可引用的原始证据/专项分析结论或明确写 `_无保留证据_`：",
        "1. `## 综合分析结论`：先用 3-5 条 bullet 写 ANR 类型、直接阻塞点、最可信根因链、降级/不支持方向。",
        "2. `## 时间线`：按时间线描述 trace、EventLog、logcat 的关键事件。",
        "3. `## Trace 证据分析`：按 Trace 分析要求 展开主线程/相关线程/Trace 线索。",
        "4. `## EventLog 证据分析`：按 EventLog 分析要求 展开 12 秒 pre-ANR tag 证据。",
        "5. `## Logcat 与 AnrManager 证据分析`：按 Logcat 与 AnrManager 分析要求 展开 WMS/Input/AM/AnrManager。",
        "6. `## 直接阻塞点`：判断直接阻塞点，并说明对应证据；如有 死锁检测 hint 命中，请优先采纳并引用 hint id。",
        "7. `## 候选根因链`：给出候选根因链路，按置信度排序。",
        "8. `## 超时输入事件`：区分 reason 描述事件与真正最早到期条目；无焦点是等待投递事件。",
        "9. `## ANR 发生模型`：所有 ANR 类型均给出分型候选模型或具体缺口；区分计时/触发、阻塞/等待、通知、恢复及 observed/inferred/unknown。",
        "10. `## 模拟操作步骤`：所有 ANR 类型均给出候选未执行的人工核验/补证计划，不保证复现。",
        "11. `## 证据质量`：标注证据强弱、矛盾点、缺失信息、fallback/过滤问题。",
        "12. `## 修复建议`：输出详细结论和下一步排查建议。",
        "",
        ANR_REPORT_REQUIREMENTS,
        "",
        "## 必需输出 — 结构化 JSON 尾部",
        "在自由文本结论之后，**追加一段独立的 fenced JSON 代码块**（语言标 `json`），便于自动评分。结构如下：",
        "```json",
        "{",
        '  "anrType": "input_dispatching_timeout | no_focus_window | broadcast_timeout | service_timeout | content_provider_timeout | job_scheduler_timeout | system_watchdog_swt | unknown",',
        '  "primaryRootCauseHintId": "DEADLOCK_CYCLE | MAIN_BINDER_WAIT_REPLY | ... | null",',
        '  "primaryRootCauseDescription": "<≤80字概述>",',
        '  "supportingHintIds": ["..."],',
        '  "blockingThread": {"tid": "1", "name": "main", "frame": "<top frame概述>"},',
        '  "ownerThread": {"tid": null, "name": null, "frame": null},',
        '  "sourceAnalyses": {',
        '    "trace": {"summary": "...", "keyEvidence": ["..."], "gaps": ["..."]},',
        '    "eventLog": {"summary": "...", "keyEvidence": ["..."], "gaps": ["..."]},',
        '    "logcat": {"summary": "...", "keyEvidence": ["..."], "gaps": ["..."]}',
        '  },',
        '  "candidateChains": [',
        '    {"rank": 1, "confidence": "critical|strong|weak", "summary": "...", "evidence": ["evt-xxxxxxxxxxxxxxxx"]}',
        '  ],',
        ANR_CANDIDATE_FIELDS,
        '  "remediationSuggestions": ["..."],',
        '  "evidenceGaps": ["..."],',
        '  "finalJudgment": false,',
        '  "notRootCauseYet": true,',
        '  "requiresHumanConfirmation": true',
        "}",
        "```",
        "约束：",
        "- `anrType` 必须与当前分组的标准 `anrType`（与 `ANR type strategy`、`anr_reconstruction.json` 的 `anrType` 及 `[ANR_REASON_CLASSIFIED].triggerType` 一致，如 `no_focus_window` / `content_provider_timeout`）对齐。",
        "- `evidence` / `evidenceRefs` / `supportingEventIds` / `sourceAnalyses.*.keyEvidence` 必须引用当前组 `anr_reconstruction.json` 中真实存在的 `evt-*` ID 或当前组唯一完整原始日志行；不得使用自造的 `hint:...` 或 `logcat:...` 摘要前缀（提示 ID 请放进 `primaryRootCauseHintId` / `supportingHintIds`）。",
        "- `primaryRootCauseHintId` 必须引用 `### Deadlock Detection` 或 `### Trace Hints` 或 `### AnrManager 摘要` 中真实出现过的 hint id；若证据不足请置为 `null`。",
        "- `supportingHintIds` 列表中的元素必须出现在本上下文中。",
        "- `candidateChains[*].confidence` 必须按照本上下文标注（critical/strong/weak），如果你下调了某 hint 的可信度请显式说明。",
        "- `finalJudgment / notRootCauseYet / requiresHumanConfirmation` 三个字段必须保持上述默认值（保守策略）。",
        "",
        "## 完整性摘要",
        *completeness_summary,
        "",
        *((
            "## 证据与分析",
            "",
            "> 使用方式：AI 分析结果应直接填写到每个 `#### AI Analysis — ...` 小节下。",
            "> 保留上方对应 evidence 代码块，方便人工在同一位置核对原始过滤日志和结论。",
            "> 若某来源证据不足，请在对应小节写明 `_本来源无有效结论_` 以及缺口。",
            "",
            evidence_analysis_md,
        ) if unified else (
            "## 证据缓存",
            cache_md,
        )),
    ]).rstrip()


def _strategy_summary(strategy: AnrTypeStrategy) -> dict[str, Any]:
    return {
        "anrType": strategy.anr_type,
        "label": strategy.label,
        "eventBeforeSeconds": strategy.event_before_seconds,
        "logcatBeforeSeconds": strategy.logcat_before_seconds,
        "logcatAfterSeconds": strategy.logcat_after_seconds,
        "groupToleranceSeconds": strategy.group_tolerance_seconds,
        "analysisFocus": list(strategy.analysis_focus),
    }


def _group_id(timestamp: datetime) -> str:
    return f"anr-{timestamp.strftime('%Y%m%d-%H%M%S-%f')[:-3]}"


def _unanchored_group_id(timestamp: datetime | None) -> str:
    if timestamp is None:
        return "anr-unanchored"
    return f"anr-unanchored-{timestamp.strftime('%Y%m%d-%H%M%S-%f')[:-3]}"


def _trace_selected_timestamp(trace: dict[str, Any]) -> datetime | None:
    metadata = trace.get("metadata") or {}
    selected = metadata.get("selectedSectionTimestamp")
    if not selected:
        return None
    return parse_log_timestamp(selected)
