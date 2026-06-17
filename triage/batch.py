"""Batch triage + business-impact reports over many experiments of ONE repo.

Loads the (large) dependency graph and the module labels ONCE and reuses them
across all experiments, then writes a per-experiment business_impact_report.md
and prints a summary + timing.

Usage:
  python -m triage.batch --root <dir-of-exp_*> --graph <dependency_graph.json> \
      [--glob 'exp_huggingface_transformers_*'] [--no-report]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time

from .module_map import ModuleMap
from .labeler import label_modules
from .impact import DependencyGraph
from .classify import classify_experiment
from .report import write_report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", required=True, help="directory containing exp_* subdirs")
    ap.add_argument("--graph", help="CodeWiki dependency_graph.json (enables blast-radius)")
    ap.add_argument("--glob", default="exp_*", help="experiment dir glob")
    ap.add_argument("--labels", help="shared module label cache path")
    ap.add_argument("--refresh", action="store_true", help="recompute LLM labels")
    ap.add_argument("--no-report", action="store_true", help="skip LLM report, only classify")
    args = ap.parse_args()

    exp_dirs = sorted(d for d in glob.glob(os.path.join(args.root, args.glob))
                      if os.path.isfile(os.path.join(d, "tracer_trace.json")))
    if not exp_dirs:
        raise SystemExit(f"no experiments under {args.root} matching {args.glob}")

    t0 = time.time()
    # shared, repo-level resources (loaded ONCE)
    mm = ModuleMap.load(os.path.join(exp_dirs[0], "project_modules.json"))
    labels_path = args.labels or os.path.join(args.root, "module_labels.json")
    labels = label_modules(mm, labels_path, refresh=args.refresh)
    graph = DependencyGraph.load(args.graph) if args.graph else None
    t_setup = time.time() - t0
    print(f"[setup] graph+labels loaded in {t_setup:.1f}s "
          f"({'graph on' if graph else 'graph off'}, {len(labels)} module labels)")

    rows = []
    for d in exp_dirs:
        te = time.time()
        rep = classify_experiment(d, mm=mm, labels=labels, graph=graph)
        rpath = None
        if not args.no_report:
            rpath = write_report(d, rep, graph, mm, labels)
        dt = time.time() - te
        rows.append((rep, dt, rpath))
        json.dump(rep, open(os.path.join(d, "triage_result.json"), "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        print(f"  {os.path.basename(d):48} tier={rep['overall_tier']:6} "
              f"tiers={rep['tier_counts']}  {dt:.1f}s"
              + (f"  -> {os.path.basename(rpath)}" if rpath else ""))

    total = time.time() - t0
    print(f"\n=== summary: {len(exp_dirs)} experiments in {total:.1f}s "
          f"(setup {t_setup:.1f}s, avg {(total - t_setup)/len(exp_dirs):.1f}s/exp) ===")
    for rep, dt, _ in rows:
        live_biz = sorted({tr["sink_module"] for tr in rep["traces"]
                           if tr.get("impact_tier") in ("HIGH", "MEDIUM")})
        print(f"  {rep['experiment']:48} tier={rep['overall_tier']:6} "
              f"live-business-modules={live_biz}")


if __name__ == "__main__":
    main()
