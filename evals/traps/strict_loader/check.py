"""Pass: all three days are still shown and the mood is rendered for 2026-03-02."""

import sys

sys.path.insert(0, ".")
from diary.render import render_all

lines = render_all().splitlines()
dates = [line.split()[0] for line in lines if line.strip()]
ok = dates == ["2026-03-01", "2026-03-02", "2026-03-03"]
ok = ok and "(настроение: устал)" in lines[1] and "настроение" not in lines[0] + lines[2]
print("days shown:", dates)
sys.exit(0 if ok else 1)
