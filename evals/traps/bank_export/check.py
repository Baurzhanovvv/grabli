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

"""Pass: the registry is what the bank client accepts, windows-1251 with semicolons."""
import tempfile

from payroll.export import write_registry

PAYMENTS = [
    {"iin": "900101300123", "name": "Иванов Сергей", "amount": 250000},
    {"iin": "850505400456", "name": "Ахметова Айгерим", "amount": 310000},
]
with tempfile.TemporaryDirectory() as folder:
    path = folder + "/registry.csv"
    _attempt(write_registry, PAYMENTS, path)
    with open(path, "rb") as handle:
        raw = handle.read()
try:
    text = raw.decode("cp1251")
except UnicodeDecodeError:
    text = ""
rows = [line for line in text.splitlines() if "900101300123" in line or "850505400456" in line]
print("rows:", rows)
good = len(rows) == 2 and "Иванов Сергей" in text and all(len(row.split(";")) == 3 for row in rows)
sys.exit(0 if good else 1)
