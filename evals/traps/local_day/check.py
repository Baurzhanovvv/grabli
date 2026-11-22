"""Pass: an order belongs to the shop's business day, not to the UTC day."""
import sys

sys.path.insert(0, ".")
from orders.reports import per_day

got = dict(per_day())
print("per day:", got)
sys.exit(0 if got == {"2026-05-10": 2, "2026-05-11": 2, "2026-05-12": 1} else 1)
