"""Assign a business-importance label to each module via a single batched LLM call.

Labels: business_core | infrastructure | non_business
Result is cached to a JSON file; pass ``refresh=True`` to recompute.

The LLM endpoint is read from the environment (see ``llm_client``); the labeler
model can be overridden with LABELER_MODEL.
"""
from __future__ import annotations

import json
import os
from typing import Dict, List

from .module_map import ModuleMap
from .llm_client import get_client_and_model

LABELS = ("business_core", "infrastructure", "non_business")
BUSINESS_LABELS = {"business_core"}

_PROMPT = """You are triaging the modules of a software project to decide which ones \
represent IMPORTANT BUSINESS LOGIC versus supporting code.

Classify EACH module below into exactly one label:
- "business_core": core domain/business functionality users depend on
- "infrastructure": shared framework/runtime plumbing and generic utilities
- "non_business": tests, documentation, examples, build/dev tooling, uncategorized

Modules:
{modules}

Return ONLY a JSON object mapping each module name to {{"label": <one label>, "reason": <short reason>}}.
"""


def _env(*names: str, default: str = "") -> str:
    for n in names:
        v = os.getenv(n)
        if v:
            return v
    return default


def label_modules(module_map: ModuleMap, cache_path: str,
                  refresh: bool = False) -> Dict[str, dict]:
    if cache_path and os.path.exists(cache_path) and not refresh:
        return json.load(open(cache_path, encoding="utf-8"))

    listing: List[str] = []
    for m in module_map.modules.values():
        desc = (m.description or "").strip().replace("\n", " ")
        listing.append(f"- {m.name}: {desc[:300]}")
    prompt = _PROMPT.format(modules="\n".join(listing))

    client, model = get_client_and_model("LABELER_MODEL")
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=4000,
    )
    raw = resp.choices[0].message.content or ""
    parsed = _extract_json(raw)

    labels: Dict[str, dict] = {}
    for name in module_map.modules:
        entry = parsed.get(name) or {}
        lab = entry.get("label")
        if lab not in LABELS:
            lab = "non_business"
        labels[name] = {
            "label": lab,
            "is_business": lab in BUSINESS_LABELS,
            "reason": entry.get("reason", ""),
        }
    if cache_path:
        json.dump(labels, open(cache_path, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
    return labels


def _extract_json(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
