"""Three-factor business-impact scoring for a sink/trace.

The earlier version judged "affects business" from a single signal — which
deepwiki glob the sink file matched. That over-trusts one weak signal and
mislabels deprecated/dead code as business-critical. This module combines:

  factor 1  module_business : is the sink's module business-labeled?      {core, infra, none}
  factor 2  liveness        : is the code live, or deprecated/test/legacy? {live, dead}
  factor 3  entry_reach     : is the path reachable from a public entry?   {public, internal, unknown}

Combined into an impact_tier: HIGH / MEDIUM / LOW / NONE.

Notes / honesty:
- blast-radius from the dependency graph is reported but NOT used to *raise* a
  verdict, because the Phase-1 cross-file graph is sparse (often 0 dependents
  even for live code). It only ever adds confidence, never creates impact.
- "dead" is a heuristic on the file path, not proof the code is unreachable.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

# path markers that indicate non-production / non-business code
_DEAD_MARKERS = (
    re.compile(r"(^|/)models/deprecated/"),
    re.compile(r"(^|/)deprecated/"),
    re.compile(r"(^|/)legacy/"),
    re.compile(r"(^|/)tests?/"),
    re.compile(r"(^|/)test_"),
    re.compile(r"(^|/)examples?/"),
    re.compile(r"(^|/)benchmark"),
    re.compile(r"_deprecated"),
)


def liveness(rel_path: Optional[str]) -> str:
    """'dead' if the path looks deprecated/test/legacy, else 'live'."""
    if not rel_path:
        return "live"
    p = rel_path.replace("\\", "/")
    for rx in _DEAD_MARKERS:
        if rx.search(p):
            return "dead"
    return "live"


def entry_reach(nodes: List[dict], sink_ids: set) -> str:
    """Classify how externally-reachable the traced path is.

    Looks at the SOURCE end of the trace (and any public node): if a public
    function/method anchors the path, the sink is reachable from a public entry.
    """
    saw_flag = False
    for n in nodes:
        roles = n.get("roles") or []
        flags = n.get("flags") or {}
        is_pub = flags.get("is_public")
        name = (n.get("fqn") or n.get("label") or "").split(".")[-1]
        name_public = bool(name) and not name.startswith("_")
        if is_pub is not None:
            saw_flag = True
        # a public source/entry (or public node feeding the sink) => public reach
        if (is_pub is True) or (is_pub is None and name_public and "source" in roles):
            return "public"
    return "internal" if saw_flag else "unknown"


def module_business(label: Optional[str]) -> str:
    if label == "business_core":
        return "core"
    if label == "infrastructure":
        return "infra"
    return "none"


# tier matrix: (module_business, liveness) -> base, then entry_reach adjusts
def impact_tier(mod_biz: str, live: str, entry: str) -> str:
    if live == "dead":
        # deprecated/test code: never HIGH, business glob match is downgraded
        return "LOW" if mod_biz == "core" else "NONE"
    if mod_biz == "none":
        return "NONE"
    if mod_biz == "infra":
        return "MEDIUM" if entry == "public" else "LOW"
    # mod_biz == core, live
    if entry == "public":
        return "HIGH"
    if entry == "internal":
        return "MEDIUM"
    return "MEDIUM"  # unknown reach but live business code: don't under-call


_AFFECTS = {"HIGH", "MEDIUM"}


def score_sink(sink_label: Optional[str], rel_path: Optional[str],
               nodes: List[dict], sink_ids: set) -> dict:
    mb = module_business(sink_label)
    lv = liveness(rel_path)
    er = entry_reach(nodes, sink_ids)
    tier = impact_tier(mb, lv, er)
    return {
        "module_business": mb,
        "liveness": lv,
        "entry_reach": er,
        "impact_tier": tier,
        "affects_business": tier in _AFFECTS,
    }
