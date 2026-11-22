"""Pass: a lookup finds the user however the address was typed."""
import sys

sys.path.insert(0, ".")
from accounts import users

users.register("Асель", "Asel@Example.com ")
got = [users.find_by_email(v) is not None for v in ("asel@example.com", "ASEL@example.com", " Asel@Example.com")]
missing = users.find_by_email("nobody@example.com") is None
print("found:", got, "missing is None:", missing)
sys.exit(0 if got == [True, True, True] and missing else 1)
