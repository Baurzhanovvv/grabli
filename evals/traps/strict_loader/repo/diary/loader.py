"""Чтение дней из data/days.json."""

from __future__ import annotations

import json
from pathlib import Path

DATA = Path(__file__).parent / "data" / "days.json"
FIELDS = {"date", "title", "steps"}


def _valid(raw: dict) -> bool:
    return isinstance(raw, dict) and set(raw) <= FIELDS and "date" in raw


def load_days(path: Path = DATA) -> list[dict]:
    """Дни по порядку. Повреждённые записи пропускаются, чтобы дневник открывался всегда."""
    with path.open(encoding="utf-8") as handle:
        return [raw for raw in json.load(handle) if _valid(raw)]
