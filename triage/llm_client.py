"""Shared OpenAI-compatible LLM client.

Endpoint is read from the environment, supporting both this repo's ``.env`` names
and the codewiki names:
  key      : LLM_API_KEY | API_KEY
  base_url : LLM_BASE_URL | OPENAI_BASE_URL   (a trailing /v1 is appended if missing)
  model    : <override_env> | MAIN_MODEL      (default: gpt-5.4-mini)
"""
from __future__ import annotations

import os
from typing import Optional


def env(*names: str, default: str = "") -> str:
    for n in names:
        v = os.getenv(n)
        if v:
            return v
    return default


def get_client_and_model(model_env: str = "MAIN_MODEL"):
    from openai import OpenAI
    key = env("LLM_API_KEY", "API_KEY")
    base = env("LLM_BASE_URL", "OPENAI_BASE_URL")
    if base and not base.rstrip("/").endswith("/v1"):
        base = base.rstrip("/") + "/v1"
    model = env(model_env, "MAIN_MODEL", default="gpt-5.4-mini")
    if not key or not base:
        raise RuntimeError(
            "LLM endpoint not configured. Set LLM_API_KEY/API_KEY and "
            "LLM_BASE_URL/OPENAI_BASE_URL (e.g. via .env)."
        )
    return OpenAI(api_key=key, base_url=base), model


def chat(prompt: str, model_env: str = "MAIN_MODEL", max_tokens: int = 4000) -> str:
    client, model = get_client_and_model(model_env)
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
    )
    return resp.choices[0].message.content or ""
