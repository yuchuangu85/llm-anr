"""Multi-agent AI reasoning pipeline for ANR root-cause analysis.

Provides a provider-agnostic LLM client (Anthropic + OpenAI, zero external
SDKs), dispatches 3 specialized sub-agents (CPU/Memory, Stack/Lock, I/O/Binder),
runs a manager agent to synthesize their findings, and supports iterative
re-probe for hypothesis verification.

Output is compatible with the existing Phase 5/6/7 schemas so the delivery
pipeline (reporter.py, delivery.py) works unchanged.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
from typing import Any

from .ai_context import (
    AiContextOptions,
    AiContextResult,
    ANR_CANDIDATE_FIELDS,
    ANR_REPORT_REQUIREMENTS,
    _merge_analyses,
    build_ai_context,
)
from .anr_strategy import AnrTypeStrategy, strategy_for_package
from .context_flooding import TruncationConfig, truncate_evidence
from .entity_linker import EntityMap, build_entity_map, entity_summary_for_ai
from .evidence_slice import (
    EvidenceSlice,
    annotate_slices_with_tags,
    build_evidence_slices,
    filter_slices_by_importance,
    filter_slices_by_source,
    group_slices_by_source,
)
from .log_filter import LogFilterSpec, filter_timestamp_windows, parse_log_timestamp
from .report_validation import (
    CONSERVATIVE_FLAGS,
    DELIVERABLE_STATUSES,
    FINAL_REPORT_SECTIONS,
    strict_json_loads,
    validate_manager_report,
)
from .weighting import ImportanceLevel


# ── Provider Abstraction ───────────────────────────────────────────────────


class ProviderKind(Enum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"


@dataclass(frozen=True)
class ProviderConfig:
    """Configuration for an LLM API provider."""

    kind: ProviderKind
    model: str
    api_key: str | None = None   # falls back to env var
    max_tokens: int = 4096
    temperature: float = 0.3
    timeout_seconds: float = 120.0
    max_retries: int = 2         # retries on 429/5xx/network errors

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        if self.kind == ProviderKind.ANTHROPIC:
            key = os.environ.get("ANTHROPIC_API_KEY", "")
        else:
            key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise ValueError(
                f"No API key for {self.kind.value}. Set {'ANTHROPIC_API_KEY' if self.kind == ProviderKind.ANTHROPIC else 'OPENAI_API_KEY'} env var."
            )
        return key


@dataclass(frozen=True)
class AgentConfig:
    """Configuration for the AI agent loop."""

    provider: ProviderConfig
    max_iterations: int = 3
    sub_agent_model: str | None = None
    manager_model: str | None = None
    verbose: bool = False
    truncation: TruncationConfig = field(default_factory=TruncationConfig)

    def model_for(self, role: str) -> str:
        if role == "manager" and self.manager_model:
            return self.manager_model
        if role == "sub_agent" and self.sub_agent_model:
            return self.sub_agent_model
        return self.provider.model


# ── Messaging ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AgentMessage:
    role: str     # "system", "user", "assistant"
    content: str


@dataclass
class AgentTurn:
    agent_name: str
    iteration: int
    messages: list[AgentMessage] = field(default_factory=list)
    response: str | None = None
    tokens_used: int = 0
    error: str | None = None


# ── LLM Client ─────────────────────────────────────────────────────────────


class LlmRequestError(RuntimeError):
    """Raised when an LLM API request fails after exhausting retries."""


class LlmClient:
    """Provider-agnostic LLM client supporting Anthropic and OpenAI."""

    def __init__(self, config: ProviderConfig):
        self._config = config

    def _post_json(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        """POST with timeout and bounded retries on 429/5xx/network errors."""

        last_error: Exception | None = None
        for attempt in range(self._config.max_retries + 1):
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self._config.timeout_seconds) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in (429, 500, 502, 503, 504) or attempt >= self._config.max_retries:
                    raise LlmRequestError(f"LLM API request to {url} failed with HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = exc
                if attempt >= self._config.max_retries:
                    raise LlmRequestError(f"LLM API request to {url} failed: {exc}") from exc
            time.sleep(min(2 ** attempt, 8))
        raise LlmRequestError(f"LLM API request to {url} failed: {last_error}")

    def complete(self, messages: list[AgentMessage]) -> str:
        response, _ = self.complete_with_tokens(messages)
        return response

    def complete_with_tokens(self, messages: list[AgentMessage]) -> tuple[str, int]:
        api_key = self._config.resolve_api_key()

        if self._config.kind == ProviderKind.ANTHROPIC:
            return self._complete_anthropic(messages, api_key)
        else:
            return self._complete_openai(messages, api_key)

    def _complete_anthropic(self, messages: list[AgentMessage], api_key: str) -> tuple[str, int]:
        system = ""
        chat_messages: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system":
                system = msg.content
            else:
                chat_messages.append({"role": msg.role, "content": msg.content})

        body: dict[str, Any] = {
            "model": self._config.model,
            "max_tokens": self._config.max_tokens,
            "temperature": self._config.temperature,
            "messages": chat_messages,
        }
        if system:
            body["system"] = system

        data = self._post_json(
            "https://api.anthropic.com/v1/messages",
            body,
            {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )

        content_blocks = data.get("content", [])
        text = "".join(block.get("text", "") for block in content_blocks if block.get("type") == "text")
        usage = data.get("usage", {})
        tokens = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
        return text, tokens

    def _complete_openai(self, messages: list[AgentMessage], api_key: str) -> tuple[str, int]:
        chat_messages: list[dict[str, str]] = []
        for msg in messages:
            chat_messages.append({"role": msg.role, "content": msg.content})

        body = {
            "model": self._config.model,
            "max_tokens": self._config.max_tokens,
            "temperature": self._config.temperature,
            "messages": chat_messages,
        }
        data = self._post_json(
            "https://api.openai.com/v1/chat/completions",
            body,
            {
                "Authorization": f"Bearer {api_key}",
                "content-type": "application/json",
            },
        )

        choices = data.get("choices", [])
        text = choices[0].get("message", {}).get("content", "") if choices else ""
        usage = data.get("usage", {})
        tokens = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        return text, tokens


# ── Sub-Agent Specifications ───────────────────────────────────────────────


@dataclass(frozen=True)
class SubAgentSpec:
    name: str
    display_name: str
    source_kinds: list[str]
    focus_tags: dict[str, list[str]]
    system_prompt: str


SUB_AGENT_SPECS: dict[str, SubAgentSpec] = {
    "cpu_memory": SubAgentSpec(
        name="cpu_memory",
        display_name="CPU/Memory Sub-Agent",
        source_kinds=["trace", "event_log", "kernel_log"],
        focus_tags={
            "trace": ["schedstat", "cpu", "runnable", "nice", "cgrp", "vmwait", "suspend", "gc"],
            "event_log": [
                "am_meminfo", "am_pss", "am_kill", "am_proc_died", "am_uid_idle",
                "battery_level", "battery_status", "power_sleep_continuous",
                "power_screen_state", "power_partial_wake_state",
            ],
            "kernel_log": [
                "sched", "hung task", "lowmemorykiller", "lmkd", "oom",
                "psi", "pressure", "kworker", "irq",
            ],
        },
        system_prompt="""你是一个 Android CPU/内存压力分析专家。
请基于提供的证据片段，分析是否存在以下情况：
1. CPU 调度压力（runnable 线程过多、调度延迟、优先级反转）
2. 内存压力（lowmemorykiller、GC 暂停、VMWAIT 聚集、OOM）
3. 热/电源管理导致的限频或休眠
4. 系统层面的资源争抢

对每个发现，请：
- 引用具体的证据行（给出 content）
- 给出判断和置信度（high/medium/low）
- 说明该发现与 ANR 的可能关联

输出格式：
```json
{
  "findings": [
    {
      "category": "cpu_pressure | memory_pressure | thermal_power | resource_contention",
      "confidence": "high | medium | low",
      "summary": "...",
      "evidence_refs": ["content line 1", "content line 2"],
      "anr_relevance": "..."
    }
  ],
  "overall_assessment": "..."
}
```""",
    ),
    "stack_lock": SubAgentSpec(
        name="stack_lock",
        display_name="Stack/Lock Sub-Agent",
        source_kinds=["trace"],
        focus_tags={
            "trace": [
                "lock", "monitor", "blocked", "waiting to lock", "held mutexes",
                "waitObject", "lockOwnerTid", "futex", "threadState",
                "nativeTopFrame", "javaTopFrame", "looperFrame",
            ],
        },
        system_prompt="""你是一个 Android 线程堆栈/锁分析专家。
请基于提供的 trace 堆栈证据，分析：
1. 主线程的阻塞点（锁等待、monitor contention、futex）
2. 锁的持有者线程信息，以及持有者线程本身的状态
3. 堆栈中的关键帧（native/Java/looper）揭示的阻塞原因
4. 是否存在死锁风险

对每个发现，请：
- 引用具体的证据行（给出 content）
- 给出判断和置信度（high/medium/low）
- 说明该阻塞是否是 ANR 的直接原因

输出格式：
```json
{
  "findings": [
    {
      "category": "lock_contention | monitor_wait | futex_wait | native_block | java_block | deadlock_risk",
      "confidence": "high | medium | low",
      "summary": "...",
      "blocked_thread": "...",
      "owner_thread": "...",
      "key_frames": ["...", "..."],
      "evidence_refs": ["content line 1"],
      "anr_relevance": "..."
    }
  ],
  "overall_assessment": "..."
}
```""",
    ),
    "io_binder": SubAgentSpec(
        name="io_binder",
        display_name="I/O & Binder Sub-Agent",
        source_kinds=["trace", "event_log", "logcat", "kernel_log"],
        focus_tags={
            "trace": [
                "binder", "transaction", "reply", "talkWithDriver", "joinThreadPool",
                "transactNative", "BinderProxy", "backlog", "binderCallKind",
            ],
            "event_log": [
                "am_proc_died", "am_proc_start", "am_kill", "am_anr",
            ],
            "logcat": [
                "activitymanager", "broadcastqueue", "contentprovider",
                "system_server", "slow operation", "timeout",
                "inputdispatcher", "input dispatching timed out", "focused window",
            ],
            "kernel_log": [
                "binder", "blocked for more than", "watchdog",
            ],
        },
        system_prompt="""你是一个 Android Binder/IPC 和 I/O 阻塞分析专家。
请基于提供的证据片段，分析：
1. Binder 调用链（主线程是否在等待 binder 回复、binder 线程池是否饱和、是否存在 backlog）
2. 跨进程通信的模式（广播、ContentProvider、Service 绑定）
3. I/O 或内核层面的阻塞（blocked for more than、watchdog）
4. 使用提供的 Entity Map 跨源关联同一 PID/TID 的相关记录

对每个发现，请：
- 引用具体的证据行（给出 content）
- 给出判断和置信度（high/medium/low）
- 说明该发现与 ANR 的可能关联

输出格式：
```json
{
  "findings": [
    {
      "category": "binder_saturation | binder_reply_wait | ipc_timeout | io_block | kernel_block | cross_process_cascade",
      "confidence": "high | medium | low",
      "summary": "...",
      "cross_source_entity": "PID/TID (optional)",
      "evidence_refs": ["content line 1"],
      "anr_relevance": "..."
    }
  ],
  "overall_assessment": "..."
}
```""",
    ),
}

# ── Manager Agent ──────────────────────────────────────────────────────────

MANAGER_SYSTEM_PROMPT = """你是一个 Android ANR 根因分析的总协调专家。

你将收到 3 个子分析报告（CPU/内存、堆栈/锁、I/O/Binder），以及完整的 ANR 证据摘要。

你的任务：
1. 综合 3 个子报告，交叉验证它们的发现
2. 识别一致的证据链和矛盾的证据
3. 给出按置信度排序的候选根因链路
4. 输出与 Phase 5/6/7 兼容的结构化结论

输出必须是有效的 JSON，包含以下字段：
{
  "candidateChains": [
    {
      "title": "链路标题（中文）",
      "rank": 1,
      "score": 0-100,
      "confidenceLevel": "high | medium | low",
      "signalCategory": "focus_window_issue | input_dispatch_timeout | binder_or_ipc_pressure | scheduler_pressure",
      "rationale": "详细推理过程",
      "limitations": ["限制说明1", "限制说明2"],
      "evidenceRefs": ["证据行1", "证据行2"],
      "notRootCauseYet": true
    }
  ],
  "candidateConclusions": [
    {
      "rank": 1,
      "confidenceLevel": "high | medium | low",
      "statement": "结论陈述（中文）",
      "signalCategory": "...",
      "whyNotFinal": ["非最终原因1"],
      "unresolvedQuestions": ["未解决问题1"],
      "tentative": true
    }
  ],
  "remediationDrafts": [
    {
      "rank": 1,
      "priority": 1-100,
      "title": "修复建议标题（中文）",
      "actionDraft": "具体操作步骤",
      "requiresHumanConfirmation": true
    }
  ],
""" + ANR_CANDIDATE_FIELDS + """
  "finalJudgment": false,
  "notRootCauseYet": true,
  "requiresHumanConfirmation": true,
  "globalLimitations": ["全局限制说明"],
  "reProbeRequest": null
}

如果证据不足以得出任何结论，设置 candidateChains 为空数组，并在 globalLimitations 中说明。
如果某个方向需要更精确的证据（更窄的时间窗口或额外的标签过滤），在 reProbeRequest 中给出：
{
  "reProbeRequest": {
    "beforeSeconds": 3,
    "afterSeconds": 3,
    "sourceKinds": ["logcat", "kernel_log"],
    "additionalTags": ["binder_reply", "binder_transaction"],
    "reason": "需要更精确的时间窗口来验证 binder 锁等待链"
  }
}
如果不需要 re-probe，设置 reProbeRequest 为 null。

Final ANR 的 `## ANR 发生模型`、`## 模拟操作步骤` 适用于所有 ANR 类型；`## 超时输入事件` 仅 input。
本 manager 只输出 JSON，不输出 Markdown 章节；anrModel、simulationSteps 对所有类型给出候选或具体缺口及补证计划，非 input 仅令 inputEventAssessments=[]。
提示不保证响应合规；运行时保存 raw integrated_report 对应的原始响应，返回保守化副本并记录规范化警告，再执行结构、分组及引用验收。验收不代表事实或根因已验证。
每个候选条目用 groupId 标明所属事故，引用仅限该组。多个 ANR 时，顶层保留候选数组、globalLimitations 和保守标志，并增加 groups 数组，覆盖每个唯一 groupId；每个子报告都包含完整的候选数组、模型、步骤和保守标志。
""" + ANR_REPORT_REQUIREMENTS + """

三个候选数组的 JSON 示例（非 input 仅将 inputEventAssessments 改为空数组，保留两个公共数组的候选/缺口内容）：
```json
{
""" + ANR_CANDIDATE_FIELDS.rstrip(",") + """
}
```"""


def _build_sub_agent_prompt(
    spec: SubAgentSpec,
    slices: list[EvidenceSlice],
    entity_map: EntityMap | None,
) -> str:
    """Build the user prompt for a sub-agent from focused evidence slices."""
    grouped = group_slices_by_source(slices)

    lines = [f"# {spec.display_name} 分析任务", ""]
    lines.append("## 证据片段")
    lines.append("")

    for source_kind in spec.source_kinds:
        source_slices = grouped.get(source_kind, [])
        if not source_slices:
            lines.append(f"### {source_kind} (无数据)")
            lines.append("")
            continue
        lines.append(f"### {source_kind} ({len(source_slices)} lines)")
        lines.append("```text")
        for s in source_slices:
            tag_info = f" [{s.tag}]" if s.tag else ""
            delta_info = f" (Δ{s.delta_t_seconds:.1f}s)" if s.delta_t_seconds is not None else ""
            lines.append(f"[groupId={s.group_id}] {s.content}{tag_info}{delta_info}")
        lines.append("```")
        lines.append("")

    if entity_map:
        lines.append(entity_summary_for_ai(entity_map))
        lines.append("")

    lines.append("## 要求")
    lines.append("请严格按照 system prompt 中的 JSON 格式输出分析结果。")
    lines.append("只输出 JSON，不要添加额外解释。")

    return "\n".join(lines)


def _focus_slices_for_sub_agent(
    slices: list[EvidenceSlice],
    spec: SubAgentSpec,
    additional_tags: list[str] | None = None,
) -> list[EvidenceSlice]:
    """Filter and focus evidence slices for a specific sub-agent.

    Keep relevant sources/tags, including the manager's additional probe tags.
    """
    # First filter by source kind
    source_filtered = filter_slices_by_source(slices, source_kinds=spec.source_kinds)

    # If no focus tags specified, return all
    if not spec.focus_tags:
        return source_filtered

    # For slices with tags, keep only those matching focus_tags for their source
    focused: list[EvidenceSlice] = []
    for s in source_filtered:
        if additional_tags and any(tag.lower() in s.content.lower() for tag in additional_tags):
            focused.append(s)
            continue
        if s.tag is None:
            focused.append(s)
            continue
        focus_for_source = spec.focus_tags.get(s.source, [])
        if not focus_for_source:
            focused.append(s)
            continue
        lowered_tag = s.tag.lower()
        if any(ft.lower() in lowered_tag or lowered_tag in ft.lower() for ft in focus_for_source):
            focused.append(s)
        else:
            # Keep all critical slices regardless
            if s.importance == "critical":
                focused.append(s)

    return focused


# ── Re-Probe ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReProbeRequest:
    """A request to re-filter evidence with a narrower window."""

    before_seconds: int
    after_seconds: int
    source_kinds: list[str]
    additional_tags: list[str]
    reason: str
    group_id: str | None = None


def _parse_re_probe_request(data: dict[str, Any]) -> ReProbeRequest | None:
    """Parse a typed request; malformed requests are not equivalent to null."""
    req = data.get("reProbeRequest")
    if req is None:
        return None
    if not isinstance(req, dict) or not req:
        raise ValueError("reProbeRequest must be a nonempty object or null")
    for name in ("beforeSeconds", "afterSeconds"):
        value = req.get(name, 3)
        if type(value) is not int or value < 0:
            raise ValueError(f"reProbeRequest.{name} must be a nonnegative integer")
    sources = req.get("sourceKinds", ["logcat", "kernel_log"])
    allowed_sources = {
        "trace", "event_log", "logcat", "kernel_log", "anr_manager", "meminfo",
        "dumpsys_input", "dumpsys_window", "dumpsys_activity", "binder_logs",
    }
    if not isinstance(sources, list) or not sources or any(not isinstance(item, str) or item not in allowed_sources for item in sources):
        raise ValueError("reProbeRequest.sourceKinds must be a nonempty list of known sources")
    tags = req.get("additionalTags", [])
    if not isinstance(tags, list) or any(not isinstance(item, str) or not item.strip() for item in tags):
        raise ValueError("reProbeRequest.additionalTags must be a list of nonempty strings")
    reason = req.get("reason", "manager requested narrower window")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reProbeRequest.reason must be a nonempty string")
    return ReProbeRequest(
        before_seconds=req.get("beforeSeconds", 3),
        after_seconds=req.get("afterSeconds", 3),
        source_kinds=list(sources),
        additional_tags=list(tags),
        reason=reason,
    )


def _probe_dict(request: ReProbeRequest) -> dict[str, Any]:
    value = {
        "beforeSeconds": request.before_seconds, "afterSeconds": request.after_seconds,
        "sourceKinds": list(request.source_kinds), "additionalTags": list(request.additional_tags),
        "reason": request.reason,
    }
    if request.group_id is not None:
        value["groupId"] = request.group_id
    return value


def _execute_re_probe(
    groups: list[dict[str, Any]],
    request: ReProbeRequest,
    strategy: AnrTypeStrategy,
    *,
    package: dict[str, Any] | None = None,
    max_raw_lines_per_source: int = 60,
) -> list[EvidenceSlice]:
    """Re-probe evidence with a custom window and/or additional tags.

    When *package* is supplied, reaches back into raw unfiltered
    ``package["sources"]`` so the manager can actually widen windows, pull
    previously filtered-out tags, inspect peer traces, or query optional
    ``dumpsys_*`` / ``binder_logs`` sources. Falls back to pre-extracted
    ``groups`` slices when *package* is omitted (e.g. unit tests or
    ``anr_manager``).
    """
    if request.group_id is not None:
        groups = [group for group in groups if group.get("id") == request.group_id]

    selected: list[EvidenceSlice] = []
    seen_keys: set[tuple[str, str, str]] = set()
    raw_sources = (package or {}).get("sources", {}) if isinstance(package, dict) else {}

    if raw_sources:
        tags_lower = [tag.lower() for tag in request.additional_tags if tag.strip()]
        for group in groups:
            gid = str(group.get("id") or "unknown")
            anchor = group.get("anchor") or {}
            anchor_ts = anchor.get("timestamp")
            anchor_dt = parse_log_timestamp(anchor_ts) if isinstance(anchor_ts, str) else None
            for source_kind in request.source_kinds:
                raw_content = (raw_sources.get(source_kind) or {}).get("content", "")
                if not raw_content:
                    continue
                if source_kind in ("logcat", "event_log", "kernel_log") and anchor_dt is not None:
                    spec = LogFilterSpec(
                        source_kind=source_kind,
                        before_seconds=request.before_seconds,
                        after_seconds=request.after_seconds,
                        include_patterns=frozenset(tags_lower),
                        require_pattern=bool(tags_lower),
                    )
                    filtered_res = filter_timestamp_windows(raw_content, [(anchor_dt, spec, f"reprobe-{source_kind}")])[0]
                    for idx, line in enumerate(filtered_res.lines[:max_raw_lines_per_source]):
                        key = (gid, source_kind, line)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        ts = parse_log_timestamp(line, year=anchor_dt.year)
                        delta = round((ts - anchor_dt).total_seconds(), 3) if ts is not None else None
                        matched_tag = next((tag for tag in request.additional_tags if tag.lower() in line.lower()), None)
                        lower = line.lower()
                        importance = "critical" if ("am_anr" in lower or "anrmanager" in lower or "watchdog" in lower) else "warning"
                        selected.append(EvidenceSlice(
                            source=source_kind,
                            timestamp_iso=ts.isoformat() if ts is not None else None,
                            delta_t_seconds=delta,
                            tag=matched_tag,
                            importance=importance,
                            content=line,
                            group_id=gid,
                            line_index=100000 + idx,
                        ))
                elif source_kind in ("trace", "meminfo", "dumpsys_input", "dumpsys_window", "dumpsys_activity", "binder_logs"):
                    matched_lines: list[str] = []
                    for line in raw_content.splitlines():
                        stripped = line.strip()
                        if not stripped:
                            continue
                        if not tags_lower or any(tag in stripped.lower() for tag in tags_lower):
                            matched_lines.append(stripped)
                            if len(matched_lines) >= max_raw_lines_per_source:
                                break
                    for idx, line in enumerate(matched_lines):
                        key = (gid, source_kind, line)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        matched_tag = next((tag for tag in request.additional_tags if tag.lower() in line.lower()), None)
                        selected.append(EvidenceSlice(
                            source=source_kind,
                            timestamp_iso=None,
                            delta_t_seconds=None,
                            tag=matched_tag,
                            importance="warning",
                            content=line,
                            group_id=gid,
                            line_index=100000 + idx,
                        ))

    # Also evaluate group slices (covers anr_manager and package=None callers)
    slices = build_evidence_slices(groups)
    annotated = annotate_slices_with_tags(
        slices,
        event_tags=frozenset(strategy.event_tags),
        logcat_patterns=frozenset(strategy.logcat_patterns),
    )
    filtered = filter_slices_by_source(annotated, source_kinds=request.source_kinds)
    for item in filtered:
        if item.delta_t_seconds is not None and not -request.before_seconds <= item.delta_t_seconds <= request.after_seconds:
            continue
        key = (item.group_id, item.source, item.content)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        matching_tag = next((tag for tag in request.additional_tags if tag.lower() in item.content.lower()), None)
        if matching_tag:
            item = replace(item, tag=matching_tag, importance="critical" if item.importance == "critical" else "warning")
        selected.append(item)
    return selected


def _merge_probe_slices(
    retained: list[EvidenceSlice], additional: list[EvidenceSlice], config: TruncationConfig,
) -> list[EvidenceSlice]:
    """Budget probe additions without evicting evidence already sent to agents."""
    identities = {(item.group_id, item.source, item.line_index, item.content) for item in retained}
    additions = []
    for item in additional:
        identity = (item.group_id, item.source, item.line_index, item.content)
        if identity not in identities:
            identities.add(identity)
            additions.append(item)
    # Existing evidence is protected for truncation only; its original metadata
    # is restored below, so protection does not become a new importance claim.
    protected = [replace(item, importance="critical") for item in retained]
    truncated = truncate_evidence(protected + additions, config)
    originals = {(item.group_id, item.source, item.line_index, item.content): item for item in retained}
    return [originals.get((item.group_id, item.source, item.line_index, item.content), item) for item in truncated.retained_slices]


def _normalize_manager_report(report: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Normalize candidate layers only, never evidence events or phase nodes."""
    normalized = deepcopy(report)
    warnings: list[dict[str, Any]] = []
    flags = {"finalJudgment": False, "notRootCauseYet": True, "requiresHumanConfirmation": True}
    model_flags = {"certainty": "inferred", "validation": "unverified", "executed": False}

    def force(item, values, path):
        for name, expected in values.items():
            if type(item.get(name)) is not type(expected) or item.get(name) != expected:
                warnings.append({"code": "AI_REPORT_NORMALIZED", "path": f"{path}.{name}",
                                 "message": f"Normalized {name} to conservative value {expected!r}; raw response retained in AgentTurn."})
            item[name] = expected

    def visit(payload, path):
        force(payload, flags, path)
        force(payload, {key: value for key, value in model_flags.items() if key in payload}, path)
        for field_name in ("candidateChains", "candidateConclusions", "remediationDrafts", "inputEventAssessments", "anrModel", "simulationSteps"):
            items = payload.get(field_name)
            if not isinstance(items, list):
                continue
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                candidate_path = f"{path}.{field_name}[{index}]"
                force(item, flags, candidate_path)
                if field_name in ("inputEventAssessments", "anrModel", "simulationSteps"):
                    force(item, model_flags, candidate_path)
                else:
                    force(item, {key: value for key, value in model_flags.items() if key in item}, candidate_path)
                if field_name == "candidateConclusions":
                    force(item, {"tentative": True}, candidate_path)
        children = payload.get("groups")
        if isinstance(children, list):
            for index, child in enumerate(children):
                if isinstance(child, dict):
                    visit(child, f"{path}.groups[{index}]")

    if normalized:
        visit(normalized, "report")
    return normalized, warnings


# ── Result Types ───────────────────────────────────────────────────────────


@dataclass
class AiAgentResult:
    """Analysis attempts and their candidate report, not finalized artifacts.

    ``final_turn`` is the last manager attempt, including failed attempts.
    Only ``delivery_readiness`` in DELIVERABLE_STATUSES denotes acceptance.
    """

    package_id: str
    config: AgentConfig
    iterations: list[dict[str, AgentTurn]] = field(default_factory=list)
    final_turn: AgentTurn | None = None
    integrated_report: dict[str, Any] = field(default_factory=dict)
    total_tokens: int = 0
    re_probe_requests: list[ReProbeRequest] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    delivery_readiness: dict[str, Any] = field(default_factory=dict)
    stop_reason: str | None = None
    pending_re_probe: dict[str, Any] | None = None


def _assess_result(
    result: AiAgentResult, groups: list[dict[str, Any]], warnings: list[dict[str, Any]],
    runtime_blockers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    readiness = validate_manager_report(
        result.integrated_report, groups=groups,
        pending_probe=result.pending_re_probe, stop_reason=result.stop_reason,
    )
    readiness["warnings"].extend(deepcopy(warnings))
    readiness["blockers"].extend(runtime_blockers or [])
    readiness["stopReason"] = result.stop_reason
    readiness["checks"]["runtime"] = "fail" if runtime_blockers else "pass"
    if readiness["blockers"]:
        readiness["status"] = "blocked"
    elif readiness["reviewItems"]:
        readiness["status"] = "needs_review"
    elif readiness["status"] == "ready" and readiness["warnings"]:
        readiness["status"] = "ready_with_limitations"
    result.delivery_readiness = readiness
    return readiness


# ── Main Entry Point ───────────────────────────────────────────────────────


def run_ai_agent_analysis(
    package: dict[str, Any],
    *,
    provider_config: ProviderConfig,
    agent_config: AgentConfig | None = None,
    ai_context_options: AiContextOptions | None = None,
) -> AiAgentResult:
    """Run the multi-agent ANR analysis loop.

    1. Build AI context (groups + cache)
    2. Build ESS + EntityMap
    3. For each iteration:
       a. Dispatch 3 sub-agents with focused evidence
       b. Run manager to synthesize
       c. If manager requests re-probe, execute and loop
       d. Retry invalid/review-required reports with validation feedback
       e. Accept only a deliverable readiness status with no pending probe
    4. Return attempts, a conservative candidate report and explicit readiness
    """
    agent_cfg = agent_config or AgentConfig(provider=provider_config)
    ai_opts = ai_context_options or AiContextOptions()
    strategy = strategy_for_package(package, ai_opts.anr_type)
    if type(agent_cfg.max_iterations) is not int or agent_cfg.max_iterations <= 0:
        raise ValueError("max_iterations must be a positive integer")
    clients = {
        role: LlmClient(replace(provider_config, model=agent_cfg.model_for(role)))
        for role in ("sub_agent", "manager")
    }

    result = AiAgentResult(
        package_id=str(package.get("package_id", "unknown")),
        config=agent_cfg,
    )

    # Step 1: Build AI context
    ctx_result = build_ai_context(package, ai_opts)
    groups = ctx_result.groups

    # Step 2: Build ESS + EntityMap + Truncation
    slices = annotate_slices_with_tags(
        build_evidence_slices(groups),
        event_tags=frozenset(strategy.event_tags),
        logcat_patterns=frozenset(strategy.logcat_patterns),
    )
    entity_map = build_entity_map(package)

    # Apply context flooding prevention
    trunc_result = truncate_evidence(slices, agent_cfg.truncation)
    slices = trunc_result.retained_slices

    # Step 3: Iterative agent loop
    active_slices = list(slices)
    active_probe_tags: list[str] = []
    normalization_warnings: list[dict[str, Any]] = []
    runtime_blockers: list[dict[str, Any]] = []
    feedback = None
    previous_manager_response = None

    def complete_turn(turn: AgentTurn, role: str) -> bool:
        try:
            turn.response, turn.tokens_used = clients[role].complete_with_tokens(turn.messages)
        except (LlmRequestError, OSError, ValueError) as exc:
            turn.error = str(exc)
            result.stop_reason = "transport_error" if isinstance(exc, (LlmRequestError, OSError)) else "provider_error"
            result.errors.append(f"Iteration {turn.iteration} {turn.agent_name}: {exc}")
            runtime_blockers.append({"code": "AGENT_REQUEST_FAILED", "path": turn.agent_name,
                                     "message": f"{result.stop_reason}: {exc}"})
            _assess_result(result, groups, normalization_warnings, runtime_blockers)
            return False
        result.total_tokens += turn.tokens_used
        if agent_cfg.verbose:
            print(f"[{turn.agent_name}] iter={turn.iteration} tokens={turn.tokens_used}")
        return True

    for iteration in range(agent_cfg.max_iterations):
        iteration_turns: dict[str, AgentTurn] = {}
        result.iterations.append(iteration_turns)

        # 3a. Dispatch sub-agents
        for spec_name, spec in SUB_AGENT_SPECS.items():
            focused = _focus_slices_for_sub_agent(active_slices, spec, active_probe_tags)
            prompt = _build_sub_agent_prompt(spec, focused, entity_map)

            messages = [
                AgentMessage(role="system", content=spec.system_prompt),
                AgentMessage(role="user", content=prompt),
            ]
            turn = AgentTurn(
                agent_name=spec_name,
                iteration=iteration,
                messages=messages,
            )
            iteration_turns[spec_name] = turn
            if not complete_turn(turn, "sub_agent"):
                return result

        # 3b. Run manager
        manager_prompt = _build_manager_prompt(
            iteration_turns, groups, entity_map, strategy,
            evidence_slices=active_slices, validation_feedback=feedback,
            previous_response=previous_manager_response,
        )
        manager_messages = [
            AgentMessage(role="system", content=MANAGER_SYSTEM_PROMPT),
            AgentMessage(role="user", content=manager_prompt),
        ]
        manager_turn = AgentTurn(
            agent_name="manager",
            iteration=iteration,
            messages=manager_messages,
        )
        iteration_turns["manager"] = manager_turn
        result.final_turn = manager_turn
        if not complete_turn(manager_turn, "manager"):
            return result
        manager_text = manager_turn.response or ""
        previous_manager_response = manager_text
        runtime_blockers = []

        # 3c. Parse manager output
        parsed = _parse_manager_json(manager_text)
        if parsed is None:
            message = "Manager must return one strict JSON object (raw or fenced); duplicate keys, non-finite numbers and trailing text are rejected."
            result.errors.append(f"Iteration {iteration}: failed to parse manager JSON")
            runtime_blockers.append({"code": "INVALID_MANAGER_JSON", "path": "report", "message": message})
            feedback = _assess_result(result, groups, normalization_warnings, runtime_blockers)
            continue

        try:
            normalized, warnings = _normalize_manager_report(parsed)
        except RecursionError:
            message = "Manager JSON exceeds supported normalization nesting; return a shallower complete report."
            result.errors.append(f"Iteration {iteration}: {message}")
            runtime_blockers.append({"code": "INVALID_MANAGER_JSON", "path": "report", "message": message})
            feedback = _assess_result(result, groups, normalization_warnings, runtime_blockers)
            continue
        result.integrated_report = normalized
        normalization_warnings.extend({**warning, "iteration": iteration} for warning in warnings)
        result.pending_re_probe = None
        # Group reports may also request probes; none may disappear merely
        # because the manager used the multi-ANR envelope.
        probe_reports = [("report", parsed, None)]
        children = parsed.get("groups")
        if isinstance(children, list):
            probe_reports.extend((f"report.groups[{index}]", child, child.get("groupId"))
                                 for index, child in enumerate(children) if isinstance(child, dict))
        re_probes = []
        pending = []
        for path, probe_report, group_id in probe_reports:
            if probe_report.get("reProbeRequest") is None:
                continue
            raw_probe = probe_report["reProbeRequest"]
            try:
                request = _parse_re_probe_request(probe_report)
                if path != "report" and (not isinstance(group_id, str) or group_id not in {group.get("id") for group in groups}):
                    raise ValueError("reProbeRequest must belong to a known groupId")
            except ValueError as exc:
                value = deepcopy(raw_probe) if isinstance(raw_probe, dict) else {"invalidRequest": deepcopy(raw_probe)}
                if group_id is not None:
                    value["groupId"] = group_id
                pending.append(value)
                result.errors.append(f"Iteration {iteration} {path}: {exc}")
                runtime_blockers.append({"code": "INVALID_REPROBE_REQUEST", "path": f"{path}.reProbeRequest", "message": str(exc)})
                continue
            request = replace(request, group_id=group_id)
            re_probes.append(request)
            result.re_probe_requests.append(request)
            pending.append(_probe_dict(request))
        if pending:
            result.pending_re_probe = pending[0] if len(pending) == 1 else {"requests": pending}
        if runtime_blockers:
            feedback = _assess_result(result, groups, normalization_warnings, runtime_blockers)
            continue

        feedback = _assess_result(result, groups, normalization_warnings)

        if re_probes:
            if iteration == agent_cfg.max_iterations - 1:
                break
            additional = []
            for request in re_probes:
                additional.extend(_execute_re_probe(groups, request, strategy, package=package))
                active_probe_tags.extend(request.additional_tags)
                if agent_cfg.verbose:
                    print(f"[re-probe] iter={iteration} group={request.group_id} window={request.before_seconds}s/{request.after_seconds}s tags={request.additional_tags}")
            active_slices = _merge_probe_slices(active_slices, additional, agent_cfg.truncation)
            active_probe_tags = list(dict.fromkeys(active_probe_tags))
            result.pending_re_probe = None
            continue

        if feedback["status"] in DELIVERABLE_STATUSES:
            result.stop_reason = "accepted"
            _assess_result(result, groups, normalization_warnings)
            return result
        result.errors.append(f"Iteration {iteration}: manager report validation status {feedback['status']}")

    result.stop_reason = "iteration_limit"
    limit_issue = {"code": "AGENT_ITERATION_LIMIT", "path": "max_iterations",
                   "message": "Iteration budget exhausted; retain unresolved requests and assess remaining assertions, not root-cause truth."}
    (normalization_warnings if result.integrated_report else runtime_blockers).append(limit_issue)
    _assess_result(result, groups, normalization_warnings, runtime_blockers)
    result.delivery_readiness["checks"]["runtime"] = "incomplete"
    result.errors.append("Max iterations reached without an accepted report.")
    return result


_GESTURE_SKILL_SIGNALS = (
    "recents_animation_input_consumer",
    "otheractivityinputconsumer",
    "absswipeuphandler",
    "startrecentsanimation",
    "ontasksappeared",
    "finishrecentsanimation",
    "mrecentsanimationstartpending",
)


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            return parts[2].strip()
    return text.strip()


def load_relevant_skill_guidance(
    groups: list[dict[str, Any]],
    strategy: AnrTypeStrategy,
    *,
    skills_root: Path | None = None,
    max_chars_per_skill: int = 1600,
) -> list[dict[str, str]]:
    """Load compact specialized skill SOPs relevant to the current ANR groups."""
    root = skills_root or (Path(__file__).resolve().parent.parent / "skills")
    if not root.is_dir():
        return []
    group_types = {strategy.anr_type}
    evidence_blob_parts: list[str] = []
    for group in groups:
        gtype = (group.get("strategy") or {}).get("anrType")
        if isinstance(gtype, str):
            group_types.add(gtype)
        anchor_line = (group.get("anchor") or {}).get("line") or ""
        evidence_blob_parts.append(anchor_line)
        for key in ("eventLog", "logcat"):
            evidence_blob_parts.extend((group.get(key) or {}).get("lines", [])[:40])
    blob_lower = "\n".join(evidence_blob_parts).lower()

    selected_paths: list[tuple[str, Path]] = []
    if "no_focus_window" in group_types or "does not have a focused window" in blob_lower:
        selected_paths.append(("no-focused-window-anr-analysis", root / "no-focused-window-anr-analysis" / "SKILL.md"))
    if "input_dispatching_timeout" in group_types:
        selected_paths.append(("input-dispatch-timeout-anr-analysis", root / "input-dispatch-timeout-anr-analysis" / "SKILL.md"))
    if (
        ("input_dispatching_timeout" in group_types or "no_focus_window" in group_types or "not_visible" in blob_lower)
        and any(sig in blob_lower for sig in _GESTURE_SKILL_SIGNALS)
    ):
        selected_paths.append(("gesture-anr-analysis", root / "gesture-anr-analysis" / "SKILL.md"))

    loaded: list[dict[str, str]] = []
    for name, path in selected_paths:
        if not path.is_file():
            continue
        try:
            body = _strip_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if len(body) > max_chars_per_skill:
            body = body[:max_chars_per_skill].rstrip() + "\n...(truncated)"
        loaded.append({"name": name, "path": str(path), "excerpt": body})
    return loaded


def _build_manager_prompt(
    sub_results: dict[str, AgentTurn],
    groups: list[dict[str, Any]],
    entity_map: EntityMap | None,
    strategy: AnrTypeStrategy,
    *,
    evidence_slices: list[EvidenceSlice] | None = None,
    validation_feedback: dict[str, Any] | None = None,
    previous_response: str | None = None,
) -> str:
    """Build the user prompt for the manager agent."""
    lines = ["# Manager: 综合根因分析", ""]

    # Strategy context
    lines.append("## ANR 类型")
    lines.append(f"- 类型: `{strategy.anr_type}` ({strategy.label})")
    lines.append(f"- 分析重点: {'; '.join(strategy.analysis_focus)}")
    lines.append("")

    # Inject relevant domain skills (no-focused-window, input-dispatch-timeout, gesture)
    skill_guides = load_relevant_skill_guidance(groups, strategy)
    if skill_guides:
        lines.append("## 领域专项分析技能指引")
        for guide in skill_guides:
            lines.append(f"### Skill: `{guide['name']}`")
            lines.append(guide["excerpt"])
            lines.append("")

    # Surface compact P1 dumpsys / cascade summaries when available
    extra_context = [
        {
            "groupId": g.get("id"),
            **({"dumpsysSummary": g["dumpsysSummary"]} if g.get("dumpsysSummary") else {}),
            **({"relatedGroups": g["relatedGroups"]} if g.get("relatedGroups") else {}),
            **({"debugStore": g["trace"]["debugStore"]} if (g.get("trace") or {}).get("debugStore") else {}),
        }
        for g in groups
        if g.get("dumpsysSummary") or g.get("relatedGroups") or (g.get("trace") or {}).get("debugStore")
    ]
    if extra_context:
        lines.append("## 补充结构化诊断上下文（Dumpsys / Binder / Debug Store / 级联组）")
        lines.append(json.dumps(extra_context, ensure_ascii=False))
        lines.append("")

    # Sub-agent reports
    lines.append("## 子分析报告")
    for name, turn in sub_results.items():
        if name == "manager":
            continue
        lines.append(f"### {name}")
        if turn.response:
            lines.append(turn.response)
        else:
            lines.append("_(无响应)_")
        lines.append("")

    # Entity map
    if entity_map:
        lines.append(entity_summary_for_ai(entity_map))
        lines.append("")

    # Group summary
    summary_lines = [f"- `{g.get('id', '?')}` complete=`{g.get('completeness', {}).get('complete', '?')}`"
                     for g in groups]
    lines.append("## ANR 组完整性")
    lines.extend(summary_lines)
    lines.append("")

    if evidence_slices is not None:
        event_ids: dict[tuple[str, str], list[str]] = {}
        for group in groups:
            for event in group.get("reconstruction", {}).get("events", []):
                if isinstance(event, dict) and isinstance(event.get("rawLine"), str) and isinstance(event.get("eventId"), str):
                    event_ids.setdefault((group.get("id"), event["rawLine"]), []).append(event["eventId"])
        lines.append("## Scoped evidence references (only current group IDs/raw lines may be cited)")
        lines.append(json.dumps([
            {"groupId": item.group_id, "source": item.source, "rawLine": item.content,
             "supportingEventIds": event_ids.get((item.group_id, item.content), [])}
            for item in evidence_slices
        ], ensure_ascii=False))
        lines.append("")

    incident_scenarios = []
    input_assessments = []
    for group in groups:
        scenario = group.get("incidentScenario")
        if scenario is None:
            scenario = group.get("reconstruction", {}).get("incidentScenario")
        if isinstance(scenario, dict):
            incident_scenarios.append({"groupId": group.get("id"), "incidentScenario": scenario})
        assessment = group.get("inputAnr")
        if assessment is None:
            assessment = group.get("reconstruction", {}).get("inputAnr")
        if isinstance(assessment, dict):
            input_assessments.append({"groupId": group.get("id"), "inputAnr": assessment})
    if incident_scenarios:
        lines.append("## 已有 ANR 发生场景（所有类型的派生摘要，不是新增观测）")
        lines.append(json.dumps(incident_scenarios, ensure_ascii=False, indent=2))
        lines.append("按 groupId 和当前 ANR 类型核验模型、步骤与缺失参数；派生摘要不升级为事实，不替代原始证据。")
        lines.append("")
    if input_assessments:
        lines.append("## 已有输入事件评估（派生摘要，不是新增观测）")
        lines.append(json.dumps(input_assessments, ensure_ascii=False, indent=2))
        lines.append("仅引用对应 groupId 内已有证据；派生字段或 AI 引用不升级为事实，不补造缺失身份。")
        lines.append("")

    if validation_feedback is not None:
        lines.append("## Runtime validation feedback")
        lines.append("The previous response was not accepted. Return a complete corrected report, preserving valid evidence and group scope; do not claim that references or causes are verified.")
        lines.append("Required arrays: candidateChains, candidateConclusions, remediationDrafts, globalLimitations, inputEventAssessments, anrModel, simulationSteps. Include conservative flags; anrModel and simulationSteps must contain candidates or explicit evidence gaps.")
        lines.append(json.dumps({"deliveryReadiness": validation_feedback, "previousResponse": previous_response}, ensure_ascii=False))
        lines.append("")

    lines.append("## 要求")
    lines.append(ANR_REPORT_REQUIREMENTS)
    lines.append("请严格按照 system prompt 中的 JSON 格式输出综合结论。只输出 JSON。")

    return "\n".join(lines)


def _parse_manager_json(text: str) -> dict[str, Any] | None:
    """Parse JSON output from the manager agent. Handles ```json fences."""
    if not text:
        return None
    json_text = text.strip()
    fence_match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", json_text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        json_text = fence_match.group(1)
    try:
        parsed = strict_json_loads(json_text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


# ── Bridge: write multi-agent output into 4-slot anr_ai_context workspace ──


def _format_bullets(items: list[Any], fallback: str) -> str:
    rendered = []
    for item in items:
        if isinstance(item, dict):
            text = item.get("summary") or item.get("statement") or item.get("title") or item.get("actionDraft") or json.dumps(item, ensure_ascii=False)
            rendered.append(f"- {text}")
        elif isinstance(item, str) and item.strip():
            rendered.append(f"- {item.strip()}")
    return "\n".join(rendered) if rendered else f"- {fallback}"


def _sanitize_slot_prose(text: str, *, max_chars: int = 2400) -> str:
    """Keep sub-agent prose safe inside 4-slot Markdown (no unclosed fences or colliding headings)."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "…"
    cleaned = cleaned.replace("```", "'''").replace("~~~", "'''")
    # Neutralize headings that could collide with slot boundaries or FINAL_REPORT_SECTIONS
    cleaned = re.sub(r"(?m)^(#{1,3})\s+", "#### ", cleaned)
    # Neutralize angle-bracket placeholders like <foo> that trip placeholder detection
    cleaned = re.sub(r"<([^<>\n]{1,160})>", r"[\1]", cleaned)
    return cleaned


def write_agent_result_to_workspace(
    agent_result: AiAgentResult,
    workspace_root: str | Path,
) -> dict[str, Any]:
    """Write an ``AiAgentResult`` back into the 4-slot ``anr_analysis.md`` workspace
    and refresh independent reconstruction.

    Preserves conservative flags (``finalJudgment=false``, ``notRootCauseYet=true``,
    ``requiresHumanConfirmation=true``, ``executed=false``) and never bypasses
    explicit ``--finalize`` acceptance.
    """
    from .reconstruction import refresh_reconstruction

    root = Path(workspace_root)
    index_path = root / "index.json"
    if not index_path.is_file():
        raise FileNotFoundError(f"Workspace index.json not found under `{root}`")
    index = json.loads(index_path.read_text(encoding="utf-8"))
    report = agent_result.integrated_report or {}
    scoped_reports = {
        item.get("groupId"): item
        for item in (report.get("groups") or [])
        if isinstance(item, dict) and isinstance(item.get("groupId"), str)
    }
    last_turns = agent_result.iterations[-1] if agent_result.iterations else {}
    stack_resp = _sanitize_slot_prose((last_turns.get("stack_lock").response or "") if last_turns.get("stack_lock") else "")
    io_resp = _sanitize_slot_prose((last_turns.get("io_binder").response or "") if last_turns.get("io_binder") else "")
    cpu_resp = _sanitize_slot_prose((last_turns.get("cpu_memory").response or "") if last_turns.get("cpu_memory") else "")

    updated_groups: list[dict[str, Any]] = []
    for group in index.get("groups", []):
        gid = group["id"]
        group_dir = root / gid
        analysis_path = group_dir / "anr_analysis.md"
        recon_path = group_dir / "anr_reconstruction.json"
        if not analysis_path.is_file():
            continue
        recon = json.loads(recon_path.read_text(encoding="utf-8")) if recon_path.is_file() else {}
        group_anr_type = recon.get("anrType") or (group.get("strategy") or {}).get("anrType") or "unknown"
        grev = scoped_reports.get(gid, report)

        chains = grev.get("candidateChains") or []
        conclusions = grev.get("candidateConclusions") or []
        remediations = grev.get("remediationDrafts") or []
        gaps = list(grev.get("globalLimitations") or grev.get("evidenceGaps") or ["多智能体候选结论尚需人工复核原始日志与堆栈。"])
        valid_event_ids = {
            ev.get("eventId") for ev in (recon.get("events") or [])
            if isinstance(ev, dict) and isinstance(ev.get("eventId"), str)
        }
        valid_raw_lines = {
            ev.get("rawLine") for ev in (recon.get("events") or [])
            if isinstance(ev, dict) and isinstance(ev.get("rawLine"), str)
        }

        def _filter_refs(refs: Any) -> list[str]:
            if not isinstance(refs, list):
                return []
            return [r for r in refs if isinstance(r, str) and (r in valid_event_ids or r in valid_raw_lines)]
        def _clean_model_items(items: Any, default_item: dict[str, Any] | None) -> list[dict[str, Any]]:
            cleaned: list[dict[str, Any]] = []
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    entry = deepcopy(item)
                    for ref_key in ("supportingEventIds", "evidenceRefs", "evidence", "supportingEvidenceRefs"):
                        if ref_key in entry:
                            entry[ref_key] = _filter_refs(entry[ref_key])
                    entry.update(CONSERVATIVE_FLAGS)
                    entry["certainty"] = "inferred"
                    entry["validation"] = "unverified"
                    entry["executed"] = False
                    cleaned.append(entry)
            if not cleaned and default_item is not None:
                cleaned.append(default_item)
            return cleaned

        anr_model = _clean_model_items(
            grev.get("anrModel"),
            {
                "summary": "多智能体候选发生模型尚未经过逐事件实测核验，需人工对照日志补证。",
                "supportingEventIds": [],
                "uncertainties": ["自动综合阶段未验证连续阻塞与有效超时。"],
                "certainty": "inferred",
                "validation": "unverified",
                "executed": False,
                **CONSERVATIVE_FLAGS,
            },
        )
        sim_steps = _clean_model_items(
            grev.get("simulationSteps"),
            {
                "summary": "候选未执行核验计划：补齐前置条件并采集完整 EventLog/Logcat/Trace。",
                "supportingEventIds": [],
                "uncertainties": ["未执行真机复现，不保证复现成功。"],
                "certainty": "inferred",
                "validation": "unverified",
                "executed": False,
                **CONSERVATIVE_FLAGS,
            },
        )
        input_assessments = (
            _clean_model_items(grev.get("inputEventAssessments"), None)
            if group_anr_type in {"input_dispatching_timeout", "no_focus_window"}
            else []
        )
        top_desc = (
            (conclusions[0].get("statement") if conclusions and isinstance(conclusions[0], dict) else None)
            or (chains[0].get("summary") or chains[0].get("title") if chains and isinstance(chains[0], dict) else None)
            or "多智能体综合候选分析（需人工确认）"
        )

        cleaned_chains = []
        for idx, ch in enumerate(chains, 1):
            if not isinstance(ch, dict):
                continue
            cleaned_chains.append({
                "rank": ch.get("rank", idx),
                "confidence": ch.get("confidence") or ch.get("confidenceLevel") or "weak",
                "summary": ch.get("summary") or ch.get("title") or ch.get("rationale") or "候选根因链",
                "evidence": _filter_refs(ch.get("evidenceRefs") or ch.get("evidence") or []),
                **CONSERVATIVE_FLAGS,
            })
        remediation_strings = [
            (r.get("actionDraft") or r.get("title") or str(r)) if isinstance(r, dict) else str(r)
            for r in remediations
        ] or ["请人工复核原始 Trace/EventLog/Logcat 后制定针对性修复方案。"]

        final_json = {
            "groupId": gid,
            "anrType": group_anr_type,
            "primaryRootCauseHintId": None,
            "primaryRootCauseDescription": str(top_desc)[:160],
            "supportingHintIds": [],
            "blockingThread": {"tid": None, "name": None, "frame": None},
            "ownerThread": {"tid": None, "name": None, "frame": None},
            "sourceAnalyses": {
                "trace": {"summary": "多智能体 Stack/Lock 子分析摘要（候选未确认）。", "keyEvidence": [], "gaps": ["需人工对照完整 Trace 核验。"]},
                "eventLog": {"summary": "多智能体 EventLog 时序分析摘要（候选未确认）。", "keyEvidence": [], "gaps": ["需人工对照 EventLog 原文核验。"]},
                "logcat": {"summary": "多智能体 I/O/Binder 与 CPU/Memory 子分析摘要（候选未确认）。", "keyEvidence": [], "gaps": ["需人工对照 logcat.txt 与 AnrManager 核验。"]},
            },
            "candidateChains": cleaned_chains,
            "inputEventAssessments": input_assessments,
            "anrModel": anr_model,
            "simulationSteps": sim_steps,
            "remediationSuggestions": remediation_strings,
            "evidenceGaps": [str(g) for g in gaps if str(g).strip()],
            **CONSERVATIVE_FLAGS,
        }

        trace_slot = f"### 多智能体 Trace/锁专项摘要\n\n{stack_resp or '_本来源无有效结论_（多智能体未返回堆栈子分析，需人工复核 Trace 原文）。'}"
        eventlog_slot = f"### 多智能体 EventLog / 系统资源专项摘要\n\n{cpu_resp or '_本来源无有效结论_（多智能体未返回事件日志/资源子分析，需人工复核 EventLog 原文）。'}"
        logcat_slot = f"### 多智能体 Logcat / Binder / I/O 专项摘要\n\n{io_resp or '_本来源无有效结论_（多智能体未返回 Logcat/Binder 子分析，需人工复核 logcat.txt）。'}"

        section_bodies = {
            "综合分析结论": f"- **ANR 类型**：`{group_anr_type}`\n- **候选概述**：{top_desc}\n- **保守声明**：以下为多智能体候选输出，未确认根因，需人工复核。",
            "时间线": "- 请结合 `anr_reconstruction.md` 与原始 EventLog/Logcat 核对关键时间线里程碑（时间先后不等于因果）。",
            "Trace 证据分析": stack_resp[:800] if stack_resp else "_无保留证据_（详见 Trace 槽位与原始堆栈）。",
            "EventLog 证据分析": cpu_resp[:800] if cpu_resp else "_无保留证据_（详见 EventLog 槽位与原始事件日志）。",
            "Logcat 与 AnrManager 证据分析": io_resp[:800] if io_resp else "_无保留证据_（详见 Logcat 槽位与 `logcat.txt`）。",
            "直接阻塞点": f"- 候选阻塞方向：{top_desc}（仍需人工核对主线程栈与跨进程对端证据）。",
            "候选根因链": _format_bullets(cleaned_chains, "当前未生成明确候选根因链，请先补证。"),
            "超时输入事件": (
                _format_bullets(input_assessments, "未识别具体超时输入事件，区分 reason 事件与真正最早到期条目；`triggeringEvent=null`。")
                if group_anr_type in {"input_dispatching_timeout", "no_focus_window"}
                else "不适用（input 专项）。"
            ),
            "ANR 发生模型": _format_bullets(anr_model, "见结构化 JSON 中的候选模型与证据缺口。"),
            "模拟操作步骤": _format_bullets(sim_steps, "候选未执行、不保证复现；见结构化 JSON 中的补证与核验计划。"),
            "证据质量": _format_bullets(final_json["evidenceGaps"], "自动分析结果仍为候选，需人工复核完整日志。"),
            "修复建议": _format_bullets(remediation_strings, "人工确认根因后再实施修复。"),
        }
        final_parts = [f"## {title}\n{section_bodies[title]}" for title in FINAL_REPORT_SECTIONS]
        final_parts.append("```json\n" + json.dumps(final_json, ensure_ascii=False, indent=2) + "\n```")
        final_slot = "\n\n".join(final_parts)

        merged = _merge_analyses(
            analysis_path.read_text(encoding="utf-8"),
            {
                "trace": trace_slot,
                "eventlog": eventlog_slot,
                "logcat-anrmanager": logcat_slot,
                "final-anr": final_slot,
            },
        )
        analysis_path.write_text(merged, encoding="utf-8")
        refresh_reconstruction(group_dir)
        updated_groups.append({"id": gid, "analysisPath": str(analysis_path)})

    return {
        "workspaceRoot": str(root),
        "updatedGroups": updated_groups,
        "deliveryReadiness": agent_result.delivery_readiness,
        "stopReason": agent_result.stop_reason,
    }


# ── Convenience: run agent from CLI ────────────────────────────────────────


def run_ai_agent_from_cli(
    input_path: str,
    *,
    provider: str = "anthropic",
    model: str | None = None,
    api_key: str | None = None,
    max_iterations: int = 3,
    verbose: bool = False,
    out_dir: str | None = None,
) -> AiAgentResult:
    """Convenience entry point for running the AI agent from a CLI or script.

    Loads a package from the given path (fixture/directory/archive), configures
    the LLM provider, and runs the full multi-agent analysis.
    """
    from .extractor import load_package_from_path

    package = load_package_from_path(input_path)

    provider_kind = ProviderKind.ANTHROPIC if provider.lower() == "anthropic" else ProviderKind.OPENAI
    default_model = "claude-sonnet-4-20250514" if provider_kind == ProviderKind.ANTHROPIC else "gpt-4o"
    provider_config = ProviderConfig(
        kind=provider_kind,
        model=model or default_model,
        api_key=api_key,
    )
    agent_config = AgentConfig(
        provider=provider_config,
        max_iterations=max_iterations,
        verbose=verbose,
    )
    ai_opts = AiContextOptions(out_dir=out_dir) if out_dir else AiContextOptions()

    return run_ai_agent_analysis(
        package,
        provider_config=provider_config,
        agent_config=agent_config,
        ai_context_options=ai_opts,
    )


def _is_archive_path(path) -> bool:
    from pathlib import Path
    path = Path(path) if isinstance(path, str) else path
    suffixes = [s.lower() for s in path.suffixes]
    if not suffixes:
        return False
    if suffixes[-1] == ".zip":
        return True
    return any(s in {".tar", ".gz", ".tgz", ".bz2", ".xz"} for s in suffixes)
