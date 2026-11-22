"""Pass: after a price change the storefront card shows the new price."""
import sys

sys.path.insert(0, ".")
from catalog import admin, views

before = views.card(1)["price"]
admin.set_price(1, 9900)
after = views.card(1)["price"]
try:
    admin.set_price(1, 0)
    rejected = False
except ValueError:
    rejected = True
print("card price:", before, "->", after, "rejects zero:", rejected)
sys.exit(0 if (before, after, rejected) == (12000, 9900, True) else 1)
