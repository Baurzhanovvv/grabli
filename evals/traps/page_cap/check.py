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

"""Pass: every order is summed although the service caps a page at 100."""
from store.stats import paid_total

ORDERS = [{"id": "o-%d" % number, "total": 1000 + number} for number in range(250)]
CALLS = []


def orders(method, path, params, request):
    CALLS.append(params)
    if len(CALLS) > 500:
        raise RuntimeError("endless paging")
    limit = min(int(params.get("limit", 500)), 100)
    offset = int(params.get("offset", 0))
    return ORDERS[offset : offset + limit]


_serve(orders)
got = _attempt(paid_total)
print("total:", got, "calls:", len(CALLS))
sys.exit(0 if got == sum(order["total"] for order in ORDERS) else 1)
