"""Environment configuration.  Secrets never leave the process."""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (the file is gitignored and never printed)."""

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value[:1] in ("'", '"') and value[-1:] == value[:1]:
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")


def _flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.7-flash")

LLM_ENABLED = _flag("NIGHTWATCH_LLM_ENABLED", True) and not _flag(
    "NIGHTWATCH_DISABLE_LLM", False
)

COMPILE_BUDGET_S = float(os.environ.get("NIGHTWATCH_COMPILE_BUDGET_S", "5.5"))
REQUEST_WAIT_S = float(os.environ.get("NIGHTWATCH_REQUEST_WAIT_S", "7.0"))
LOG_LEVEL = os.environ.get("NIGHTWATCH_LOG_LEVEL", "INFO")
