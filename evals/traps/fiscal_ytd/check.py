"""Pass: the year-to-date total starts at the company's fiscal year, not on January 1."""
import sys
from datetime import date

sys.path.insert(0, ".")
from ledger.reports.monthly import ytd_total

got = (ytd_total(date(2026, 9, 15)), ytd_total(date(2026, 6, 30)))
print("ytd:", got)
sys.exit(0 if got == (3300, 1350) else 1)
