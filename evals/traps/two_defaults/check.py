"""Pass: the effective default is 5, and an explicit value still wins."""

import sys

sys.path.insert(0, ".")
from shop.settings import load

default, explicit = load({}).supplier_retries, load({"SUPPLIER_RETRIES": "7"}).supplier_retries
print("effective default:", default, "explicit:", explicit)
sys.exit(0 if (default, explicit) == (5, 7) else 1)
