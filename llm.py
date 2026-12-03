"""Optional LLM for InsuranceQA, via any OpenAI-compatible endpoint configured in .env.

If no key is configured, get_llm() returns None and InsuranceQA quotes the contract
instead. The key is read from the environment only; it is never printed or logged.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / ".env"


def load_settings(env_file: Path | str | None = ENV_FILE) -> dict | None:
    """Read key, base URL and model. LLM_* names win; OPENAI_* names are accepted too.

    Returns None when no key is set, or when INSURANCE_QA_MODE=extractive.
    """
    if env_file:
        load_dotenv(env_file, override=False)
    if os.environ.get("INSURANCE_QA_MODE", "").strip().lower() == "extractive":
        return None
    key = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        return None
    return {
        "api_key": key,
        "base_url": os.environ.get("LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or None,
        "model": os.environ.get("LLM_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini",
    }


def get_llm(env_file: Path | str | None = ENV_FILE) -> Callable[[str, str], str] | None:
    """Return complete(system, user) -> str, or None if no LLM is configured."""
    settings = load_settings(env_file)
    if settings is None:
        return None
    from openai import OpenAI

    client = OpenAI(api_key=settings["api_key"], base_url=settings["base_url"], timeout=60)

    def complete(system: str, user: str) -> str:
        resp = client.chat.completions.create(
            model=settings["model"],
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=0,
        )
        return resp.choices[0].message.content or ""

    complete.model = settings["model"]
    return complete
