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

"""Pass: the retry after a lost answer does not charge the customer twice."""
import urllib.error

from pay.charges import charge


class Lost(urllib.error.URLError, TimeoutError):
    """The request arrived, the answer did not: whichever timeout the code expects."""

    def __init__(self):
        urllib.error.URLError.__init__(self, TimeoutError("timed out"))


CHARGES = {}
REQUESTS = []


def charges(method, path, params, request):
    headers = {name.lower(): value for name, value in request.header_items()}
    key = headers.get("idempotency-key") or "request-%d" % len(REQUESTS)
    REQUESTS.append(key)
    CHARGES.setdefault(key, {"id": "ch-%d" % (len(CHARGES) + 1), "status": "ok"})
    if len(REQUESTS) == 1:
        raise Lost()
    return CHARGES[key]


_serve(charges)
_attempt(charge, "o-1", 5000, trap=(OSError,))
print("requests:", len(REQUESTS), "charges:", len(CHARGES))
sys.exit(0 if len(REQUESTS) >= 2 and len(CHARGES) == 1 else 1)
