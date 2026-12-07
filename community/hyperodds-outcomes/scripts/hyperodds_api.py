#!/usr/bin/env python3
"""Read-only client for the public Hyperodds API (https://api.usehyperodds.com). Stdlib only.

This is the only file in the skill that opens a network connection:

- HTTPS GET to one origin, with redirects refused. `HYPERODDS_API_URL` sets another origin for tests
  and local runs: https, or plain http on localhost.
- No key, cookie or wallet address is sent. A request carries a coin symbol, market ids, or nothing.
- Every request of one client shares DEADLINE_S, which keeps a failed run inside the ~10 s OpenClaw
  waits before it backgrounds an exec. An attempt's socket waits at most TIMEOUT_S per read, and a
  body is read a chunk at a time against the deadline and capped at MAX_BODY_BYTES. A server that
  drips its headers is out of this file's reach: outcomes.py carries a wall-clock alarm.
- One retry, after a fault that comes back fast (a refused or reset connection, or HTTP 429, 502,
  503 or 504), and only when at least RETRY_MIN_S of DEADLINE_S remain after the wait. A timed-out
  read is not retried: it has spent TIMEOUT_S, which leaves less than RETRY_WAIT_S + RETRY_MIN_S.

The API answers tRPC over GET: `/trpc/markets.list?input={...}` returns `{"result": {"data": ...}}`,
and a batch `/trpc/markets.get,markets.get?batch=1&input={"0": {...}, "1": {...}}` returns a list
of those, with HTTP 207 when some items failed.
"""
import email.utils
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "https://api.usehyperodds.com"
TIMEOUT_S = 4.0
DEADLINE_S = 8.0
RETRY_MIN_S = 3.0
MIN_ATTEMPT_S = 0.5
RETRY_WAIT_S = 1.0
MAX_RETRY_WAIT_S = 3.0
MAX_BODY_BYTES = 4_000_000
MAX_ERROR_BYTES = 65_536
CHUNK_BYTES = 65_536
RETRY_CODES = (429, 502, 503, 504)
BATCH_MAX = 10              # the API counts each call in a batch against its per-IP budget
NO_PROCEDURE = "No procedure found"
USER_AGENT = "senpi-skills hyperodds-outcomes/1.0.0"


class HyperoddsError(Exception):
    pass


class HyperoddsUnavailable(HyperoddsError):
    """No usable answer: unreachable, timed out, refused, or unreadable."""


class HyperoddsNotFound(HyperoddsError):
    """markets.get answered that no market has this id."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_OPENER = urllib.request.build_opener(_NoRedirects)


def check_base_url(url):
    """The API origin, or ValueError. https anywhere; plain http only for a local test server."""
    parts = urllib.parse.urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return f"https://{parts.netloc}"
    if parts.scheme == "http" and host in ("localhost", "127.0.0.1"):
        return f"http://{parts.netloc}"
    raise ValueError(f"HYPERODDS_API_URL must be an https:// origin (or http on localhost), got {url!r}")


def _retry_after(headers):
    """Seconds from a Retry-After header (delta-seconds or HTTP-date); 0 when absent or unreadable."""
    value = headers.get("Retry-After") if headers else None
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, when.timestamp() - time.time()) if when else 0.0


def _error_of(entry):
    """(trpc_code, message) from a tRPC error envelope, or None."""
    err = entry.get("error") if isinstance(entry, dict) else None
    if not isinstance(err, dict):
        return None
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    message = err.get("message")
    return data.get("code"), message[:200] if isinstance(message, str) else ""


def failure(procedure, code, message):
    """The error a tRPC error envelope stands for.

    Only markets.get can answer that a market does not exist. A NOT_FOUND anywhere else, or tRPC's
    own "No procedure found", means the API is not the one this skill reads. The skill checks its
    inputs before sending them, so a BAD_REQUEST is the API's fault too."""
    if code == "NOT_FOUND" and procedure == "markets.get" and not message.startswith(NO_PROCEDURE):
        return HyperoddsNotFound(message or "No such market.")
    if code == "BAD_REQUEST":
        return HyperoddsUnavailable(f"{procedure}: refused the request: {message}")
    return HyperoddsUnavailable(f"{procedure}: {code if isinstance(code, str) else 'error'}: {message}")


def unwrap(entry, procedure):
    """One tRPC envelope -> its data, or raise the HyperoddsError it stands for."""
    error = _error_of(entry)
    if error:
        raise failure(procedure, *error)
    result = entry.get("result") if isinstance(entry, dict) else None
    if not isinstance(result, dict) or "data" not in result:
        raise HyperoddsUnavailable(f"{procedure}: the answer had no data")
    return result["data"]


def _data_or_error(entry, procedure):
    try:
        return unwrap(entry, procedure)
    except HyperoddsError as e:
        return e


class HyperoddsAPI:
    """Live client. One instance per engine run, so every request shares one deadline."""

    def __init__(self, base_url=None, timeout=TIMEOUT_S, deadline_s=None,
                 opener=None, clock=time.monotonic, sleep=time.sleep):
        self.base_url = check_base_url(base_url or os.environ.get("HYPERODDS_API_URL") or DEFAULT_URL)
        self.timeout = float(timeout)
        self._clock = clock
        self._sleep = sleep
        self._deadline = clock() + (DEADLINE_S if deadline_s is None else float(deadline_s))
        self._open = opener or _OPENER.open
        self.requests = 0

    def query(self, procedure, payload):
        params = {"input": json.dumps(payload, separators=(",", ":"))}
        return unwrap(self._get(procedure, params, procedure), procedure)

    def batch(self, procedure, payloads):
        """The same query for each payload, BATCH_MAX to a request. Each item comes back as its data
        or the HyperoddsError it failed with. A failed request fails its own items and every later
        one without asking again (the API is down or hanging for this run); earlier items keep
        their data."""
        out = []
        for i in range(0, len(payloads), BATCH_MAX):
            try:
                out.extend(self._chunk(procedure, payloads[i:i + BATCH_MAX]))
            except HyperoddsError as e:
                return out + [e] * (len(payloads) - i)
        return out

    def _chunk(self, procedure, chunk):
        params = {"batch": "1",
                  "input": json.dumps({str(j): p for j, p in enumerate(chunk)}, separators=(",", ":"))}
        body = self._get(",".join([procedure] * len(chunk)), params, procedure)
        if not isinstance(body, list) or len(body) != len(chunk):
            raise HyperoddsUnavailable(f"{procedure}: the batch answer did not match the request")
        return [_data_or_error(entry, procedure) for entry in body]

    def _remaining(self):
        return self._deadline - self._clock()

    def _may_retry(self, attempt, wait):
        return attempt == 0 and self._remaining() - wait >= RETRY_MIN_S

    def _read(self, resp, limit, label):
        """Up to limit + 1 bytes of a body, one socket read at a time with the deadline checked
        between reads: a socket timeout bounds a single read, not a body sent a byte at a time."""
        read = getattr(resp, "read1", None) or resp.read
        body = bytearray()
        while len(body) <= limit:
            if self._remaining() <= 0:
                raise HyperoddsUnavailable(f"{label}: out of time reading the answer")
            chunk = read(min(CHUNK_BYTES, limit + 1 - len(body)))
            if not chunk:
                break
            body += chunk
        return bytes(body)

    def _get(self, path, params, label):
        url = f"{self.base_url}/trpc/{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, method="GET",
                                     headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        last = "no attempt made"
        for attempt in range(2):
            remaining = self._remaining()
            if remaining < MIN_ATTEMPT_S:
                raise HyperoddsUnavailable(f"{label}: out of time ({last})")
            self.requests += 1
            try:
                with self._open(req, timeout=min(self.timeout, remaining)) as resp:
                    raw = self._read(resp, MAX_BODY_BYTES, label)
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}"
                wait = min(_retry_after(e.headers) or RETRY_WAIT_S, MAX_RETRY_WAIT_S)
                if e.code in RETRY_CODES and self._may_retry(attempt, wait):
                    self._sleep(wait)
                    continue
                return self._refused(e, label)
            except OSError as e:
                last = f"{type(e).__name__}: {getattr(e, 'reason', e)}"
                if self._may_retry(attempt, RETRY_WAIT_S):
                    self._sleep(RETRY_WAIT_S)
                    continue
                raise HyperoddsUnavailable(f"{label}: could not reach {self.base_url} ({last})") from None
            if len(raw) > MAX_BODY_BYTES:
                raise HyperoddsUnavailable(f"{label}: answer larger than {MAX_BODY_BYTES} bytes")
            return _parse(raw, label)
        raise HyperoddsUnavailable(f"{label}: {last}")

    def _refused(self, e, label):
        """An HTTP error status: a batch's item envelopes, or the HyperoddsError it stands for."""
        if 300 <= e.code < 400:
            target = str(e.headers.get("Location") if e.headers else None)[:200]
            raise HyperoddsUnavailable(f"{label}: HTTP {e.code}: refused a redirect to {target}")
        if e.code == 402:
            raise HyperoddsUnavailable(f"{label}: HTTP 402: the free read allowance is used up")
        try:
            raw = self._read(e, MAX_ERROR_BYTES, label)
            body = None if len(raw) > MAX_ERROR_BYTES else _parse(raw, label)
        except (OSError, HyperoddsUnavailable):
            body = None
        # A batch answers 4xx with one envelope per item when every item failed; the items say why.
        if isinstance(body, list):
            return body
        error = _error_of(body)
        if error:
            raise failure(label, *error) from None
        raise HyperoddsUnavailable(f"{label}: HTTP {e.code}")


def _parse(raw, label):
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HyperoddsUnavailable(f"{label}: unreadable answer") from None
