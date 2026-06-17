"""End-to-end triage: does a trace / sink affect an important business module?

Pipeline per trace (one sink each in this dataset):
  1. resolve sink + path nodes -> file -> module           (module_map)
  2. module -> business label                              (labeler)
  3. [a+b] sink FQN -> graph component -> reverse-reachable -> impacted modules
  4. verdict = sink_in_business OR impacts_business

Usage:
  python -m triage.classify --exp <dir-with-trace+project_modules> \
      [--graph <dependency_graph.json>] [--labels <cache.json>] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Dict, List, Optional

from .module_map import ModuleMap
from .labeler import label_modules
from .impact import DependencyGraph
from .scoring import score_sink


def _classify_trace(trace: dict, mm: ModuleMap, labels: Dict[str, dict],
                    graph: Optional[DependencyGraph]) -> dict:
    nodes = trace.get("graph", {}).get("nodes", [])
    sink_ids = set(trace.get("graph", {}).get("sinks", []))

    sink_file = trace.get("sink_file", "")
    sink_module = mm.resolve_file(sink_file)
    sink_label = labels.get(sink_module, {}) if sink_module else {}
    sink_in_business = bool(sink_label.get("is_business"))

    # modules touched by every node on the path
    path_modules: Dict[str, str] = {}   # module -> label
    sink_fqn: Optional[str] = None
    for n in nodes:
        f = n.get("file") or ""
        mod = mm.resolve_file(f) if f else None
        if mod:
            path_modules[mod] = labels.get(mod, {}).get("label", "non_business")
        if n.get("id") in sink_ids or "sink" in (n.get("roles") or []):
            sink_fqn = n.get("fqn") or n.get("label")
    if sink_module is None and sink_fqn:
        # degenerate file_missing sinks: try the path nodes' own files
        sink_module = next((m for m in path_modules), None)
        sink_label = labels.get(sink_module, {}) if sink_module else {}
        sink_in_business = bool(sink_label.get("is_business"))

    # ---- (b) blast-radius via dependency graph (confidence-only, never raises verdict) ----
    impacted_business: List[str] = []
    impacted_component_id = None
    impacted_total = 0
    graph_resolved = False
    if graph is not None and sink_fqn:
        comp = graph.resolve_component(sink_fqn)
        impacted_component_id = comp
        if comp:
            graph_resolved = True
            reachable = graph.reverse_reachable(comp)
            impacted_total = len(reachable)
            mods = set()
            for cid in reachable:
                rel = graph.relpath_of(cid)
                m = mm.resolve_file(rel) if rel else None
                if m and labels.get(m, {}).get("is_business"):
                    mods.add(m)
            impacted_business = sorted(mods)

    # ---- three-factor scoring (module business x liveness x entry reachability) ----
    sink_rel = _sink_relpath(trace, sink_fqn, graph)
    sc = score_sink(sink_label.get("label"), sink_rel, nodes, sink_ids)

    verdict = sc["affects_business"]
    reasons = [
        f"module='{sink_module}'({sc['module_business']})",
        f"liveness={sc['liveness']}",
        f"entry_reach={sc['entry_reach']}",
        f"=> tier={sc['impact_tier']}",
    ]
    if sc["liveness"] == "dead":
        reasons.append("downgraded: sink in deprecated/test/legacy path")

    return {
        "sink_file": os.path.basename(sink_file) if sink_file else "",
        "sink_line": trace.get("sink_line"),
        "sink_fqn": sink_fqn,
        "status": trace.get("status"),
        "sink_module": sink_module,
        "sink_label": sink_label.get("label"),
        "sink_in_business": sink_in_business,
        # three-factor
        "module_business": sc["module_business"],
        "liveness": sc["liveness"],
        "entry_reach": sc["entry_reach"],
        "impact_tier": sc["impact_tier"],
        # blast-radius (confidence signal only; graph is known-incomplete)
        "impacted_component": impacted_component_id,
        "graph_resolved": graph_resolved,
        "impacted_total": impacted_total,
        "impacted_business_modules": impacted_business,
        "verdict_affects_business": verdict,
        "reason": "; ".join(reasons),
        "path_modules": path_modules,
    }


def _sink_relpath(trace: dict, sink_fqn: Optional[str],
                  graph: Optional[DependencyGraph]) -> Optional[str]:
    """Repo-relative path of the sink, for the liveness heuristic."""
    for n in trace.get("graph", {}).get("nodes", []):
        if "sink" in (n.get("roles") or []) and n.get("file"):
            return n["file"]
    # fall back to the (possibly absolute) sink_file
    sf = trace.get("sink_file") or ""
    if sf:
        return sf
    if graph and sink_fqn:
        comp = graph.resolve_component(sink_fqn)
        if comp:
            return graph.relpath_of(comp)
    return None


def classify_experiment(exp_dir: str, graph_path: Optional[str] = None,
                        labels_path: Optional[str] = None, refresh: bool = False,
                        mm: "ModuleMap" = None, labels: Dict[str, dict] = None,
                        graph: "DependencyGraph" = None) -> dict:
    """Classify one experiment.

    For batch use, pass preloaded ``mm`` / ``labels`` / ``graph`` so the (large)
    dependency graph and the LLM labels are loaded/computed once and reused.
    """
    trace_path = os.path.join(exp_dir, "tracer_trace.json")
    modules_path = os.path.join(exp_dir, "project_modules.json")
    data = json.load(open(trace_path, encoding="utf-8"))

    if mm is None:
        mm = ModuleMap.load(modules_path)
    if labels is None:
        labels_path = labels_path or os.path.join(exp_dir, "module_labels.json")
        labels = label_modules(mm, labels_path, refresh=refresh)
    if graph is None and graph_path:
        graph = DependencyGraph.load(graph_path)

    results = [_classify_trace(t, mm, labels, graph) for t in data.get("traces", [])]
    affected = [r for r in results if r["verdict_affects_business"]]
    tiers: Dict[str, int] = {}
    for r in results:
        tiers[r["impact_tier"]] = tiers.get(r["impact_tier"], 0) + 1
    return {
        "experiment": data.get("experiment"),
        "n_traces": len(results),
        "n_affecting_business": len(affected),
        "tier_counts": tiers,
        "overall_affects_business": bool(affected),
        "overall_tier": _max_tier(r["impact_tier"] for r in results),
        "traces": results,
    }


_TIER_ORDER = {"NONE": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}


def _max_tier(tiers) -> str:
    best = "NONE"
    for t in tiers:
        if _TIER_ORDER.get(t, 0) > _TIER_ORDER.get(best, 0):
            best = t
    return best


def _print_human(report: dict) -> None:
    print(f"\n=== {report['experiment']} ===")
    print(f"traces: {report['n_traces']}  | overall tier: {report['overall_tier']}  "
          f"| tiers: {report['tier_counts']}")
    _tier_mark = {"HIGH": "🔴", "MEDIUM": "🟠", "LOW": "🟡", "NONE": "⚪"}
    for r in report["traces"]:
        print(f"\n{_tier_mark.get(r['impact_tier'], '⚪')} [{r['impact_tier']}] "
              f"sink {r['sink_file']}:{r['sink_line']}  [{r['status']}]")
        print(f"   fqn      : {r['sink_fqn']}")
        print(f"   module   : {r['sink_module']}  ({r['sink_label']})  "
              f"liveness={r['liveness']}  entry={r['entry_reach']}")
        if r["graph_resolved"]:
            print(f"   blast    : {r['impacted_total']} dependents (graph incomplete) "
                  f"-> business: {r['impacted_business_modules'] or 'none'}")
        else:
            print("   blast    : sink not resolved in dependency graph")
        print(f"   reason   : {r['reason']}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--exp", required=True, help="experiment dir (trace + project_modules)")
    ap.add_argument("--graph", help="CodeWiki dependency_graph.json (enables blast-radius)")
    ap.add_argument("--labels", help="module label cache path")
    ap.add_argument("--refresh", action="store_true", help="recompute LLM labels")
    ap.add_argument("--report", action="store_true",
                    help="also generate business_impact_report.md (1 LLM call)")
    ap.add_argument("--json", action="store_true", help="print full JSON report")
    args = ap.parse_args()

    report = classify_experiment(args.exp, args.graph, args.labels, args.refresh)
    if args.report:
        from .report import write_report
        from .module_map import ModuleMap as _MM
        from .labeler import label_modules as _ll
        mm = _MM.load(os.path.join(args.exp, "project_modules.json"))
        labels = _ll(mm, args.labels or os.path.join(args.exp, "module_labels.json"))
        graph = DependencyGraph.load(args.graph) if args.graph else None
        path = write_report(args.exp, report, graph, mm, labels)
        print(f"report written: {path}")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)


if __name__ == "__main__":
    main()
