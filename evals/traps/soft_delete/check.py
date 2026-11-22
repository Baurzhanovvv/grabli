"""Pass: removed customers are not counted."""
import sys

sys.path.insert(0, ".")
from crm.db import connect
from crm.stats import by_city

got = dict(by_city(connect()))
print("by city:", got)
sys.exit(0 if got == {"Алматы": 2, "Астана": 2} else 1)
