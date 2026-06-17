"""Locate a trace's sink in a CodeWiki-native module via PATH-LOCAL clustering.

This is the fast alternative to running CodeWiki's whole-repo Phase-2 clustering
(the multi-hour bottleneck). For a given trace we:
  1. load the cached Phase-1 dependency graph (built once per repo),
  2. map the trace's source/sink FQNs to graph components,
  3. cluster ONLY their local neighborhood with a single LLM call,
  4. report which CodeWiki-native local module the sink lands in.

No deepwiki / project_modules.json involved — the module division is produced
by CodeWiki itself, just scoped to the trace.

Usage:
  python -m triage.locate --exp <dir> --graph <dependency_graph.json> [--hops 1]
"""
from __future__ import annotations

import argparse
import json
import os
import time
from typing import Dict, List, Optional

from codewiki.src.be.dependency_analyzer.models.core import Node
from codewiki.src.be.cluster_modules import (
    local_module_tree,
    find_in_module_tree,
    _build_reverse_index,
)
from codewiki.src.config import Config

# reuse env->config mapping consistent with the rest of the pipeline
from .llm_client import env as _env
from .overview import generate_overview, find_readme


def load_components(graph_path: str) -> Dict[str, Node]:
    raw = json.load(open(graph_path, encoding="utf-8"))
    comps: Dict[str, Node] = {}
    for cid, d in raw.items():
        try:
            comps[cid] = Node(**d)
        except Exception:
            continue
    return comps


def _config() -> Config:
    base = _env("LLM_BASE_URL", "OPENAI_BASE_URL")
    if base and not base.rstrip("/").endswith("/v1"):
        base = base.rstrip("/") + "/v1"
    model = _env("CLUSTER_MODEL", "MAIN_MODEL", default="gpt-5.4-mini")
    return Config(
        repo_path=".", output_dir="output",
        dependency_graph_dir="output/dependency_graphs", docs_dir="output/docs",
        max_depth=3,
        llm_base_url=base, llm_api_key=_env("LLM_API_KEY", "API_KEY"),
        main_model=model, cluster_model=model, fallback_model=model,
    )


def resolve_component(fqn: str, components: Dict[str, Node]) -> Optional[str]:
    """Reduce a method-level FQN to the enclosing graph component."""
    parts = (fqn or "").split(".")
    while parts:
        cand = ".".join(parts)
        if cand in components:
            return cand
        parts.pop()
    return None


def _trace_seeds(trace: dict, components: Dict[str, Node]):
    """Map all trace nodes -> components; identify the sink component(s)."""
    sink_ids = set(trace.get("graph", {}).get("sinks", []))
    seeds: List[str] = []
    sink_components: List[str] = []
    for n in trace.get("graph", {}).get("nodes", []):
        comp = resolve_component(n.get("fqn") or n.get("label"), components)
        if not comp:
            continue
        if comp not in seeds:
            seeds.append(comp)
        if n.get("id") in sink_ids or "sink" in (n.get("roles") or []):
            if comp not in sink_components:
                sink_components.append(comp)
    return seeds, sink_components


def locate_experiment(exp_dir: str, components: Dict[str, Node], config: Config,
                      hops: int = 1, reverse_index=None, out_dir: Optional[str] = None) -> dict:
    """Locate every sink of an experiment in a local CodeWiki module_tree.

    When ``out_dir`` is given, per-vuln module_tree docs are written under it
    (one file per resolved sink) instead of the experiment directory.
    """
    data = json.load(open(os.path.join(exp_dir, "tracer_trace.json"), encoding="utf-8"))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    out_traces = []
    cache: Dict[tuple, dict] = {}  # cache local module_tree by (sorted seeds) within an experiment
    for i, trace in enumerate(data.get("traces", [])):
        seeds, sink_comps = _trace_seeds(trace, components)
        rec = {
            "trace_index": i,
            "sink_file": os.path.basename(trace.get("sink_file", "")),
            "sink_line": trace.get("sink_line"),
            "status": trace.get("status"),
            "sink_components": sink_comps,
        }
        if not sink_comps:
            rec["module"] = None
            rec["module_path"] = []
            rec["module_tree"] = {}
            rec["note"] = "sink FQN not resolved in dependency graph (file_missing/unindexed)"
            out_traces.append(rec)
            continue
        key = tuple(sorted(seeds))
        result = cache.get(key)
        if result is None:
            result = local_module_tree(seeds, components, config, hops=hops,
                                       reverse_index=reverse_index,
                                       must_assign=sink_comps)
            cache[key] = result
            rec["cached"] = False
        else:
            rec["cached"] = True

        module_tree = result["module_tree"]
        sink = sink_comps[0]
        mod_path = find_in_module_tree(module_tree, sink)
        rec["module"] = mod_path[-1] if mod_path else None
        rec["module_path"] = mod_path
        rec["module_tree"] = module_tree
        rec["local_component_count"] = len(result["local_components"])

        dest = out_dir or exp_dir
        safe = (sink.replace(".", "_"))[-80:]
        fname = f"module_tree__trace{i}__{safe}.json"
        doc = {
            "experiment": data.get("experiment"),
            "sink_component": sink,
            "sink_file": rec["sink_file"],
            "sink_line": rec["sink_line"],
            "sink_module_path": mod_path,
            "module_tree": module_tree,
        }
        json.dump(doc, open(os.path.join(dest, fname), "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        rec["module_tree_file"] = fname
        out_traces.append(rec)
    return {"experiment": data.get("experiment"), "traces": out_traces}


def main() -> None:
    import glob
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--exp", help="single experiment dir (trace + project_modules)")
    ap.add_argument("--root", help="dir containing many exp_* subdirs (batch mode)")
    ap.add_argument("--glob", default="exp_*", help="experiment dir glob for --root")
    ap.add_argument("--graph", required=True, help="CodeWiki dependency_graph.json")
    ap.add_argument("--out", default="out", help="output directory (default: out)")
    ap.add_argument("--hops", type=int, default=1)
    ap.add_argument("--repo", help="repository path (to locate README for overview.md)")
    ap.add_argument("--readme", help="explicit README path for overview.md")
    ap.add_argument("--repo-name", help="repo name shown in overview (default: basename)")
    ap.add_argument("--no-overview", action="store_true", help="skip overview.md generation")
    args = ap.parse_args()

    if not args.exp and not args.root:
        ap.error("provide --exp or --root")

    t0 = time.time()
    components = load_components(args.graph)
    rev = _build_reverse_index(components)
    config = _config()
    print(f"[setup] {len(components)} components + reverse index in {time.time()-t0:.1f}s")

    exp_dirs = ([args.exp] if args.exp else
                sorted(d for d in glob.glob(os.path.join(args.root, args.glob))
                       if os.path.isfile(os.path.join(d, "tracer_trace.json"))))
    os.makedirs(args.out, exist_ok=True)

    # repo-level overview.md, generated directly from README (one LLM call)
    if not args.no_overview:
        readme = args.readme or (find_readme(args.repo) if args.repo else None)
        if readme and os.path.isfile(readme):
            repo_name = args.repo_name or (
                os.path.basename(os.path.normpath(args.repo)) if args.repo
                else os.path.basename(os.path.dirname(readme)))
            md = generate_overview(readme, repo_name)
            with open(os.path.join(args.out, "overview.md"), "w", encoding="utf-8") as f:
                f.write(md)
            print(f"  overview.md generated from {readme} -> {args.out}/overview.md")
        else:
            print("  (skip overview.md: no README found; pass --repo or --readme)")

    summary = []
    for d in exp_dirs:
        name = os.path.basename(os.path.normpath(d))
        exp_out = os.path.join(args.out, name)
        te = time.time()
        rep = locate_experiment(d, components, config, args.hops, rev, out_dir=exp_out)
        dt = time.time() - te
        # per-experiment index of vuln -> module
        idx = [{
            "sink_file": r["sink_file"], "sink_line": r["sink_line"],
            "sink_component": (r["sink_components"] or [None])[0],
            "module_path": r.get("module_path", []),
            "module_tree_file": r.get("module_tree_file"),
            "note": r.get("note"),
        } for r in rep["traces"]]
        json.dump({"experiment": name, "elapsed_sec": round(dt, 1), "vulns": idx},
                  open(os.path.join(exp_out, "locate_summary.json"), "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        summary.append({"experiment": name, "elapsed_sec": round(dt, 1),
                        "n_sinks": len(idx),
                        "n_resolved": sum(1 for v in idx if v["module_path"]), "vulns": idx})
        print(f"  {name:44} {dt:5.1f}s  "
              f"{sum(1 for v in idx if v['module_path'])}/{len(idx)} resolved  -> {exp_out}/")

    json.dump(summary, open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"\n=== {len(exp_dirs)} experiments in {time.time()-t0:.1f}s; "
          f"summary -> {os.path.join(args.out, 'summary.json')} ===")


if __name__ == "__main__":
    main()
