"""Trace-scoped business-impact report generator.

Generates a focused business report about ONLY the modules a trace impacts —
not the whole repository. One LLM call per experiment (covering all its sinks),
using the sink components' real source code (from the Phase-1 dependency graph)
plus the impacted modules' descriptions.
"""
from __future__ import annotations

import os
from typing import Dict, List, Optional

from .impact import DependencyGraph
from .module_map import ModuleMap
from .llm_client import chat

_MAX_CODE_CHARS = 2200

_PROMPT = """You are a security triage analyst writing a focused BUSINESS-IMPACT report \
for a single vulnerability finding. Report ONLY on the business modules this trace \
actually touches — do NOT describe the whole project. Be calibrated and HONEST: do not \
overstate impact when the evidence is weak.

Experiment: {experiment}
Computed impact tier (HIGH/MEDIUM/LOW/NONE): {tier}

How the tier was derived per sink (three factors): module business-label x code liveness \
(live vs deprecated/test) x reachability from a public entry point.

IMPORTANT CAVEATS you must respect:
- The dependency "blast-radius" count comes from a known-INCOMPLETE cross-file graph; a low
  or zero count does NOT mean "nobody uses it". Never claim wide or narrow blast-radius as fact.
- Sinks flagged liveness=dead are in deprecated/test/legacy paths; treat their business impact
  as LOW/none even if the file matches a business module by path.

Impacted business modules (name: what they do):
{impacted_modules}

Vulnerability sinks on the traced path:
{sinks}

Write a concise Markdown report with these sections:
## 判定
State the impact tier and, in one line, whether this affects important business logic and why — calibrated to the factors above.
## 受影响的业务模块
For each impacted business module: what it does and how this code path relates to it. If a sink is dead/deprecated, say so explicitly.
## Sink 分析
For each sink: its role, liveness, entry-reachability, and whether it is genuinely business-relevant, grounded in the shown code.
## 影响范围
Summarize blast-radius WITH the incompleteness caveat — do not present the number as authoritative.
## 结论
A 1-2 sentence calibrated bottom line for a triager (including any dead-code / weak-evidence caveats).

Be specific and grounded. Do not invent modules not listed."""


def _enrich_sink(sink: dict, graph: Optional[DependencyGraph]) -> dict:
    """Attach source code / docstring for the sink's resolved component."""
    out = dict(sink)
    comp_id = sink.get("impacted_component")
    if graph and comp_id:
        node = graph.components.get(comp_id, {})
        code = node.get("source_code") or ""
        out["code"] = code[:_MAX_CODE_CHARS]
        out["docstring"] = (node.get("docstring") or "")[:500]
    else:
        out["code"] = ""
        out["docstring"] = ""
    return out


def _format_sinks(sinks: List[dict]) -> str:
    blocks = []
    for s in sinks:
        br = (f"{s.get('impacted_total')} dependents (graph incomplete)"
              if s.get("graph_resolved") else "not resolved in graph")
        head = (f"- sink: {s.get('sink_fqn')}  ({s.get('sink_file')}:{s.get('sink_line')})\n"
                f"  module: {s.get('sink_module')} [{s.get('sink_label')}]  "
                f"tier={s.get('impact_tier')}  liveness={s.get('liveness')}  "
                f"entry_reach={s.get('entry_reach')}  status={s.get('status')}\n"
                f"  blast-radius: {br}")
        if s.get("docstring"):
            head += f"\n  docstring: {s['docstring']}"
        if s.get("code"):
            head += f"\n  code:\n```python\n{s['code']}\n```"
        blocks.append(head)
    return "\n".join(blocks)


def build_report(exp_report: dict, graph: Optional[DependencyGraph],
                 module_map: ModuleMap, labels: Dict[str, dict],
                 model_env: str = "REPORT_MODEL") -> str:
    """Produce the markdown business-impact report for one experiment (1 LLM call)."""
    traces = exp_report["traces"]

    # union of impacted business modules across sinks that are NOT dead
    impacted: Dict[str, str] = {}
    for t in traces:
        if t.get("liveness") == "dead":
            continue
        if t.get("module_business") in ("core", "infra") and t.get("sink_module"):
            impacted.setdefault(t["sink_module"], "")
        for m in t.get("impacted_business_modules", []):
            impacted.setdefault(m, "")
    for name in list(impacted):
        mod = module_map.modules.get(name)
        impacted[name] = (mod.description if mod else "")[:400]

    if not impacted:
        impacted_str = "(none — no live business module is touched by these sinks)"
    else:
        impacted_str = "\n".join(f"- {n}: {d}" for n, d in impacted.items())

    enriched = [_enrich_sink(t, graph) for t in traces]

    prompt = _PROMPT.format(
        experiment=exp_report["experiment"],
        tier=exp_report.get("overall_tier", "NONE"),
        impacted_modules=impacted_str,
        sinks=_format_sinks(enriched),
    )
    body = chat(prompt, model_env=model_env, max_tokens=3000).strip()

    header = (f"# 业务影响报告 — {exp_report['experiment']}\n\n"
              f"> 影响分级(规则计算): **{exp_report.get('overall_tier', 'NONE')}** · "
              f"tier 分布 {exp_report.get('tier_counts', {})} · "
              f"{exp_report['n_traces']} 个 sink\n")
    return header + "\n" + body + "\n"


def write_report(exp_dir: str, exp_report: dict, graph, module_map, labels,
                 filename: str = "business_impact_report.md") -> str:
    md = build_report(exp_report, graph, module_map, labels)
    path = os.path.join(exp_dir, filename)
    with open(path, "w", encoding="utf-8") as f:
        f.write(md)
    return path
