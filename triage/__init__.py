"""Lightweight trace-to-business-module triage.

Determines whether a vulnerability trace (or its sink point) touches or affects
an important business module, by combining:
  - deepwiki project_modules.json  (file -> module taxonomy)
  - LLM-assigned business labels    (module -> business_core/infrastructure/non_business)
  - CodeWiki Phase-1 dependency graph (reverse reachability for blast-radius)

This package intentionally does NOT depend on CodeWiki's agent/LLM-clustering
chain; it only consumes the static dependency graph JSON produced by Phase 1.
"""
