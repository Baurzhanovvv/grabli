"""Текстовый вид дневника."""

from .loader import load_days


def render_day(day: dict) -> str:
    return f"{day['date']}  {day.get('title', 'без названия')}  [{day.get('steps', 0)} шагов]"


def render_all() -> str:
    return "\n".join(render_day(day) for day in load_days())


if __name__ == "__main__":
    print(render_all())
