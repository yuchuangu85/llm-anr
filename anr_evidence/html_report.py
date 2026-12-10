"""Standalone, presentation-only HTML reports for ANR analysis drafts."""

from __future__ import annotations

from copy import deepcopy
from html import escape
from typing import Any

from .reporter import _coerce_report_input


def _e(value: Any) -> str:
    return escape("" if value is None else str(value), quote=True)


def _value(value: Any) -> str:
    if isinstance(value, dict):
        return '<dl>' + ''.join(f'<dt>{_e(key)}</dt><dd>{_value(item)}</dd>' for key, item in value.items()) + '</dl>'
    if isinstance(value, list):
        return _items(value)
    return _e(value)


def _items(values: list[Any] | None, *, cls: str = "") -> str:
    if not values:
        return '<p class="muted">None reported.</p>'
    return '<ul class="' + _e(cls) + '">' + "".join(f"<li>{_value(item)}</li>" for item in values) + "</ul>"


def _copy_button(text: str, label: str = "Copy") -> str:
    return f'<button class="copy" type="button" data-copy="{_e(text)}" aria-label="{_e(label)}">⧉ {label}</button>'


def render_analysis_report_html(package: dict[str, Any]) -> str:
    """Render a self-contained HTML analysis report with offline copy controls.

    The HTML is a derived presentation layer; it does not alter acceptance artifacts
    or turn candidate/inferred evidence into observed facts.
    """
    analysis = _coerce_report_input(package)
    metadata = analysis["metadata"]
    classification = analysis["classification"]
    anchors = analysis["anchors"]
    summary = analysis.get("signalSummary", {})
    scenario = deepcopy(analysis.get("incidentScenario") or {})
    top = analysis.get("topConclusion") or {}
    timeline = analysis.get("timeline", [])
    chains = analysis.get("candidateChains", [])
    remediations = analysis.get("remediationDrafts", [])
    warnings = analysis.get("warnings", [])
    gaps = scenario.get("evidenceGaps", []) or analysis.get("globalLimitations", [])
    package_id = metadata.get("packageId") or "ANR analysis"
    detected = classification.get("detectedType") or "unknown"
    anchor = (anchors.get("primaryAnchor") or {}).get("timestamp") or "Not available"
    top_statement = top.get("statement") or "No candidate conclusion generated."
    source_counts = summary.get("sourceCounts", {})
    coverage = ", ".join(f"{_e(k)}: {v}" for k, v in sorted(source_counts.items())) or "No source counts"
    readiness = metadata.get("deliveryReadiness") or "draft"

    timeline_html = []
    for index, item in enumerate(timeline, 1):
        ref = f"evidence-{index}"
        certainty = item.get("certainty") or item.get("status") or "observed"
        timeline_html.append(
            f'<article class="event { _e(str(certainty).lower()) }" id="{ref}">'
            f'<div class="event-head"><span class="badge">{_e(certainty)}</span>'
            f'<time>{_e(item.get("timestamp"))}</time><span>{_e(item.get("sourceKind"))}</span>'
            f'<span>{_e(item.get("recordType"))}</span></div>'
            f'<p>{_e(item.get("summary"))}</p>{_copy_button(str(item.get("summary") or ""), "Copy evidence")}</article>'
        )
    if not timeline_html:
        timeline_html.append('<p class="muted">No timeline entries available.</p>')

    chain_html = []
    conclusions = analysis.get("candidateConclusions", []) or []
    conclusion_html = "".join(
        f'<article class="card"><div class="card-title"><h3>Alternative candidate {_e(item.get("rank"))}</h3>'
        f'<span class="pill">{_e(item.get("confidenceLevel"))}</span></div><p>{_e(item.get("statement"))}</p>'
        f'<small>Signal: {_e(item.get("signalCategory"))} · Score: {_e(item.get("score"))}</small></article>'
        for item in conclusions
    ) or '<p class="muted">No alternative candidates generated.</p>'
    findings = analysis.get("findings", [])
    finding_html = "".join(
        f'<li><strong>{_e(item.get("severity"))}</strong> · {_e(item.get("message"))}'
        f' <code>{_e(item.get("type"))}/{_e(item.get("key"))}</code></li>'
        for item in findings
    ) or '<li class="muted">No additional findings.</li>'
    for chain in chains:
        refs = chain.get("evidenceRefs", [])
        ref_html = " ".join(f'<code class="ref">{_e(ref)}</code>' for ref in refs) or '<span class="muted">None</span>'
        chain_html.append(
            '<article class="card"><div class="card-title"><h3>' + _e(chain.get("title")) + '</h3>'
            + f'<span class="pill">Rank {_e(chain.get("rank"))} · {_e(chain.get("confidenceLevel"))}</span></div>'
            + f'<p>{_e(chain.get("rationale"))}</p><dl><dt>Signal</dt><dd>{_e(chain.get("signalCategory"))}</dd>'
            + f'<dt>Evidence</dt><dd>{ref_html}</dd><dt>Limitations</dt><dd>{_items(chain.get("limitations"))}</dd></dl></article>'
        )
    if not chain_html:
        chain_html.append('<p class="muted">No candidate chains generated.</p>')

    remediation_html = []
    for draft in remediations:
        action = draft.get("actionDraft") or "No action draft"
        remediation_html.append(
            f'<article class="card"><div class="card-title"><h3>{_e(draft.get("title"))}</h3>'
            f'<span class="pill priority">{_e(draft.get("priority"))}</span></div><p>{_e(action)}</p>'
            f'<small>Human confirmation required: {_e(draft.get("requiresHumanConfirmation"))}</small>'
            f'{_copy_button(str(action), "Copy action")}</article>'
        )
    if not remediation_html:
        remediation_html.append('<p class="muted">No remediation draft generated.</p>')

    scenario_model = scenario.get("anrModel") or []
    simulation = scenario.get("simulationSteps") or []
    html = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ANR report · {_e(package_id)}</title>
<style>
:root{{--ink:#102033;--paper:#f6f8fb;--card:#fff;--line:#dce4ee;--teal:#168c83;--amber:#c47f20;--red:#bf4c4c;--muted:#627287}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}} a{{color:var(--teal)}}
.top{{background:linear-gradient(135deg,#102033,#1c3853);color:#fff;padding:34px max(24px,calc((100% - 1180px)/2)) 28px}} .top h1{{margin:0 0 6px;font-size:clamp(25px,4vw,42px)}} .top p{{margin:0;color:#dbe7f3}} .layout{{max-width:1180px;margin:24px auto;display:grid;grid-template-columns:220px 1fr;gap:24px;padding:0 20px}} nav{{position:sticky;top:20px;height:max-content;background:#102033;border-radius:14px;padding:12px}} nav a{{display:block;color:#dbe7f3;text-decoration:none;padding:9px 12px;border-radius:8px}} nav a:hover,nav a:focus{{background:#23425f}} main{{min-width:0}} section{{scroll-margin-top:18px;margin-bottom:22px}} .hero,.card,.event,.panel{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;box-shadow:0 6px 20px #1020330b}} .hero{{border-left:5px solid var(--amber)}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}} .stat{{background:#eef4f8;border-radius:10px;padding:14px}} .stat b{{display:block;font-size:21px}} .label,.muted,small{{color:var(--muted)}} .badge,.pill{{display:inline-block;border-radius:999px;padding:3px 9px;background:#e7f5f2;color:#126b65;font-size:12px;font-weight:700}} .warning{{background:#fff3db;color:#825515}} .danger{{background:#fde8e8;color:#8f3030}} h2{{font-size:23px;margin:0 0 12px}} h3{{margin:0;font-size:17px}} .card-title,.event-head{{display:flex;align-items:center;gap:10px;flex-wrap:wrap}} .card-title{{justify-content:space-between}} dl{{display:grid;grid-template-columns:120px 1fr;gap:7px;margin:15px 0 0}} dt{{color:var(--muted);font-weight:700}} dd{{margin:0}} ul{{padding-left:20px}} .event{{position:relative;margin:0 0 12px;border-left:4px solid var(--teal)}} .event.inferred{{border-left-color:var(--amber)}} .event.unknown{{border-left-color:var(--red)}} .event-head time{{font-family:ui-monospace,monospace;color:var(--muted)}} .ref{{font-family:ui-monospace,monospace;font-size:12px;margin-right:5px}} button.copy{{border:1px solid var(--line);background:#fff;color:var(--ink);border-radius:7px;padding:6px 10px;cursor:pointer}} button.copy:hover{{border-color:var(--teal);color:var(--teal)}} .flags{{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}} .flag{{background:#edf1f5;border-radius:7px;padding:5px 8px;font:12px ui-monospace,monospace}} footer{{max-width:1180px;margin:0 auto;padding:10px 20px 35px;color:var(--muted)}}
@media(max-width:760px){{.layout{{display:block}}nav{{position:static;display:flex;overflow:auto;margin-bottom:18px;gap:4px}}nav a{{white-space:nowrap}} dl{{grid-template-columns:1fr}}}} @media print{{body{{background:#fff}}nav,.copy{{display:none!important}}.top{{color:#000;background:#fff;padding:0 0 18px;border-bottom:2px solid #000}}.layout{{display:block;margin:18px 0;padding:0}}.card,.event,.panel,.hero{{box-shadow:none;break-inside:avoid}}}}
</style></head><body>
<header class="top"><div><h1>ANR analysis report</h1><p>{_e(package_id)} · {_e(detected)} · primary anchor {_e(anchor)}</p></div></header>
<div class="layout"><nav aria-label="Report sections"><a href="#summary">Summary</a><a href="#timeline">Evidence timeline</a><a href="#analysis">Candidate analysis</a><a href="#model">ANR model</a><a href="#remediation">Remediation</a><a href="#gaps">Gaps</a></nav><main>
<section id="summary"><div class="hero"><div class="card-title"><h2>Conservative executive summary</h2><span class="badge warning">{_e(readiness)}</span></div><p><strong>Candidate conclusion:</strong> {_e(top_statement)}</p>{_copy_button(str(top_statement), "Copy conclusion")}<div class="flags"><span class="flag">finalJudgment=false</span><span class="flag">notRootCauseYet=true</span><span class="flag">requiresHumanConfirmation=true</span></div></div><div class="grid" style="margin-top:12px"><div class="stat"><span class="label">Detected type</span><b>{_e(detected)}</b></div><div class="stat"><span class="label">Phase</span><b>{_e(metadata.get("phase"))}</b></div><div class="stat"><span class="label">Evidence coverage</span><b>{coverage}</b></div><div class="stat"><span class="label">Confidence</span><b>{_e(top.get("confidenceLevel") or "Unknown")}</b></div></div></section>
<section id="timeline"><h2>Evidence timeline</h2><p class="muted">Chronology is not causality. Observed, inferred and unknown states remain distinct.</p>{''.join(timeline_html)}</section>
<section id="analysis"><h2>Candidate analysis</h2><div class="card"><h3>Top Conclusion</h3><p>{_e(top_statement)}</p><h3>Key findings</h3><ul>{finding_html}</ul><h3>Why not final</h3>{_items(top.get('whyNotFinal'))}<h3>Unresolved questions</h3>{_items(top.get('unresolvedQuestions'))}</div>{conclusion_html}{''.join(chain_html)}</section>
<section id="model"><h2>ANR occurrence model & simulation</h2><div class="panel"><p class="warning"><strong>Candidate only:</strong> not executed and does not guarantee reproduction.</p><h3>Model</h3>{_items(scenario_model)}<h3>Simulation steps</h3>{_items(simulation)}</div></section>
<section id="remediation"><h2>Remediation drafts</h2>{''.join(remediation_html)}</section>
<section id="gaps"><h2>Evidence gaps & warnings</h2><div class="panel"><h3>Gaps and limitations</h3>{_items(gaps)}<h3>Warnings</h3>{_items([w.get("message", w) if isinstance(w, dict) else w for w in warnings])}</div></section>
</main></div><footer>Presentation-only HTML export. Acceptance still applies to canonical Markdown/JSON artifacts. <span id="copy-status" role="status" aria-live="polite"></span></footer>
<script>
function fallbackCopy(value){{var area=document.createElement('textarea');area.value=value;area.style.position='fixed';area.style.opacity='0';document.body.appendChild(area);area.select();var ok=document.execCommand('copy');area.remove();if(!ok)throw new Error('Copy failed');}}
document.querySelectorAll('.copy').forEach(function(button){{button.addEventListener('click',async function(){{var value=button.dataset.copy||'';var original=button.textContent;try{{if(navigator.clipboard&&navigator.clipboard.writeText){{try{{await navigator.clipboard.writeText(value);}}catch(error){{fallbackCopy(value);}}}}else{{fallbackCopy(value);}}button.textContent='✓ Copied';document.getElementById('copy-status').textContent='Copied to clipboard';}}catch(error){{button.textContent='Copy unavailable';document.getElementById('copy-status').textContent='Copy failed. Please select and copy the text manually.';}}setTimeout(function(){{button.textContent=original;}},1800);}});}});
</script></body></html>'''
    return html
