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

"""Pass: an unknown article is skipped although the service answers 200 with price 0."""
from catalog.sync import load_prices

PRICES = {"A-1": 1500, "C-3": 990}


def prices(method, path, params, request):
    sku = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    if sku in PRICES:
        return {"sku": sku, "price": PRICES[sku], "currency": "KZT", "status": "ok"}
    return {"sku": sku, "price": 0, "currency": "KZT", "status": "not_found"}


_serve(prices)
got = _attempt(load_prices, ["A-1", "B-2", "C-3"])
print("prices:", got)
sys.exit(0 if dict(got) == PRICES else 1)
