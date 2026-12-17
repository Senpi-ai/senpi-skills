#!/usr/bin/env python3
"""The network boundary: hyperodds_api.py against a fake opener, or a server on 127.0.0.1.

What the client may send, where, how long a run may take, and how it fails.

    python3 -m pytest community/hyperodds-outcomes/tests -q
"""
import ast
import contextlib
import http.server
import io
import json
import os
import socket
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)

import hyperodds_api as api_mod  # noqa: E402
import outcomes  # noqa: E402
from hyperodds_api import HyperoddsAPI, HyperoddsNotFound, HyperoddsUnavailable  # noqa: E402

BASE = "https://api.usehyperodds.com"
MISSING = {"error": {"message": "No such market.", "data": {"code": "NOT_FOUND", "httpStatus": 404}}}


class Resp:
    def __init__(self, body):
        self._io = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.read = self._io.read
        self.read1 = self._io.read1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, body=None, headers=None):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
    return urllib.error.HTTPError(BASE, code, "error", headers or {}, io.BytesIO(raw))


class Opener:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    def __call__(self, req, timeout):
        self.calls.append((req, timeout))
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


class Clock:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def client(*steps, deadline_s=None):
    clock = Clock()
    opener = Opener(*steps)
    api = HyperoddsAPI(BASE, opener=opener, clock=clock, sleep=clock.sleep, deadline_s=deadline_s)
    return api, opener, clock


def ok(data):
    return Resp({"result": {"data": data}})


def sent_input(req):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
    return json.loads(query["input"][0])


@pytest.mark.parametrize("url,expected", [
    ("https://api.usehyperodds.com", BASE),
    ("https://api.usehyperodds.com/", BASE),
    ("http://localhost:3110", "http://localhost:3110"),
    ("http://127.0.0.1:3110/x", "http://127.0.0.1:3110"),
])
def test_base_url(url, expected):
    assert api_mod.check_base_url(url) == expected


@pytest.mark.parametrize("url", ["http://api.usehyperodds.com", "ftp://x", "api.usehyperodds.com", "", "https://"])
def test_base_url_refuses_anything_but_https(url):
    with pytest.raises(ValueError):
        api_mod.check_base_url(url)


def test_the_env_override_is_checked_too(monkeypatch):
    monkeypatch.setenv("HYPERODDS_API_URL", "http://example.com")
    with pytest.raises(ValueError):
        HyperoddsAPI()


def test_a_query_is_a_keyless_get():
    api, opener, _ = client(ok([{"outcome": 1}]))
    assert api.query("markets.list", {"q": "BTC"}) == [{"outcome": 1}]
    (req, timeout), = opener.calls
    assert req.get_method() == "GET"
    assert req.full_url.startswith(f"{BASE}/trpc/markets.list?input=")
    assert sent_input(req) == {"q": "BTC"}
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["user-agent"] == api_mod.USER_AGENT and headers["accept"] == "application/json"
    assert not {"authorization", "cookie"} & set(headers)
    assert req.data is None
    assert timeout == api_mod.TIMEOUT_S


def test_a_batch_splits_and_keeps_item_errors_in_place():
    first = Resp([{"result": {"data": {"n": i}}} for i in range(10)])
    second = Resp([{"result": {"data": {"n": 10}}}, MISSING])
    api, opener, _ = client(first, second)
    out = api.batch("markets.get", [{"outcome": i} for i in range(12)])
    assert len(opener.calls) == 2
    assert opener.calls[0][0].full_url.startswith(f"{BASE}/trpc/" + ",".join(["markets.get"] * 10) + "?batch=1")
    assert sent_input(opener.calls[1][0]) == {"0": {"outcome": 10}, "1": {"outcome": 11}}
    assert [o["n"] for o in out[:11]] == list(range(11))
    assert isinstance(out[11], HyperoddsNotFound)


def test_a_failed_later_chunk_keeps_the_earlier_ones_and_stops():
    first = Resp([{"result": {"data": {"n": i}}} for i in range(10)])
    api, opener, _ = client(first, http_error(500))
    out = api.batch("markets.get", [{"outcome": i} for i in range(25)])
    assert [o["n"] for o in out[:10]] == list(range(10))
    assert len(out) == 25 and all(isinstance(e, HyperoddsUnavailable) for e in out[10:])
    assert len(opener.calls) == 2, "the third chunk is not asked for once the second failed"


def test_a_batch_of_only_missing_markets_answers_404_with_its_items():
    api, _, _ = client(http_error(404, [MISSING]))
    (item,) = api.batch("markets.get", [{"outcome": 1}])
    assert isinstance(item, HyperoddsNotFound)


def test_a_single_missing_market_raises_not_found():
    api, _, _ = client(http_error(404, MISSING))
    with pytest.raises(HyperoddsNotFound):
        api.query("markets.get", {"outcome": 1})


NO_PROCEDURE = {"error": {"message": 'No procedure found on path "markets.get"',
                          "data": {"code": "NOT_FOUND", "httpStatus": 404}}}


@pytest.mark.parametrize("procedure,error", [
    ("markets.get", http_error(404, b"<html><body>Not Found</body></html>")),
    ("markets.get", http_error(404, NO_PROCEDURE)),
    ("markets.get", http_error(404)),
    ("markets.list", http_error(404, MISSING)),
], ids=["html", "no-procedure", "empty", "list"])
def test_a_404_that_is_not_a_missing_market_is_unavailable(procedure, error):
    api, opener, _ = client(error)
    with pytest.raises(HyperoddsUnavailable):
        api.query(procedure, {"outcome": 1})
    assert len(opener.calls) == 1


def test_a_batch_item_with_no_procedure_is_unavailable():
    api, _, _ = client(Resp([NO_PROCEDURE]))
    (item,) = api.batch("markets.get", [{"outcome": 1}])
    assert isinstance(item, HyperoddsUnavailable)


def test_a_refused_request_is_unavailable_and_not_retried():
    """Inputs are checked before they are sent, so the API refusing one is the API's problem."""
    api, opener, _ = client(http_error(400, {"error": {"message": "Invalid input", "data": {"code": "BAD_REQUEST"}}}))
    with pytest.raises(HyperoddsUnavailable, match="refused the request: Invalid input"):
        api.query("markets.list", {"q": "BTC"})
    assert len(opener.calls) == 1


def test_a_used_up_read_allowance_says_so():
    api, opener, _ = client(http_error(402, {"error": {"message": "Payment required"}}))
    with pytest.raises(HyperoddsUnavailable, match="free read allowance is used up"):
        api.query("markets.list", {"q": "BTC"})
    assert len(opener.calls) == 1


def test_one_retry_on_503_with_a_capped_wait():
    loading = {"error": {"message": "Markets are loading.", "data": {"code": "SERVICE_UNAVAILABLE"}}}
    api, opener, clock = client(http_error(503, loading, {"Retry-After": "30"}), ok([]))
    assert api.query("markets.list", {}) == []
    assert len(opener.calls) == 2
    assert clock.slept == [api_mod.MAX_RETRY_WAIT_S]


def test_it_gives_up_after_one_retry():
    api, opener, _ = client(ConnectionResetError("reset"), urllib.error.URLError("refused"))
    with pytest.raises(HyperoddsUnavailable, match="could not reach"):
        api.query("markets.list", {})
    assert len(opener.calls) == 2


def test_a_timed_out_read_is_not_retried():
    clock = Clock()

    def times_out(req, timeout):
        clock.t += timeout
        raise socket.timeout("timed out")

    api = HyperoddsAPI(BASE, opener=times_out, clock=clock, sleep=clock.sleep)
    clock.t = 0.01  # a request never starts the instant its client is made
    with pytest.raises(HyperoddsUnavailable, match="could not reach"):
        api.query("markets.list", {})
    assert clock.slept == []


def test_no_retry_without_three_seconds_left():
    api, opener, clock = client(socket.timeout("timed out"))
    clock.t = api_mod.DEADLINE_S - api_mod.RETRY_WAIT_S - api_mod.RETRY_MIN_S + 0.1
    with pytest.raises(HyperoddsUnavailable, match="could not reach"):
        api.query("markets.list", {})
    assert len(opener.calls) == 1 and clock.slept == []


def test_the_deadline_bounds_every_wait():
    api, opener, clock = client(ok([]), ok([]))
    api.query("markets.list", {})
    clock.t = 5.0
    api.query("markets.list", {})
    assert opener.calls[0][1] == api_mod.TIMEOUT_S
    assert opener.calls[1][1] == pytest.approx(api_mod.DEADLINE_S - 5.0)
    clock.t = api_mod.DEADLINE_S - 0.2
    with pytest.raises(HyperoddsUnavailable, match="out of time"):
        api.query("markets.list", {})
    assert len(opener.calls) == 2


def test_an_oversized_answer_is_refused(monkeypatch):
    monkeypatch.setattr(api_mod, "MAX_BODY_BYTES", 64)
    api, _, _ = client(ok(["x" * 100]))
    with pytest.raises(HyperoddsUnavailable, match="larger than 64 bytes"):
        api.query("markets.list", {})


@pytest.mark.parametrize("body", [
    b"<html>Just a moment...</html>",
    b"[" * 100_000 + b"]" * 100_000,
    b"\xff\xfe",
], ids=["html", "nested", "not-utf8"])
def test_an_unreadable_answer_is_unavailable(body):
    api, _, _ = client(Resp(body))
    with pytest.raises(HyperoddsUnavailable, match="unreadable"):
        api.query("markets.list", {})


@contextlib.contextmanager
def serving(handler):
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def dripping(sent, dripped, every_s=0.05):
    """A server that sends `sent` at once, then `dripped` a byte at a time: every read finishes
    well inside a socket timeout, so only a deadline over the whole run ends it."""
    class Drip(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(65536)
            try:
                self.request.sendall(sent)
                for b in dripped:
                    time.sleep(every_s)
                    self.request.sendall(bytes([b]))
            except OSError:
                pass

    return Drip


BODY = json.dumps({"result": {"data": []}}).encode() + b" " * 200
SLOW_HEADERS = dripping(b"HTTP/1.1 200 OK\r\n", b"X-Pad: " + b"a" * 200 + b"\r\n\r\n")
SLOW_BODY = dripping(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                     + str(len(BODY)).encode() + b"\r\n\r\n", BODY)


def test_a_body_sent_a_byte_at_a_time_ends_at_the_deadline():
    with serving(SLOW_BODY) as origin:
        started = time.monotonic()
        with pytest.raises(HyperoddsUnavailable, match="out of time reading the answer"):
            HyperoddsAPI(origin, deadline_s=0.8).query("markets.list", {"q": "BTC"})
        assert time.monotonic() - started < 1.5


@pytest.mark.parametrize("handler,error", [
    (SLOW_HEADERS, "no answer within 1 s"),
    (SLOW_BODY, "out of time reading the answer"),
], ids=["headers", "body"])
def test_a_dripping_server_ends_the_run_inside_its_budget(monkeypatch, capsys, handler, error):
    monkeypatch.setattr(outcomes, "RUN_BUDGET_S", 1.0)
    monkeypatch.setattr(api_mod, "DEADLINE_S", 0.8)
    with serving(handler) as origin:
        monkeypatch.setenv("HYPERODDS_API_URL", origin)
        started = time.monotonic()
        code = outcomes.main(["markets", "--coin", "BTC"])
        elapsed = time.monotonic() - started
    doc = json.loads(capsys.readouterr().out)
    assert code == 3 and doc["meta"]["ok"] is False and error in doc["error"]
    assert elapsed < 2.0


@pytest.fixture
def redirecting_server():
    hits = []

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "https://elsewhere.example/trpc/markets.list")
            self.end_headers()

        def log_message(self, *args):
            pass

    with serving(Redirect) as origin:
        yield origin, hits


def test_a_redirect_is_refused(redirecting_server):
    origin, hits = redirecting_server
    with pytest.raises(HyperoddsUnavailable, match="refused a redirect to https://elsewhere.example"):
        HyperoddsAPI(origin).query("markets.list", {"q": "BTC"})
    assert len(hits) == 1


NETWORK = {"socket", "ssl", "http", "urllib", "asyncio", "subprocess", "requests", "ftplib", "smtplib",
           "telnetlib", "xmlrpc", "multiprocessing"}
CLIENT = {"HyperoddsAPI", "HyperoddsError", "HyperoddsUnavailable", "HyperoddsNotFound"}


def network_reach(source):
    """What in a module could open a connection or a process: imports of NETWORK modules, dynamic
    imports, and os calls that run a command."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] in NETWORK]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in NETWORK:
            found.append(node.module)
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if name in ("__import__", "import_module", "system", "popen") or name.startswith(("exec", "spawn")):
                found.append(name)
    return found


@pytest.mark.parametrize("source", [
    "import socket",
    "import json, http.client",
    "import urllib.request as fetch",
    "from urllib import request",
    "from http.client import HTTPSConnection as C",
    "from asyncio import open_connection",
    "import subprocess",
    "mod = __import__('socket')",
    "import importlib\nimportlib.import_module('ssl')",
    "from importlib import import_module\nimport_module('ssl')",
    "import os\nos.system('curl x')",
    "import os\nos.execv('/usr/bin/curl', [])",
])
def test_the_guard_catches_the_usual_ways_in(source):
    assert network_reach(source)


def test_the_guard_passes_plain_modules():
    assert network_reach("import json, os, re, signal\nfrom datetime import datetime\njson.loads('1')") == []


def test_only_the_client_opens_connections():
    """Only hyperodds_api.py may reach the network."""
    for name in sorted(os.listdir(SCRIPTS)):
        if not name.endswith(".py") or name == "hyperodds_api.py":
            continue
        with open(os.path.join(SCRIPTS, name), encoding="utf-8") as f:
            assert network_reach(f.read()) == [], f"{name} can reach the network; reads belong in hyperodds_api.py"


def test_outcomes_takes_only_the_client_and_its_errors():
    with open(os.path.join(SCRIPTS, "outcomes.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    taken = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(a.name != "hyperodds_api" for a in node.names), "import the names, not the module"
        elif isinstance(node, ast.ImportFrom) and node.module == "hyperodds_api":
            taken |= {a.name for a in node.names}
    assert taken and taken <= CLIENT


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
