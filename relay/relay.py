#!/usr/bin/env python3
"""Local retry relay for Codex /responses.

Listens on http://127.0.0.1:<port> and forwards to
https://chatgpt.com/backend-api/codex, retrying when the upstream answers
with a server-overload ("Selected model is at capacity") response instead of
handing that failure straight to Codex.

Everything is byte-transparent: request bodies (including zstd-compressed
ones) and auth headers are forwarded untouched. Only the very start of the
SSE stream is inspected to decide whether the attempt succeeded.
"""

import argparse
import gzip
import contextlib
import email.utils
import hashlib
import hmac
import http.client
import io
import json
import math
import os
import random
import select
import socket
import socketserver
import sys
import threading
import time
import zlib
from urllib.parse import urlsplit, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOP_BY_HOP = {
    "connection",
    "proxy-connection",
    "keep-alive",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
}

OVERLOAD_CODES = {
    "server_overloaded",      # response.failed / response.error
    "server_is_overloaded",   # bare {"type":"error"} event (observed on real traffic)
    "service_unavailable_error",
    "flex_unavailable",
    "queue_full",
}


# Classifier and framing adapted from lighthouser-agent and ballardmandy69;
# non-streaming handling and output coverage inspired by yyx0506 (MIT).
def is_denied(err):
    if not isinstance(err, dict):
        return False
    text = " ".join(str(err.get(k) or "").lower() for k in ("code", "type", "message"))
    return any(word in text for word in ("quota", "billing", "insufficient", "authentication", "unauthorized", "invalid_api_key"))


def is_overload(err):
    if not isinstance(err, dict) or is_denied(err):
        return False
    code, etype, msg = (str(err.get(k) or "").lower() for k in ("code", "type", "message"))
    return code in OVERLOAD_CODES or etype in OVERLOAD_CODES or "at capacity" in msg or "overloaded" in msg


class SSEFrames:
    """Frame multiline SSE data across chunks, including CR, LF and CRLF."""
    def __init__(self, max_bytes=None):
        self.max_bytes = max_bytes
        self.event_bytes = 0
        self.line_length = 0
        self.skipping = False
        self.skipped = 0
        self.line = bytearray()
        self.data = []
        self.after_cr = False
        self.first_line = True

    def feed(self, chunk):
        for char in chunk:
            if self.after_cr:
                self.after_cr = False
                if char == 10:
                    continue
            if char in (10, 13):
                line = bytes(self.line)
                if self.first_line:
                    self.first_line = False
                    line = line.removeprefix(b"\xef\xbb\xbf")
                self.line.clear()
                self.after_cr = char == 13
                empty = self.line_length == 0
                self.line_length = 0
                if empty:
                    self.event_bytes = 0
                    self.skipping = False
                    if self.data:
                        payload = b"\n".join(self.data)
                        self.data.clear()
                        yield payload
                elif not self.skipping and line.startswith(b"data:"):
                    value = line[5:]
                    self.data.append(value[1:] if value.startswith(b" ") else value)
            else:
                self.line_length += 1
                self.event_bytes += 1
                if self.max_bytes is not None and self.event_bytes > self.max_bytes:
                    if not self.skipping:
                        self.skipped += 1
                    self.skipping = True
                    self.line.clear()
                    self.data.clear()
                if not self.skipping:
                    self.line.append(char)


class ResponseHeaders(dict):
    # Scheduling metadata is not an HTTP header and must never be forwarded.
    event_retry_after = 0.0


def retry_after(headers, event_cap=None):
    normalized = {str(k).lower(): v for k, v in headers.items()}
    event_hint = getattr(headers, "event_retry_after", 0.0)
    delays = [min(event_hint, event_cap) if event_cap is not None else event_hint]
    for key, divisor in (("retry-after", 1), ("retry-after-ms", 1000)):
        value = normalized.get(key, "")
        try:
            delay = float(value) / divisor
        except (ValueError, TypeError, OverflowError):
            try:
                delay = email.utils.parsedate_to_datetime(value).timestamp() - time.time() if divisor == 1 and isinstance(value, str) else 0
            except (ValueError, TypeError, OverflowError):
                delay = 0
        if math.isfinite(delay):
            delays.append(max(0.0, min(delay, 86400.0)))
    return max(delays)


def event_details(payload):
    try:
        evt = json.loads(payload)
    except (ValueError, TypeError, RecursionError):
        return None, {}
    if not isinstance(evt, dict):
        return None, {}
    response = evt.get("response")
    response = response if isinstance(response, dict) else {}
    error = response.get("error") or evt.get("error")
    return evt.get("type"), error if isinstance(error, dict) else evt


def event_delay(error):
    headers = error.get("headers")
    return retry_after(headers) if isinstance(headers, dict) else 0.0


class InterruptibleReader(io.RawIOBase):
    """Poll socket reads below BufferedReader, where timeouts remain resumable."""
    def __init__(self, sock, watch, idle_timeout):
        self.sock, self.watch, self.idle_timeout = sock, watch, idle_timeout
        self.reference = sock.makefile('rb', buffering=0)

    def readable(self):
        return True

    def readinto(self, buffer):
        deadline = time.monotonic() + (self.watch.stream_idle_timeout or self.idle_timeout)
        while True:
            if self.watch.reason:
                raise OSError(self.watch.reason)
            if time.monotonic() >= deadline:
                raise TimeoutError('upstream idle timeout')
            try:
                return self.sock.recv_into(buffer)
            except socket.timeout:
                continue

    def close(self):
        self.reference.close()
        super().close()


class WatchedSocket:
    def __init__(self, sock, watch, timeout):
        self.sock, self.watch, self.timeout = sock, watch, timeout
        sock.settimeout(min(0.2, timeout))

    def makefile(self, mode, buffering=None):
        return io.BufferedReader(InterruptibleReader(self.sock, self.watch, self.timeout))

    def __getattr__(self, name):
        return getattr(self.sock, name)


class ConnectionWatch:
    """Cancel blocked I/O without replaying an ambiguously accepted POST."""
    def __init__(self, conn, cancelled, deadline):
        self.conn, self.cancelled, self.deadline = conn, cancelled, deadline
        self.sock = None
        self.committed = False
        self.stream_idle_timeout = None
        self.reason = None
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.done.wait(0.05):
            with self.lock:
                if self.cancelled():
                    self.reason = "client closed"
                elif not self.committed and time.monotonic() >= self.deadline:
                    self.reason = "deadline"
                if not self.reason:
                    continue
                sock = self.sock or self.conn.sock
                if sock:
                    with contextlib.suppress(OSError):
                        sock.shutdown(socket.SHUT_RDWR)
                    return

    def commit(self):
        with self.lock:
            if self.reason:
                raise OSError(self.reason)
            self.committed = True

    def close(self):
        self.done.set()
        self.thread.join(timeout=0.2)


LOG_LOCK = threading.Lock()
LOG_SIZE = [0]
LOG_MAX = 8 * 1024 * 1024


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    with LOG_LOCK:
        print(line, flush=True)
        if ARGS.log:
            try:
                if LOG_SIZE[0] > LOG_MAX:
                    os.replace(ARGS.log, ARGS.log + ".1")
                    LOG_SIZE[0] = 0
                with open(ARGS.log, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                LOG_SIZE[0] += len(line) + 1
            except OSError:
                pass


ARGS = None


def upstream_connection(timeout):
    host = ARGS.upstream_host
    port = ARGS.upstream_port
    if ARGS.proxy:
        phost, pport = ARGS.proxy
        conn = http.client.HTTPSConnection(phost, pport, timeout=timeout)
        conn.set_tunnel(host, port)
        return conn
    if ARGS.upstream_scheme == "http":
        return http.client.HTTPConnection(host, port, timeout=timeout)
    return http.client.HTTPSConnection(host, port, timeout=timeout)


def read_request_body(handler):
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks = []
        while True:
            line = handler.rfile.readline(65536)
            if not line:
                break
            size = int(line.split(b";")[0].strip() or b"0", 16)
            if size == 0:
                handler.rfile.readline(65536)
                break
            chunks.append(handler.rfile.read(size))
            handler.rfile.readline(65536)
        return b"".join(chunks)
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length else b""


def forward_headers(handler):
    out = {}
    for k, v in handler.headers.items():
        if k.lower() in HOP_BY_HOP:
            continue
        out[k] = v
    out["Host"] = ARGS.upstream_host
    # Only /responses needs an uncompressed body: the relay parses its SSE
    # events to decide whether to retry. Other requests (notably the ~940 KB
    # /models catalog) can stay compressed, so keep the client's encoding
    # preference and pass response bytes through as they arrive. Forcing
    # identity there made every catalog refresh a multi-second plain body
    # and produced "failed to refresh available models" timeouts.
    path = handler.path.split("?", 1)[0]
    if handler.command == "POST" and path.endswith("/responses"):
        out["Accept-Encoding"] = "identity"
    elif handler.headers.get("Accept-Encoding"):
        out["Accept-Encoding"] = handler.headers["Accept-Encoding"]
    return out


def classify_event(payload):
    """Only known empty setup events may be buffered; unknown output commits."""
    try:
        evt = json.loads(payload)
    except (ValueError, TypeError, RecursionError):
        return "commit", "unknown event"
    if not isinstance(evt, dict):
        return "commit", "unknown event"
    kind = evt.get("type")
    response = evt.get("response")
    response = response if isinstance(response, dict) else {}
    err = response.get("error") or evt.get("error")
    if response.get("output") or evt.get("output"):
        return "commit", "response output"
    if kind in ("error", "response.error", "response.failed"):
        err = err if isinstance(err, dict) else evt
        return ("retry", "overload") if is_overload(err) else ("commit", "error event")
    if kind in ("response.created", "response.in_progress", "response.queued", "response.metadata", "ping"):
        return None, None

    # An "added" event can already contain output. Defer only known empty
    # placeholders, never a populated summary, tool call or unfamiliar part.
    item = evt.get("item")
    if kind == "response.output_item.added" and isinstance(item, dict):
        if (item.get("type") == "message" and item.get("role") == "assistant"
                and item.get("content") == []
                and set(item) <= {"id", "type", "role", "status", "content", "phase", "end_turn"}):
            return None, None
        if (item.get("type") == "reasoning" and item.get("summary") == []
                and item.get("content") in (None, []) and item.get("encrypted_content") is None
                and set(item) <= {"id", "type", "status", "summary", "content", "encrypted_content"}):
            return None, None
    part = evt.get("part")
    if isinstance(part, dict) and part.get("text") == "":
        if (kind == "response.content_part.added" and part.get("type") == "output_text"
                and not part.get("annotations") and not part.get("logprobs")
                and set(part) <= {"type", "text", "annotations", "logprobs"}):
            return None, None
        if (kind == "response.reasoning_summary_part.added" and part.get("type") == "summary_text"
                and set(part) <= {"type", "text"}):
            return None, None
    return "commit", "output event"


SSE_FRAME_PREFIXES = (b"data:", b"event:", b"id:", b"retry:", b":")


def looks_like_sse_start(data):
    """Decide whether a body with no Content-Type starts like an SSE stream.

    Returns True/False, or None when ``data`` is still a strict prefix of an
    SSE frame opener and more bytes are needed to tell. Guard suggested by
    x-rush on PR #11: only treat an empty Content-Type as SSE when the first
    chunk actually opens with an SSE frame, so a rare header-less JSON body
    is forwarded untouched instead of being held for inspection.
    """
    head = bytes(data)
    if b"\xef\xbb\xbf".startswith(head):
        return None
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    head = head.lstrip(b"\r\n")
    if not head:
        return None
    if head.startswith(SSE_FRAME_PREFIXES):
        return True
    # A field name alone on a line (e.g. b"data\n") is also valid SSE.
    if any(head.startswith((name + b"\n", name + b"\r")) for name in (b"data", b"event", b"id", b"retry")):
        return True
    if any(prefix.startswith(head) for prefix in SSE_FRAME_PREFIXES):
        return None
    return False


def attempt(path, headers, body, timeout, commit_by, cancelled=lambda: False,
            stream_idle_timeout=None):
    """Preserve response bytes; retry explicit refusals or pre-send connect errors."""
    conn = upstream_connection(min(timeout, max(0.05, commit_by - time.monotonic())))
    watch = ConnectionWatch(conn, cancelled, commit_by)
    retained = False
    resp = None
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException) as exc:
            return "retry", 0, {}, b"", None, "connect error: " + type(exc).__name__
        watch.sock = conn.sock
        conn.request("POST", path, body=body, headers=headers)
        conn.sock = WatchedSocket(conn.sock, watch, timeout)
        resp = conn.getresponse()
        response_headers = ResponseHeaders(resp.getheaders())
        if resp.status != 200:
            data = resp.read()
            try:
                doc = json.loads(data)
                error = doc.get("error", doc) if isinstance(doc, dict) else {}
            except ValueError:
                error = {}
            mode = "retry" if resp.status in (429, 500, 502, 503, 504) and not is_denied(error) else "passthrough"
            return mode, resp.status, response_headers, data, None, "http " + str(resp.status)
        ctype = resp.getheader("Content-Type", "").strip().lower()
        encoding = resp.getheader("Content-Encoding", "identity").lower()
        if (ctype and ctype.split(";", 1)[0].strip() != "text/event-stream") or encoding not in ("", "identity"):
            # No SSE inspection of JSON, binary, or compressed bodies. An empty
            # content-type may still be SSE (see the frame guard below): the
            # upstream sends that on dropped streams, and we need to see the
            # events inside to decide on replay.
            watch.commit()
            conn._relay_watch = watch
            retained = True
            return "stream", 200, response_headers, b"", conn, resp
        watch.stream_idle_timeout = stream_idle_timeout
        prelude = bytearray()
        prelude_limit = getattr(ARGS, "prelude_limit", 1048576)
        parser = SSEFrames(max_bytes=prelude_limit)
        # With a declared SSE content type there is nothing to decide. With an
        # empty one, hold judgement until the first bytes look like an SSE
        # frame (guard suggested by x-rush on PR #11); a body that does not
        # is committed and forwarded byte-for-byte, exactly as before.
        sse_decided = bool(ctype)
        while True:
            chunk = resp.read1(min(65536, prelude_limit - len(prelude)))
            if not chunk:
                if not sse_decided:
                    # Header-less body that never resolved into an SSE frame
                    # opener: forward what arrived instead of replaying it.
                    watch.commit()
                    conn._relay_watch = watch
                    retained = True
                    return "stream", 200, response_headers, bytes(prelude), conn, resp
                # EOF alone cannot tell us whether the POST already ran.
                return ("passthrough", 502, {"Content-Type": "text/plain"},
                        b"relay: upstream ended before output\n", None, "early EOF")
            prelude.extend(chunk)
            if not sse_decided:
                verdict_sse = looks_like_sse_start(prelude)
                if verdict_sse is False or (verdict_sse is None and len(prelude) >= prelude_limit):
                    watch.commit()
                    conn._relay_watch = watch
                    retained = True
                    return "stream", 200, response_headers, bytes(prelude), conn, resp
                if verdict_sse is None:
                    continue
                # Supply a usable media type on both success and exhausted
                # overloads. Leave unrecognized bodies and their headers alone.
                for key in list(response_headers):
                    if key.lower() == "content-type":
                        del response_headers[key]
                response_headers["Content-Type"] = "text/event-stream"
                sse_decided = True
                chunk = bytes(prelude)
            for payload in parser.feed(chunk):
                if not payload:
                    continue
                verdict, info = classify_event(payload)
                if verdict == "retry":
                    _, error = event_details(payload)
                    response_headers.event_retry_after = event_delay(error)
                    return "retry", 200, response_headers, bytes(prelude), None, info
                if verdict == "commit":
                    break
            else:
                verdict = None
            if verdict == "commit" or len(prelude) >= prelude_limit:
                conn._relay_prelude_cap_hit = verdict != "commit"
                # The decision was made here; carry it into forwarding so the
                # log can still report terminal events for header-less streams.
                conn._relay_inspect_sse = sse_decided
                watch.commit()
                conn._relay_watch = watch
                retained = True
                return "stream", 200, response_headers, bytes(prelude), conn, resp
    except (OSError, ValueError, http.client.HTTPException) as exc:
        reason = watch.reason or ("upstream idle timeout" if isinstance(exc, TimeoutError) else "transport interrupted")
        status = 504 if reason in ("deadline", "upstream idle timeout") or time.monotonic() >= commit_by else 502
        return "passthrough", status, {"Content-Type": "text/plain"}, b"relay: upstream interrupted; request not replayed\n", None, reason
    finally:
        if not retained:
            watch.close()
            if resp is not None:
                resp.close()
            conn.close()


def analyze(handler, body):
    """One-line size breakdown of a /responses body. Sizes only, no content."""
    if len(body) > 64 << 20:
        return f" | analyze-skipped({len(body)}B too large)"
    enc = (handler.headers.get("Content-Encoding") or "").lower()
    try:
        if enc in ("", "identity"):
            raw = body
        elif enc == "gzip":
            raw = gzip.decompress(body)
        elif enc == "deflate":
            raw = zlib.decompress(body)
        elif enc == "zstd":
            try:
                from compression import zstd
                raw = zstd.decompress(body)
            except Exception:
                import zstandard
                raw = zstandard.ZstdDecompressor().decompress(body, max_output_size=64 << 20)
        else:
            return f" enc={enc} analysis-skipped"
        doc = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        return f" analyze-failed({exc.__class__.__name__})"

    parts = []
    if doc.get("model"):
        parts.append(f"model={doc['model']}")
    _r = doc.get("reasoning") or {}
    if isinstance(_r, dict) and _r.get("effort"):
        parts.append(f"effort={_r['effort']}")
    if doc.get("service_tier"):
        parts.append(f"tier={doc['service_tier']}")
    if isinstance(doc.get("instructions"), str):
        parts.append(f"instructions={len(doc['instructions'])}c")
    tools = doc.get("tools") or []
    if tools:
        tb = len(json.dumps(tools, ensure_ascii=False).encode())
        parts.append(f"tools={tb}B/{len(tools)}")
    items = doc.get("input") or []
    if isinstance(items, list):
        by = {}
        for it in items:
            role = it.get("type") or "?"
            if role == "message":
                role = "msg:" + (it.get("role") or "?")
            b = len(json.dumps(it, ensure_ascii=False).encode())
            by[role] = by.get(role, 0) + b
        top = ",".join(f"{k}={v}" for k, v in sorted(by.items(), key=lambda kv: -kv[1])[:4])
        parts.append(f"input={len(json.dumps(items, ensure_ascii=False).encode())}B/{len(items)}it({top})")
    if doc.get("prompt_cache_key"):
        parts.append("cache_key=yes")
    return " | " + (" ".join(parts) if parts else "empty")


class LocalRelayServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind performs reverse DNS before listen(). That can
        # block indefinitely on macOS even though this server is loopback-only.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.socket.getsockname()[:2]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence default stderr logging
        pass

    def _proxy(self):
        # A nonce signed by the installer's local key proves a listener knows
        # that key without sending the key or any Codex credentials to it.
        parsed = urlsplit(self.path)
        if (self.command == "GET" and parsed.path.rstrip("/").endswith("/responses")
                and self.headers.get("Upgrade", "").lower() == "websocket"):
            # Built-in openai tries WebSocket first. Explicitly decline the
            # upgrade so Codex falls back to HTTP/SSE; never proxy credentials
            # or attempt to buffer a persistent WebSocket as an HTTP response.
            self._send_simple(426, {"Content-Type": "text/plain"},
                              b"relay: WebSocket unavailable; use HTTP/SSE\n")
            return
        if self.command == "GET" and parsed.path == "/__codex_overload_health":
            nonce = parse_qs(parsed.query).get("nonce", [""])[0]
            if ARGS.identity_key and len(nonce) == 64 and all(c in "0123456789abcdef" for c in nonce):
                proof = nonce + ":" + ARGS.relay_digest
                signature = hmac.new(ARGS.identity_key, proof.encode("ascii"), hashlib.sha256).hexdigest()
                self._send_simple(200, {"Content-Type": "text/plain"}, (ARGS.relay_digest + ":" + signature).encode("ascii"))
            else:
                self._send_simple(404, {"Content-Type": "text/plain"}, b"not found\n")
            return
        path = self.path
        upstream_path = ARGS.upstream_prefix + path
        body = read_request_body(self)
        headers = forward_headers(self)

        is_responses = self.command == "POST" and path.split("?")[0].endswith("/responses")
        if not is_responses:
            self._passthrough(upstream_path, headers, body)
            return

        cport = self.client_address[1]
        log(f"[{cport}] {self.command} {parsed.path} ({len(body)}B){analyze(self, body)}")
        deadline = time.monotonic() + ARGS.total_budget
        attempt_no = 0
        last = None
        while True:
            if self._client_gone():
                # Codex cancelled the turn or exited; stop burning upstream quota.
                log(f"[{cport}] abandoning retries after {attempt_no} attempts (client gone)")
                return
            if time.monotonic() >= deadline:
                log(f"[{cport}] giving up after {attempt_no} attempts")
                if last:
                    self._retry_failure(*last)
                else:
                    self._send_simple(504, {"Content-Type": "text/plain"}, b"relay: retry deadline reached\n")
                return
            attempt_no += 1
            mode, status, resp_headers, prelude, conn, resp = attempt(
                upstream_path, headers, body, ARGS.timeout,
                min(deadline, time.monotonic() + ARGS.commit_deadline), self._client_gone,
                stream_idle_timeout=getattr(ARGS, "stream_idle_timeout", None),
            )
            if mode == "stream":
                if getattr(conn, "_relay_prelude_cap_hit", False):
                    log(f"[{cport}] prelude_cap_hit limit={len(prelude)}B; committing without replay")
                log(f"[{cport}] attempt {attempt_no}: ok, streaming")
                self._stream_back(resp_headers, prelude, conn, resp)
                return
            if mode == "passthrough":
                log(f"[{cport}] attempt {attempt_no}: upstream {status}, passthrough ({resp})")
                self._send_simple(status, resp_headers, prelude)
                return
            last = (status, resp_headers, prelude)
            hint = retry_after(resp_headers)
            # An opt-in cap on embedded hints never shortens HTTP Retry-After.
            cap = getattr(ARGS, "retry_after_cap", None)
            effective_hint = (retry_after(resp_headers, cap)
                              if cap is not None and getattr(resp_headers, "event_retry_after", 0) > cap
                              else hint)
            capped = f" capped_to={effective_hint:g}s (opt-in --retry-after-cap)" if effective_hint < hint else ""
            log(f"[{cport}] attempt {attempt_no}: retryable ({resp}) retry_after={hint:g}s{capped}")
            if attempt_no >= ARGS.max_attempts or time.monotonic() >= deadline:
                log(f"[{cport}] giving up after {attempt_no} attempts")
                self._retry_failure(*last)
                return
            delay = min(ARGS.backoff_max, ARGS.backoff_base * (1.6 ** (attempt_no - 1)))
            delay = max(delay * random.uniform(0.7, 1.3), effective_hint)
            now = time.monotonic()
            if effective_hint >= deadline - now:
                log(f"[{cport}] retry delay exceeds remaining budget ({max(0, deadline - now):.1f}s); "
                    "no further attempt before deadline")
            end = min(deadline, now + delay)
            while time.monotonic() < end:
                if self._client_gone():
                    log(f"[{cport}] abandoning retries after {attempt_no} attempts (client gone)")
                    return
                time.sleep(min(0.1, max(0, end - time.monotonic())))

    def _retry_failure(self, status, headers, body):
        if status:
            self._send_simple(status, headers, body)
        else:
            self._send_simple(503, {"Content-Type": "text/plain"}, b"relay: upstream unavailable\n")

    def _client_gone(self):
        """True when the Codex side has closed its end of the socket."""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _passthrough(self, path, headers, body):
        started = time.time()
        log_path = path.partition("?")[0]
        conn = upstream_connection(ARGS.timeout)
        try:
            conn.request(self.command, path, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            self._send_simple(resp.status, dict(resp.getheaders()), data)
            log(f"[{self.client_address[1]}] {self.command} {log_path} -> {resp.status} "
                f"{len(data)}B in {time.time() - started:.1f}s")
        except Exception as exc:  # noqa: BLE001
            log(f"[{self.client_address[1]}] {self.command} {log_path} -> error {type(exc).__name__}")
            self._send_simple(502, {"Content-Type": "text/plain"}, f"relay: {exc}\n".encode())
        finally:
            conn.close()

    def _stream_back(self, resp_headers, prelude, conn, resp):
        # Once committed, preserve all bytes and close even if header delivery fails.
        started = time.monotonic()
        forwarded = 0
        outcome = "eof"
        terminal = "none"
        parser = SSEFrames(max_bytes=262144)
        error_code = "none"
        retry_delay = 0.0
        # Reuse the decision made before committing instead of re-reading the
        # headers: an empty Content-Type can still carry SSE (x-rush, PR #11).
        inspect_sse = bool(getattr(conn, "_relay_inspect_sse", False))

        def observe(chunk):
            nonlocal terminal, error_code, retry_delay
            if inspect_sse:
                for payload in parser.feed(chunk):
                    kind, error = event_details(payload)
                    if kind in ("response.completed", "response.failed", "response.incomplete",
                                "response.error", "error"):
                        terminal = kind
                        code = error.get("code")
                        error_code = ("none" if kind == "response.completed" else
                                      code if isinstance(code, str) and code in OVERLOAD_CODES else "other")
                        retry_delay = event_delay(error)
        try:
            self.send_response(200)
            for key, value in resp_headers.items():
                if key.lower() not in HOP_BY_HOP | {"cache-control"}:
                    self.send_header(key, value)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(prelude)
            self.wfile.flush()
            forwarded += len(prelude)
            observe(prelude)
            while True:
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                forwarded += len(chunk)
                observe(chunk)
        except (OSError, http.client.HTTPException) as exc:
            outcome = "upstream idle timeout" if isinstance(exc, TimeoutError) else "transport interrupted"
        finally:
            watch = getattr(conn, "_relay_watch", None)
            if watch and watch.reason:
                outcome = watch.reason
            cport = getattr(self, "client_address", (None, "?"))[1]
            inspection = "" if inspect_sse else " sse=no;"
            log(f"[{cport}] stream ended: {outcome}; terminal={terminal};{inspection} "
                f"forwarded={forwarded}B; elapsed={time.monotonic() - started:.1f}s; "
                f"code={error_code}; retry_after={retry_delay:g}s; skipped_events={parser.skipped}; not replayed")
            if watch:
                watch.close()
            if hasattr(resp, 'close'):
                resp.close()
            conn.close()

    def _send_simple(self, status, headers, data):
        self.send_response(status)
        for k, v in headers.items():
            if k.lower() in HOP_BY_HOP:
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy


def parse_upstream(value):
    scheme = "https"
    if value.startswith("http://"):
        scheme, value = "http", value[len("http://"):]
    elif value.startswith("https://"):
        value = value[len("https://"):]
    hostport, _, path = value.partition("/")
    host, _, port = hostport.partition(":")
    port = int(port) if port else (80 if scheme == "http" else 443)
    prefix = "/" + path.strip("/") if path.strip("/") else ""
    return scheme, host, port, prefix


def positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number of seconds")
    return seconds


def main():
    global ARGS
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--upstream", default="chatgpt.com/backend-api/codex")
    p.add_argument("--proxy", default="", help="e.g. http://127.0.0.1:7897")
    p.add_argument("--max-attempts", type=int, default=30)
    p.add_argument("--total-budget", type=float, default=300.0)
    p.add_argument("--backoff-base", type=float, default=1.0)
    p.add_argument("--backoff-max", type=float, default=8.0)
    p.add_argument("--retry-after-cap", type=positive_seconds, default=None,
                   help="opt-in: retry sooner than an embedded SSE hint by capping it "
                        "at this many seconds. HTTP Retry-After still applies. Default: off")
    p.add_argument("--commit-deadline", type=float, default=120.0,
                   help="max seconds to hold the stream head while deciding to retry")
    p.add_argument("--prelude-limit", type=int, default=1048576,
                   help="maximum buffered SSE head in bytes before conservative commit (default: 1 MiB)")
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--stream-idle-timeout", type=positive_seconds, default=None,
                   help="max seconds without upstream bytes in an SSE response (default: --timeout); "
                        "closes stalled streams without replaying the POST")
    p.add_argument("--log", default="")
    p.add_argument("--identity-file", default="", help="local key for installer readiness verification")
    ARGS = p.parse_args()
    if not 1 <= ARGS.prelude_limit <= 16 * 1024 * 1024:
        p.error("--prelude-limit must be 1..16777216 bytes")
    ARGS.identity_key = b""
    with open(__file__, "rb") as f:
        ARGS.relay_digest = hashlib.sha256(f.read()).hexdigest()
    if ARGS.identity_file:
        with open(ARGS.identity_file, "rb") as f:
            ARGS.identity_key = f.read()
        if len(ARGS.identity_key) != 32:
            p.error("invalid relay identity key")

    if ARGS.log and os.path.exists(ARGS.log):
        try:
            LOG_SIZE[0] = os.path.getsize(ARGS.log)
        except OSError:
            LOG_SIZE[0] = 0
    ARGS.upstream_scheme, ARGS.upstream_host, ARGS.upstream_port, ARGS.upstream_prefix = (
        parse_upstream(ARGS.upstream)
    )
    if ARGS.proxy:
        host, _, port = ARGS.proxy.replace("http://", "").partition(":")
        ARGS.proxy = (host, int(port or 80))

    srv = LocalRelayServer(("127.0.0.1", ARGS.port), Handler)
    log(f"relay listening on 127.0.0.1:{ARGS.port} -> {ARGS.upstream_scheme}://{ARGS.upstream} via {ARGS.proxy}")
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
