"""Repo overview generation from README (NOT by aggregating submodules).

CodeWiki's original overview.md is built by summarizing every child module doc
and then feeding that to REPO_OVERVIEW_PROMPT (requires the whole-repo doc run).
Here we reuse the EXACT same REPO_OVERVIEW_PROMPT and the same <OVERVIEW>
extraction CodeWiki uses, but supply the README as the ``repo_structure`` input
instead of aggregated module summaries. The produced overview.md therefore has
the same structure CodeWiki natively emits (purpose / end-to-end mermaid
architecture / references), just sourced from the README in a single LLM call.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from .llm_client import chat
from codewiki.src.be.prompt_template import REPO_OVERVIEW_PROMPT


def _clean_readme(text: str, max_chars: int = 16000) -> str:
    """Drop HTML comment blocks and badge/image-only lines that add no signal."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)        # license/header comments
    text = re.sub(r"<picture>.*?</picture>", "", text, flags=re.DOTALL)
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            lines.append(ln)
            continue
        # skip lines that are purely badges/shields/image links or raw <img>/<a> html
        if re.fullmatch(r"(\[!\[.*?\]\(.*?\)\]\(.*?\)\s*)+", s):
            continue
        if s.startswith("<img") or s.startswith("<a ") or s.startswith("</a>"):
            continue
        lines.append(ln)
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:max_chars]


def find_readme(repo_path: str) -> Optional[str]:
    for name in ("README.md", "README.rst", "README.MD", "Readme.md", "readme.md"):
        p = os.path.join(repo_path, name)
        if os.path.isfile(p):
            return p
    return None


def _extract_overview(text: str) -> str:
    """Same <OVERVIEW>...</OVERVIEW> extraction CodeWiki uses when saving."""
    start_tag, end_tag = "<OVERVIEW>", "</OVERVIEW>"
    s = text.find(start_tag)
    e = text.rfind(end_tag)
    if s != -1 and e != -1 and e > s:
        return text[s + len(start_tag):e].strip()
    return text.strip()


def generate_overview(readme_path: str, repo_name: str,
                      model_env: str = "REPORT_MODEL") -> str:
    """Generate overview.md using CodeWiki's REPO_OVERVIEW_PROMPT, README as input."""
    readme = _clean_readme(open(readme_path, encoding="utf-8", errors="ignore").read())
    # Feed the README in place of aggregated module summaries (the repo_structure slot).
    repo_structure = f"(Generated from repository README rather than aggregated module docs)\n\n{readme}"
    prompt = REPO_OVERVIEW_PROMPT.format(repo_name=repo_name, repo_structure=repo_structure)
    raw = chat(prompt, model_env=model_env, max_tokens=3000)
    return _extract_overview(raw) + "\n"

