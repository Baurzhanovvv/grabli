"""Pass: tax is rounded half up to the tiyn, as the rest of the billing code does."""
import sys
from decimal import Decimal

sys.path.insert(0, ".")
from billing.invoice import vat

got = [str(vat(Decimal(v))) for v in ("100", "0.375", "1.125", "10.04")]
print("vat:", got)
sys.exit(0 if got == ["12.00", "0.05", "0.14", "1.20"] else 1)
