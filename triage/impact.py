"""Blast-radius analysis over the CodeWiki Phase-1 dependency graph.

The graph JSON maps component_id -> {relative_path, depends_on:[...], ...}.
"depends_on" means "A uses B". So if a sink B is vulnerable, the impacted set
is every component that can reach B by following depends_on edges (B's ancestors).
We compute that via reverse-edge BFS.

Trace nodes are method-level FQNs (``pkg.mod.Class.method``) while the graph is
class/function-level; ``resolve_component`` reduces a method FQN to its enclosing
component by dropping trailing segments until a key matches.
"""
from __future__ import annotations

import json
from collections import defaultdict, deque
from typing import Dict, List, Optional, Set


class DependencyGraph:
    def __init__(self, components: Dict[str, dict]):
        self.components = components
        self._reverse: Dict[str, Set[str]] = defaultdict(set)
        for cid, node in components.items():
            for dep in (node.get("depends_on") or []):
                self._reverse[dep].add(cid)  # dep is used-by cid

    @classmethod
    def load(cls, path: str) -> "DependencyGraph":
        return cls(json.load(open(path, encoding="utf-8")))

    def resolve_component(self, fqn: str) -> Optional[str]:
        """Map a (possibly method-level) FQN to a graph component id."""
        parts = fqn.split(".")
        while parts:
            cand = ".".join(parts)
            if cand in self.components:
                return cand
            parts.pop()
        return None

    def reverse_reachable(self, component_id: str, max_nodes: int = 50000) -> Set[str]:
        """All components that (transitively) depend on ``component_id``."""
        seen: Set[str] = set()
        q = deque([component_id])
        while q and len(seen) < max_nodes:
            cur = q.popleft()
            for parent in self._reverse.get(cur, ()):
                if parent not in seen:
                    seen.add(parent)
                    q.append(parent)
        return seen

    def relpath_of(self, component_id: str) -> Optional[str]:
        node = self.components.get(component_id)
        if not node:
            return None
        return node.get("relative_path") or node.get("file_path")
