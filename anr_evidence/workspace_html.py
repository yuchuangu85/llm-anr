"""Complete, offline reader view of an accepted ANR workspace."""

from html import escape
import re

from .report_validation import (
    CONSERVATIVE_FLAGS, DELIVERABLE_STATUSES, extract_analysis_slots, markdown_records,
)

REPORT_HTML_NAME = "anr_report.html"
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+)$")
_CLOSING_HASHES = re.compile(r"[ \t]+#+$")
_INLINE = re.compile(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*")
_TABLE_DIVIDER = re.compile(r":?-{3,}:?")
_EVIDENCE_ANCHORS = {
    ("###", "Trace 堆栈"): "trace",
    ("###", "EventLog 事件日志"): "eventlog",
    ("###", "Logcat 系统日志"): "logcat",
    ("####", "AI Analysis — 最终 ANR 综合分析"): "analysis",
}
_FINAL_ANCHORS = {
    ("##", "综合分析结论"): "conclusion",
    ("##", "时间线"): "timeline",
    ("##", "ANR 发生模型"): "model",
    ("##", "模拟操作步骤"): "simulation",
}


def _inline(text: str) -> str:
    parts, start = [], 0
    for match in _INLINE.finditer(text):
        tag, value = ("code", match[1]) if match[1] is not None else ("strong", match[2])
        parts.extend((escape(text[start:match.start()]), f"<{tag}>{escape(value)}</{tag}>"))
        start = match.end()
    parts.append(escape(text[start:]))
    return "".join(parts)


def _table_cells(line: str) -> list[str]:
    line = line.strip()
    if not (line.startswith("|") and line.endswith("|") and len(line) > 2):
        return []
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line[1:-1])]


def _render_prose(lines: list[str]) -> str:
    """Render simple pipe tables; preserve all other prose line breaks."""
    parts, paragraph = [], []
    index = 0
    while index < len(lines):
        headers = _table_cells(lines[index])
        divider = _table_cells(lines[index + 1]) if headers and index + 1 < len(lines) else []
        if not divider or len(headers) != len(divider) or not all(map(_TABLE_DIVIDER.fullmatch, divider)):
            paragraph.append(lines[index])
            index += 1
            continue
        if paragraph:
            parts.append('<p class="prose">' + _inline("\n".join(paragraph)) + '</p>')
            paragraph.clear()
        index += 2
        header = "".join(f'<th scope="col">{_inline(cell)}</th>' for cell in headers)
        rows = []
        while index < len(lines) and len(cells := _table_cells(lines[index])) == len(headers):
            rows.append("<tr>" + "".join(f"<td>{_inline(cell)}</td>" for cell in cells) + "</tr>")
            index += 1
        parts.append(f'<div class="table-wrap"><table><thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')
    if paragraph:
        parts.append('<p class="prose">' + _inline("\n".join(paragraph)) + '</p>')
    return "\n".join(parts)


def _render_slot(text: str, *, logcat_html: str = "") -> str:
    """Render the complete Markdown in order, keeping untrusted markup inert."""
    records, fences, unterminated = markdown_records(text)
    if unterminated:
        return f"<pre><code>{escape(text)}</code></pre>"
    result, prose = [], []
    used_anchors = set()
    in_final_slot = False

    def flush() -> None:
        if prose:
            result.append(_render_prose(prose))
            prose.clear()

    for item in sorted(records + fences, key=lambda item: item["start"]):
        line = item["text"]
        if "language" in item:
            flush()
            block = f"<pre><code>{escape(line)}</code></pre>"
            if item["language"] == "json":
                block = f"<details><summary>查看结构化 JSON</summary>{block}</details>"
            result.append(block)
        elif heading := _HEADING.match(line):
            flush()
            level = min(6, max(3, len(heading[1]) + 1))
            title = _CLOSING_HASHES.sub("", heading[2].rstrip())
            anchors = _FINAL_ANCHORS if in_final_slot else _EVIDENCE_ANCHORS
            section_id = anchors.get((heading[1], title)) if logcat_html else None
            if section_id and section_id not in used_anchors:
                used_anchors.add(section_id)
                result.append(f'<h{level} id="{section_id}">{_inline(title)}</h{level}>')
                if section_id == "logcat":
                    result.append(logcat_html)
            else:
                result.append(f"<h{level}>{_inline(title)}</h{level}>")
        elif logcat_html and line.strip() == "<!-- AI_ANALYSIS_SLOT:final-anr -->":
            flush()
            in_final_slot = True
        elif line.strip():
            prose.append(line)
        else:
            flush()
    flush()
    if logcat_html and "logcat" not in used_anchors:
        result.append(f'<h4 id="logcat">Logcat 系统日志</h4>{logcat_html}')
    return "\n".join(result)


def render_workspace_html(analysis: str, logcat: str, reconstruction: str, acceptance: dict) -> str:
    """Embed the checked Markdown and filtered logs without making new claims."""
    _, errors = extract_analysis_slots(analysis)
    if errors or acceptance["status"] not in DELIVERABLE_STATUSES:
        raise ValueError("Only accepted workspace analyses can be exported.")
    group_id = escape(acceptance["groupId"])
    status = escape(acceptance["status"])
    warnings = "".join(f'<li>{escape(item["message"])}</li>' for item in acceptance["warnings"])
    logcat_html = (
        '<details><summary>展开完整筛选日志（logcat.txt）</summary>'
        + ('' if logcat else '<p>没有保留的 Logcat 行。</p>')
        + f'<pre id="logcat-content"><code>{escape(logcat)}</code></pre></details>'
    )
    analysis_html = _render_slot(analysis, logcat_html=logcat_html)
    flags = " · ".join(f"{key}={str(value).lower()}" for key, value in CONSERVATIVE_FLAGS.items())
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>ANR 分析报告 · {group_id}</title>
<style>
* {{box-sizing:border-box}} body {{margin:0;background:#f3f6fa;color:#14263d;font:16px/1.65 system-ui,sans-serif}}
header {{background:#14263d;color:#fff;padding:2rem 1rem}} header>div,main {{max-width:68rem;margin:auto}}
h1 {{margin:0;font-size:clamp(1.6rem,4vw,2.4rem)}} main {{padding:1rem}}
nav {{display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;margin-bottom:1rem}} a {{color:#17628b}}
section {{background:#fff;border:1px solid #d9e2ed;border-radius:.8rem;padding:clamp(1rem,4vw,2rem);margin-bottom:1rem;overflow-wrap:anywhere}}
.status {{border-inline-start:.3rem solid #996000}} h2 {{margin-top:0}} .prose {{white-space:pre-wrap}}
code,pre {{font-family:ui-monospace,monospace;background:#eff3f8}} code {{padding:.1em .25em}}
pre {{padding:.8rem;border-radius:.4rem;overflow:auto}} pre code {{padding:0}} summary {{cursor:pointer;font-weight:600}} details {{margin:1rem 0}}
#logcat-content {{max-height:34rem}} .table-wrap {{overflow:auto}} table {{border-collapse:collapse;min-width:65%}}
th,td {{padding:.45rem .65rem;border:1px solid #d9e2ed;text-align:left;vertical-align:top}} th {{background:#eff3f8}}
@media print {{body,header {{background:white;color:black}} nav {{display:none}} section {{border:none;padding:.25rem}} pre {{white-space:pre-wrap}}}}
</style></head><body>
<header><div><h1>ANR 分析报告</h1><div>{group_id}</div></div></header>
<main><nav aria-label="报告目录"><a href="#conclusion">综合结论</a><a href="#timeline">时间线</a>
<a href="#model">ANR 发生模型</a><a href="#simulation">模拟操作步骤</a>
<a href="#trace">Trace</a><a href="#eventlog">EventLog</a><a href="#logcat">Logcat / AnrManager</a>
<a href="#process-reconstruction">独立过程重建</a>
<a href="#artifacts">证据与回执</a></nav>
<section class="status"><h2>交付状态：<code>{status}</code></h2>
<p>这是验收时的报告快照。结论仍是候选，根因和修复未确认，模拟未执行。</p>
<p><code>{flags}</code></p>{f"<ul>{warnings}</ul>" if warnings else ""}</section>
<section id="workspace-analysis"><h2>完整分析与证据</h2>{analysis_html}</section>
<section id="process-reconstruction"><h2>独立过程重建</h2>{_render_slot(reconstruction)}</section>
<section id="artifacts"><h2>证据与回执</h2><ul>
<li><a href="anr_analysis.md">分析与证据底稿</a></li><li><a href="logcat.txt">筛选后的 Logcat</a></li>
<li><a href="anr_reconstruction.md">独立过程重建</a> · <a href="anr_reconstruction.json">JSON</a></li>
<li><a href="acceptance.json">验收回执</a></li></ul>
<p>分析摘要：<code>{escape(acceptance["analysisDigest"])}</code><br>
证据版本：<code>{escape(str(acceptance["evidenceRevision"]))}</code></p>
<details><summary>查看完整分析 Markdown 原文</summary><pre id="analysis-markdown"><code>{escape(analysis)}</code></pre></details>
<details><summary>查看完整重建 Markdown 原文</summary><pre id="reconstruction-markdown"><code>{escape(reconstruction)}</code></pre></details>
<p>修改分析或证据后，重新验收并生成这份页面。</p></section>
</main></body></html>
"""
