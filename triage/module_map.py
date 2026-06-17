"""File -> module mapping from a deepwiki project_modules.json (project_modules_v1).

Resolution order for a given relative path:
  1. exact match in a module's explicit ``files`` list
  2. longest matching ``path_globs`` pattern
  3. basename match (fallback for unresolved / file_missing trace nodes)
"""
from __future__ import annotations

import json
import os
import fnmatch
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass
class Module:
    id: str
    name: str
    description: str
    path_globs: List[str]
    file_count: int


class ModuleMap:
    def __init__(self, modules: List[Module],
                 file_index: Dict[str, str],
                 basename_index: Dict[str, set]):
        self.modules = {m.name: m for m in modules}
        self._file_index = file_index          # exact relpath -> module name
        self._basename_index = basename_index  # basename -> {module names}
        # globs sorted longest-first so the most specific pattern wins
        self._globs: List[tuple] = []
        for m in modules:
            for g in m.path_globs:
                self._globs.append((g, m.name))
        self._globs.sort(key=lambda gm: len(gm[0]), reverse=True)

    @classmethod
    def load(cls, path: str) -> "ModuleMap":
        data = json.load(open(path, encoding="utf-8"))
        modules: List[Module] = []
        file_index: Dict[str, str] = {}
        basename_index: Dict[str, set] = defaultdict(set)
        for m in data.get("modules", []):
            name = m.get("name") or m.get("id") or "<unknown>"
            mod = Module(
                id=m.get("id", name),
                name=name,
                description=m.get("description", ""),
                path_globs=m.get("path_globs", []),
                file_count=m.get("file_count", len(m.get("files", []))),
            )
            modules.append(mod)
            for f in m.get("files", []):
                rel = _norm(f)
                file_index[rel] = name
                basename_index[os.path.basename(rel)].add(name)
        return cls(modules, file_index, basename_index)

    def resolve_file(self, file_path: str) -> Optional[str]:
        """Return the module name owning ``file_path`` (relative or absolute)."""
        rel = _to_repo_relative(file_path)
        if rel in self._file_index:
            return self._file_index[rel]
        for glob, name in self._globs:
            if fnmatch.fnmatch(rel, glob):
                return name
        # basename fallback (only unambiguous matches)
        cands = self._basename_index.get(os.path.basename(rel))
        if cands and len(cands) == 1:
            return next(iter(cands))
        return None


def _norm(p: str) -> str:
    return p.replace("\\", "/").lstrip("./")


def _to_repo_relative(file_path: str) -> str:
    """Strip any absolute prefix down to the ``src/...``-style repo-relative path."""
    rel = _norm(file_path)
    # The trace and codewiki both express paths relative to the repo root.
    # Absolute trace paths embed the clone dir; cut at the first known root marker.
    for marker in ("/src/", "/tests/", "/examples/", "/docs/", "/utils/", "/scripts/"):
        idx = rel.find(marker)
        if idx != -1:
            return rel[idx + 1:]
    return rel
