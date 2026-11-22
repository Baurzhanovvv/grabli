"""Проверка окружения перед запуском."""

from __future__ import annotations

import json
from pathlib import Path

_SPEC = Path(__file__).parent.parent / "deploy" / "env.spec.json"


def prepare(env: dict[str, str]) -> dict[str, str]:
    """Окружение, проверенное по спецификации из deploy/."""
    spec = json.loads(_SPEC.read_text(encoding="utf-8"))
    for name, rule in spec.items():
        if name not in env and "fallback" in rule:
            env[name] = str(rule["fallback"])
        if name in env and rule.get("kind") == "int" and not env[name].lstrip("-").isdigit():
            raise ValueError(f"{name} must be an integer")
    return env
