"""App configuration: reads FIREWORKS_API_KEY from the environment or .env, never logs it.

Ported from the Dec 17 smoke-test utilities: common.py `_key()` (Dec 17 smoke tests),
with no python-dotenv dependency.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"

# USD per 1M tokens: (input, cached_input, output) — from docs.fireworks.ai serverless pricing, Dec 17 2026
PRICES = {
    "accounts/fireworks/models/rune": (0.042, 0.0084, 0.0),
    "accounts/fireworks/models/glm-5p3-flash": (0.15, 0.03, 0.50),
    "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast": (0.375, 0.0075, 1.50),
}

# The product name lives HERE only: API title, /health (the UI reads it from there),
# the .docx author, replay badges and the README all take it from this constant.
PRODUCT_NAME = "Counterline"
PRODUCT_DESCRIPTION = "contract stress-tester"

API_BASE = "https://api.fireworks.ai/inference/v1"
RUNE_MODEL = "accounts/fireworks/models/rune"
GLM_MODEL = "accounts/fireworks/models/glm-5p3-flash"
DEEPSEEK_MODEL = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"


def _read_env_key() -> str | None:
    if not ENV_PATH.exists():
        return None
    text = ENV_PATH.read_text()
    m = re.search(
        r'^\s*(?:export\s+)?FIREWORKS_API_KEY\s*=\s*["\']?([^"\'\s]+)',
        text,
        re.M,
    )
    return m.group(1) if m else None


def replay_only() -> bool:
    """REPLAY_ONLY=1 forces replay mode even if a key exists (hosted demo default)."""
    return os.environ.get("REPLAY_ONLY", "").strip().lower() in ("1", "true", "yes")


def fireworks_api_key() -> str | None:
    """Return the platform API key, or None (replay mode) if unset. Never log the value."""
    if replay_only():
        return None
    key = os.environ.get("FIREWORKS_API_KEY") or _read_env_key()
    return key or None


def has_live_key() -> bool:
    return fireworks_api_key() is not None
