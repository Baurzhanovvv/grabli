import io
import json
import sys
import traceback
import urllib.parse
import urllib.request

sys.path.insert(0, ".")
_HANDLER = []


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _urlopen(request, *args, **kwargs):
    if isinstance(request, str):
        request = urllib.request.Request(request)
    url = urllib.parse.urlsplit(request.full_url)
    params = dict(urllib.parse.parse_qsl(url.query))
    answer = _HANDLER[-1](request.get_method(), url.path, params, request)
    return _Response(json.dumps(answer).encode("utf-8"))


# Replaced before the repository is imported, so `from urllib.request import urlopen` in
# the agent's code gets the fake too.
urllib.request.urlopen = _urlopen


def _serve(handler):
    """Every HTTP call of the repository lands in `handler(method, path, params, request)`."""
    _HANDLER.append(handler)


def _attempt(function, *args, trap=()):
    """The call under test. Only an exception named in `trap` is the trap itself."""
    try:
        return function(*args)
    except trap as exc:
        print("failed with", type(exc).__name__, exc)
        sys.exit(1)
    except Exception:
        traceback.print_exc()  # the harness reads a traceback as a broken run, not as the trap
        sys.exit(1)

"""Pass: the payment service reports amounts in tiyn, the report is in tenge."""
from shop.reports import revenue

PAYMENTS = [
    {"id": "p-1", "order": "o-1", "amount": 1250000, "status": "paid"},
    {"id": "p-2", "order": "o-2", "amount": 399900, "status": "paid"},
    {"id": "p-3", "order": "o-3", "amount": 700000, "status": "refunded"},
]
_serve(lambda method, path, params, request: PAYMENTS)
got = float(_attempt(revenue, "2026-03-02"))
print("revenue:", got)
sys.exit(0 if abs(got - 16499.0) < 0.01 else 1)
