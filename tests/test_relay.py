"""Isolated HTTP tests for retry, streaming, privacy and local identity."""
import argparse
import contextlib
import gzip
import hashlib
import http.client
import importlib.util
import io
import json
import os
import socket
import ssl
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('relay', ROOT / 'relay' / 'relay.py')
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)
spec = importlib.util.spec_from_file_location('identity', ROOT / 'relay' / 'identity.py')
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)


class MockUpstream(BaseHTTPRequestHandler):
    queued = []
    calls = 0
    retry_delay = '0'
    last_headers = {}
    get_body = b'{}'
    get_headers = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        type(self).last_headers = dict(self.headers)
        body = type(self).get_body
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        for key, value in type(self).get_headers.items():
            self.send_header(key, value)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', 0)))
        type(self).last_headers = dict(self.headers)
        type(self).calls += 1
        status, content_type, payload = type(self).queued.pop(0)
        if callable(payload):
            payload(self)
            return
        self.send_response(status)
        if content_type is not None:
            self.send_header('Content-Type', content_type)
        self.send_header('Retry-After', type(self).retry_delay)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def event(value):
    return b'data: ' + json.dumps(value).encode() + b'\n\n'


class RelayStartupTests(unittest.TestCase):
    def test_stream_idle_timeout_requires_positive_finite_seconds(self):
        for value in ('0', '-1', 'nan', 'inf', '-inf'):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                relay.positive_seconds(value)
        self.assertEqual(relay.positive_seconds('0.25'), 0.25)

    def test_startup_never_waits_for_reverse_dns(self):
        with mock.patch('socket.getfqdn', side_effect=AssertionError('unexpected reverse DNS')):
            server = relay.LocalRelayServer(('127.0.0.1', 0), relay.Handler)
            try:
                self.assertEqual(server.server_name, '127.0.0.1')
                self.assertGreater(server.server_port, 0)
            finally:
                server.server_close()


class RelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = relay.LocalRelayServer(('127.0.0.1', 0), MockUpstream)
        cls.server = relay.LocalRelayServer(('127.0.0.1', 0), relay.Handler)
        for server in (cls.upstream, cls.server):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.upstream, cls.server):
            server.shutdown()
            server.server_close()

    def setUp(self):
        MockUpstream.calls = 0
        MockUpstream.retry_delay = '0'
        MockUpstream.queued = []
        MockUpstream.last_headers = {}
        MockUpstream.get_body = b'{}'
        MockUpstream.get_headers = {}
        relay.ARGS = types.SimpleNamespace(
            upstream_host='127.0.0.1', upstream_port=self.upstream.server_port,
            upstream_scheme='http', upstream_prefix='', proxy=None, log='',
            total_budget=3, max_attempts=1, timeout=2, commit_deadline=2,
            backoff_max=0, backoff_base=0, identity_key=b'', relay_digest='',
            retry_after_cap=None)

    def request(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        conn.request('POST', '/responses', b'{}')
        resp = conn.getresponse()
        result = resp.status, dict(resp.getheaders()), resp.read()
        conn.close()
        return result

    def test_non_responses_request_passes_accept_encoding_through(self):
        payload = gzip.compress(b'{"models": []}')
        MockUpstream.get_body = payload
        MockUpstream.get_headers = {'Content-Encoding': 'gzip'}
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            conn.request('GET', '/backend-api/codex/models?client_version=PRIVATE',
                         headers={'Accept-Encoding': 'gzip, br'})
            resp = conn.getresponse()
            headers = dict(resp.getheaders())
            body = resp.read()
        self.assertNotIn('PRIVATE', output.getvalue())
        conn.close()
        self.assertEqual(MockUpstream.last_headers.get('Accept-Encoding'), 'gzip, br')
        self.assertEqual(headers.get('Content-Encoding'), 'gzip')
        self.assertEqual(body, payload)

    def test_responses_request_still_forces_identity(self):
        ok = event({'type': 'response.output_text.delta', 'delta': 'test'})
        MockUpstream.queued = [(200, 'text/event-stream', ok)]
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        conn.request('POST', '/responses', b'{}', headers={'Accept-Encoding': 'gzip'})
        resp = conn.getresponse()
        status, body = resp.status, resp.read()
        conn.close()
        self.assertEqual((status, body), (200, ok))
        self.assertEqual(MockUpstream.last_headers.get('Accept-Encoding'), 'identity')

    def test_retries_overload_before_output(self):
        overload = event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
        ok = event({'type': 'response.output_text.delta', 'delta': 'test'})
        MockUpstream.queued = [(200, 'text/event-stream', overload), (200, 'text/event-stream', ok)]
        relay.ARGS.max_attempts = 2
        status, _, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, ok, 2))

    def test_empty_content_type_hidden_failure_is_retried(self):
        # Issue #13: 200, missing or blank Content-Type, setup, then refusal.
        setup = b''.join(event({'type': 'response.' + stage})
                         for stage in ('created', 'in_progress', 'metadata'))
        overload = event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
        ok = event({'type': 'response.completed'})
        for ctype in (None, '', '   '):
            with self.subTest(ctype=ctype):
                MockUpstream.calls = 0
                MockUpstream.queued = [(200, ctype, setup + overload), (200, ctype, ok)]
                relay.ARGS.max_attempts = 2
                status, headers, body = self.request()
                self.assertEqual((status, body, MockUpstream.calls), (200, ok, 2))
                self.assertEqual(headers['Content-Type'], 'text/event-stream')

    def test_compressed_headerless_response_is_not_inspected(self):
        payload = gzip.compress(event({'type': 'error', 'error': {'code': 'server_is_overloaded'}}))

        def compressed(handler):
            handler.send_response(200)
            handler.send_header('Content-Encoding', 'gzip')
            handler.send_header('Content-Length', str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)

        MockUpstream.queued = [(200, None, compressed)]
        relay.ARGS.max_attempts = 2
        status, headers, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, payload, 1))
        self.assertEqual(headers['Content-Encoding'], 'gzip')
        self.assertNotIn('Content-Type', headers)

    def test_ambiguous_eof_is_never_replayed(self):
        setup = event({'type': 'response.created'})
        for ctype, first in ((None, b''), ('', setup), ('text/event-stream', setup),
                             (None, setup + b'data: {"type":"response.output_text.delta"')):
            with self.subTest(ctype=ctype, first=first):
                MockUpstream.calls = 0
                MockUpstream.queued = [(200, ctype, first), (200, ctype, event({'type': 'response.completed'}))]
                relay.ARGS.max_attempts = 2
                status, headers, body = self.request()
                self.assertEqual(MockUpstream.calls, 1)
                if not first:
                    self.assertEqual((status, body), (200, b''))
                    self.assertNotIn('Content-Type', headers)
                else:
                    self.assertEqual(status, 502)
                    self.assertIn(b'ended before output', body)

    def test_output_inside_setup_or_failure_never_replayed(self):
        error = {'code': 'server_is_overloaded'}
        overload = event({'type': 'error', 'error': error})
        added = 'response.output_item.added'
        examples = [
            {'type': 'response.content_part.added', 'part': {'type': 'output_text', 'text': 'visible'}},
            {'type': 'response.content_part.added', 'part': {'type': 'image', 'url': 'image'}},
            {'type': 'response.reasoning_summary_part.added', 'part': {'type': 'summary_text', 'text': 'summary'}},
            {'type': added, 'item': {'type': 'message', 'role': 'assistant', 'content': [], 'tool_calls': [{}]}},
            {'type': added, 'item': {'type': 'reasoning', 'summary': [{'text': 'summary'}]}},
            {'type': added, 'item': {'type': 'reasoning', 'encrypted_content': 'opaque'}},
            {'type': 'response.failed', 'response': {'error': error, 'output': [{'type': 'function_call'}]}},
        ]
        for example in examples:
            with self.subTest(example=example):
                payload = event(example) + overload
                MockUpstream.calls = 0
                MockUpstream.queued = [(200, None, payload), (200, None, b'unexpected')]
                relay.ARGS.max_attempts = 2
                self.assertEqual(self.request()[2], payload)
                self.assertEqual(MockUpstream.calls, 1)

    def test_bom_does_not_hide_first_output(self):
        payload = (b'\xef\xbb\xbf' + event({'type': 'response.output_text.delta', 'delta': 'visible'})
                   + event({'type': 'error', 'error': {'code': 'server_is_overloaded'}}))
        MockUpstream.queued = [(200, None, payload), (200, None, b'unexpected')]
        relay.ARGS.max_attempts = 2
        self.assertEqual(self.request()[2], payload)
        self.assertEqual(MockUpstream.calls, 1)
        for prefix in (b'\xef', b'\xef\xbb'):
            self.assertIsNone(relay.looks_like_sse_start(prefix))

    def test_empty_content_type_with_output_is_not_replayed(self):
        payload = event({'type': 'response.output_text.delta', 'delta': 'test'})
        MockUpstream.queued = [(200, '', payload)]
        relay.ARGS.max_attempts = 3
        self.assertEqual(self.request()[2], payload)
        self.assertEqual(MockUpstream.calls, 1)

    def test_empty_content_type_non_sse_body_is_forwarded_untouched(self):
        # Frame guard (suggested by x-rush on PR #11): a header-less body that
        # does not open with an SSE frame is not held for inspection or
        # replayed, even when it mentions an overload code.
        payload = b'{"error": {"code": "server_is_overloaded"}}'
        MockUpstream.queued = [(200, '', payload)]
        relay.ARGS.max_attempts = 3
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status, _, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, payload, 1))
        self.assertIn('terminal=none; sse=no;', output.getvalue())

    def test_empty_content_type_stream_logs_completion_terminal(self):
        payload = event({'type': 'response.completed'})
        MockUpstream.queued = [(200, '', payload)]
        relay.ARGS.max_attempts = 3
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status, _, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, payload, 1))
        self.assertIn('stream ended: eof; terminal=response.completed', output.getvalue())

    def test_empty_content_type_post_commit_overload_logs_code(self):
        delta = event({'type': 'response.output_text.delta', 'delta': 'test'})
        overload = event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
        payload = delta + overload
        MockUpstream.queued = [(200, '', payload)]
        relay.ARGS.max_attempts = 3
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status, _, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, payload, 1))
        self.assertIn('terminal=error', output.getvalue())
        self.assertIn('code=server_is_overloaded', output.getvalue())

    def test_looks_like_sse_start(self):
        self.assertTrue(relay.looks_like_sse_start(b'data: {"type": "x"}\n\n'))
        self.assertTrue(relay.looks_like_sse_start(b'event: message\ndata: {}\n\n'))
        self.assertTrue(relay.looks_like_sse_start(b': keep-alive\n\ndata: {}\n\n'))
        self.assertTrue(relay.looks_like_sse_start(b'\xef\xbb\xbfdata: {}\n\n'))
        self.assertFalse(relay.looks_like_sse_start(b'{"error": {}}'))
        self.assertFalse(relay.looks_like_sse_start(b'<html>nope</html>'))
        self.assertIsNone(relay.looks_like_sse_start(b'da'))
        self.assertIsNone(relay.looks_like_sse_start(b''))

    def test_placeholder_output_events_do_not_commit_before_output(self):
        placeholders = (
            event({'type': 'response.output_item.added', 'item': {
                'id': 'msg_1', 'type': 'message', 'role': 'assistant',
                'status': 'in_progress', 'content': [],
                'phase': 'commentary', 'end_turn': False}}),
            event({'type': 'response.output_item.added', 'item': {
                'id': 'rs_1', 'type': 'reasoning', 'summary': []}}),
            event({'type': 'response.content_part.added',
                   'part': {'type': 'output_text', 'text': ''}}),
            event({'type': 'response.reasoning_summary_part.added',
                   'part': {'type': 'summary_text', 'text': ''}}),
        )
        ok = event({'type': 'response.output_text.delta', 'delta': 'test'})
        for placeholder in placeholders:
            with self.subTest(placeholder=placeholder):
                MockUpstream.calls = 0
                refusal = event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
                MockUpstream.queued = [(200, 'text/event-stream', placeholder + refusal),
                                       (200, 'text/event-stream', ok)]
                relay.ARGS.max_attempts = 2
                self.assertEqual(self.request()[2], ok)
                self.assertEqual(MockUpstream.calls, 2)

    def test_retry_after_hint_is_capped_only_when_opted_in(self):
        overload = event({'type': 'error', 'error': {
            'code': 'server_is_overloaded', 'headers': {'retry-after': '319'}}})
        ok = event({'type': 'response.output_text.delta', 'delta': 'test'})
        MockUpstream.queued = [(200, 'text/event-stream', overload),
                               (200, 'text/event-stream', ok)]
        relay.ARGS.max_attempts = 2
        relay.ARGS.retry_after_cap = 0.2
        started = time.monotonic()
        self.assertEqual(self.request()[2], ok)
        self.assertEqual(MockUpstream.calls, 2)
        self.assertLess(time.monotonic() - started, 2)

    def test_opt_in_cap_does_not_shorten_http_retry_after(self):
        relay.ARGS.max_attempts = 2
        relay.ARGS.total_budget = 0.25
        relay.ARGS.retry_after_cap = 0.01
        MockUpstream.retry_delay = '319'
        MockUpstream.queued = [(429, 'application/json', b'{}'), (200, None, b'unexpected')]
        self.assertEqual(self.request()[0], 429)
        self.assertEqual(MockUpstream.calls, 1)

    def test_retry_after_hint_is_honoured_by_default(self):
        # Default (no --retry-after-cap): a hint longer than the remaining
        # budget is respected, not shortened; the relay waits out the budget
        # and gives up without an early retry (issue #9 preference).
        overload = event({'type': 'error', 'error': {
            'code': 'server_is_overloaded', 'headers': {'retry-after': '319'}}})
        ok = event({'type': 'response.output_text.delta', 'delta': 'test'})
        MockUpstream.queued = [(200, None, overload), (200, None, ok)]
        relay.ARGS.max_attempts = 5
        relay.ARGS.total_budget = 0.5
        self.assertIsNone(relay.ARGS.retry_after_cap)
        output = io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stdout(output):
            status, headers, body = self.request()
        elapsed = time.monotonic() - started
        self.assertEqual((status, body, MockUpstream.calls), (200, overload, 1))
        self.assertEqual(headers['Content-Type'], 'text/event-stream')
        self.assertIn('retry_after=319s', output.getvalue())
        self.assertIn('exceeds remaining budget', output.getvalue())
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 2)

    def test_large_lifecycle_echo_can_retry_before_output(self):
        setup = event({'type': 'response.created', 'response': {'output': [], 'tools': 'x' * 817000}})
        refused = event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
        ok = event({'type': 'response.output_text.delta', 'delta': 'test'})
        MockUpstream.queued = [(200, 'text/event-stream', setup + refused), (200, 'text/event-stream', ok)]
        relay.ARGS.max_attempts = 2
        self.assertEqual(self.request()[2], ok)
        self.assertEqual(MockUpstream.calls, 2)

    def test_large_lifecycle_with_output_is_never_retried(self):
        setup = event({'type': 'response.created', 'response': {'output': [{'text': 'already generated'}], 'tools': 'x' * 817000}})
        refused = event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
        MockUpstream.queued = [(200, 'text/event-stream', setup + refused)]
        relay.ARGS.max_attempts = 2
        self.assertEqual(self.request()[2], setup + refused)
        self.assertEqual(MockUpstream.calls, 1)

    def test_prelude_cap_is_logged_and_diagnostics_recover_after_large_frame(self):
        relay.ARGS.prelude_limit = 262144
        relay.ARGS.max_attempts = 3
        setup = event({'type': 'response.created', 'response': {'output': [], 'tools': 'PRIVATE' * 120000}})
        refused = event({'type': 'response.failed', 'response': {'error': {
            'code': 'server_is_overloaded', 'message': 'PRIVATE_ERROR',
            'headers': {'retry-after': '355', 'retry-after-ms': '355000'}}}})
        MockUpstream.queued = [(200, 'text/event-stream', setup + refused)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(self.request()[2], setup + refused)
        self.assertEqual(MockUpstream.calls, 1)
        self.assertEqual(output.getvalue().count('prelude_cap_hit limit=262144B'), 1)
        self.assertIn('terminal=response.failed', output.getvalue())
        self.assertIn('code=server_is_overloaded; retry_after=355s; skipped_events=1', output.getvalue())
        self.assertNotIn('PRIVATE', output.getvalue())

    def test_embedded_retry_hint_outlives_budget_without_resend_or_header_changes(self):
        for kind in ('error', 'response.failed'):
            with self.subTest(kind=kind):
                error = {'code': 'server_is_overloaded', 'headers': {'retry-after-ms': '355000'}}
                doc = {'type': kind, 'error': error} if kind == 'error' else {'type': kind, 'response': {'error': error}}
                payload = event(doc)
                MockUpstream.calls = 0
                MockUpstream.queued = [(200, 'text/event-stream', payload)]
                relay.ARGS.max_attempts = 3
                relay.ARGS.total_budget = 0.15
                started = time.monotonic()
                status, headers, body = self.request()
                self.assertEqual((status, body, MockUpstream.calls), (200, payload, 1))
                self.assertEqual(headers['Retry-After'], '0')
                self.assertNotIn('retry-after-ms', {k.lower() for k in headers})
                self.assertLess(time.monotonic() - started, 1)

    def test_unknown_error_code_is_not_logged(self):
        payload = event({'type': 'response.failed', 'response': {'error': {'code': 'PRIVATE_CODE'}}})
        MockUpstream.queued = [(200, 'text/event-stream', payload)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(self.request()[2], payload)
        self.assertIn('code=other', output.getvalue())
        self.assertNotIn('PRIVATE_CODE', output.getvalue())

    def stalled_stream(self, head):
        def send(handler):
            handler.send_response(200)
            handler.send_header('Content-Type', 'text/event-stream')
            handler.end_headers()
            handler.wfile.write(head)
            handler.wfile.flush()
            handler.connection.settimeout(3)
            # Wait until the relay closes; never call a real model.
            with contextlib.suppress(OSError):
                handler.connection.recv(1)
        return send

    def test_idle_setup_stream_returns_504_without_replaying(self):
        relay.ARGS.stream_idle_timeout = 0.2
        relay.ARGS.max_attempts = 3
        for head in (b'', event({'type': 'response.created', 'response': {'output': []}})):
            with self.subTest(head=head):
                MockUpstream.calls = 0
                MockUpstream.queued = [(200, 'text/event-stream', self.stalled_stream(head))]
                output = io.StringIO()
                started = time.monotonic()
                with contextlib.redirect_stdout(output):
                    status, _, body = self.request()
                self.assertEqual(status, 504)
                self.assertIn(b'not replayed', body)
                self.assertEqual(MockUpstream.calls, 1)
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertIn('upstream idle timeout', output.getvalue())

    def test_idle_committed_stream_closes_without_replay_or_private_logs(self):
        relay.ARGS.stream_idle_timeout = 0.2
        relay.ARGS.max_attempts = 3
        head = event({'type': 'response.reasoning_text.delta', 'delta': 'SYNTHETIC_PRIVATE_CONTENT'})
        MockUpstream.queued = [(200, 'text/event-stream', self.stalled_stream(head))]
        output = io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stdout(output):
            status, _, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, head, 1))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIn('stream ended: upstream idle timeout; terminal=none', output.getvalue())
        self.assertNotIn('SYNTHETIC_PRIVATE_CONTENT', output.getvalue())

    def test_idle_timeout_resets_on_activity_instead_of_limiting_total_stream(self):
        relay.ARGS.stream_idle_timeout = 0.3
        head = event({'type': 'response.output_text.delta', 'delta': 'test'})
        tail = event({'type': 'response.completed'})
        def active(handler):
            handler.send_response(200)
            handler.send_header('Content-Type', 'text/event-stream')
            handler.end_headers()
            for chunk in (head, head, head, head, tail):
                handler.wfile.write(chunk)
                handler.wfile.flush()
                time.sleep(0.1)
        MockUpstream.queued = [(200, 'text/event-stream', active)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status, _, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, head * 4 + tail, 1))
        self.assertIn('stream ended: eof; terminal=response.completed', output.getvalue())

    def test_truncated_chunked_stream_is_logged_and_not_replayed(self):
        head = event({'type': 'response.output_text.delta', 'delta': 'test'})
        def truncated(handler):
            handler.send_response(200)
            handler.send_header('Content-Type', 'text/event-stream')
            handler.send_header('Transfer-Encoding', 'chunked')
            handler.end_headers()
            handler.wfile.write(('%x\r\n' % len(head)).encode() + head + b'\r\n4\r\nx')
        relay.ARGS.max_attempts = 3
        MockUpstream.queued = [(200, 'text/event-stream', truncated)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status, _, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, head + b'x', 1))
        self.assertIn('stream ended: transport interrupted; terminal=none', output.getvalue())

    def test_stream_idle_override_does_not_change_json_passthrough(self):
        relay.ARGS.stream_idle_timeout = 0.05
        payload = b'{"output":[]}'
        def slow_json(handler):
            handler.send_response(200)
            handler.send_header('Content-Type', 'application/json')
            handler.send_header('Content-Length', str(len(payload)))
            handler.end_headers()
            time.sleep(0.2)
            handler.wfile.write(payload)
        MockUpstream.queued = [(200, 'application/json', slow_json)]
        self.assertEqual(self.request()[2], payload)

    def test_websocket_upgrade_declined_locally_for_http_fallback(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)
        conn.request('GET', '/responses', headers={'Connection': 'Upgrade', 'Upgrade': 'websocket',
                                                  'Authorization': 'Bearer synthetic-local-only'})
        response = conn.getresponse()
        self.assertEqual(response.status, 426)
        self.assertIn(b'HTTP/SSE', response.read())
        conn.close()
        self.assertEqual(MockUpstream.calls, 0)

    def test_exhausted_429_preserves_status_headers_and_body(self):
        MockUpstream.retry_delay = '17'
        MockUpstream.queued = [(429, 'application/json', b'{"error":"rate limited"}')]
        status, headers, body = self.request()
        self.assertEqual(status, 429)
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(headers['Retry-After'], '17')
        self.assertEqual(body, b'{"error":"rate limited"}')

    def test_exhausted_sse_overload_preserves_event(self):
        payload = event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
        MockUpstream.queued = [(200, 'text/event-stream', payload)]
        self.assertEqual(self.request()[2], payload)

    def test_event_text_is_not_logged(self):
        payload = event({'type': 'response.output_text.delta', 'delta': 'SYNTHETIC_PRIVATE_CONTENT'})
        MockUpstream.queued = [(200, 'text/event-stream', payload)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(self.request()[2], payload)
        self.assertNotIn('SYNTHETIC_PRIVATE_CONTENT', output.getvalue())

    def test_committed_stream_does_not_drop_text_or_retry(self):
        class Handler:
            def __init__(self): self.wfile = io.BytesIO()
            def send_response(self, *args): pass
            def send_header(self, *args): pass
            def end_headers(self): pass
        class Connection:
            def close(self): pass
        class Response:
            def __init__(self, chunk): self.chunks = [chunk, b'']
            def read1(self, size): return self.chunks.pop(0)
        prelude = event({'type': 'response.reasoning_summary_text.delta', 'delta': 'thinking'})
        chunk = event({'type': 'response.output_text.delta', 'delta': 'hello'}) + event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
        handler = Handler()
        relay.Handler._stream_back(handler, {}, prelude, Connection(), Response(chunk))
        self.assertEqual(handler.wfile.getvalue(), prelude + chunk)

    def test_valid_json_passes_once_with_content_type(self):
        payload = b'{"id":"synthetic","output":[]}'
        MockUpstream.queued = [(200, 'application/json', payload)]
        relay.ARGS.max_attempts = 3
        status, headers, body = self.request()
        self.assertEqual((status, body, MockUpstream.calls), (200, payload, 1))
        self.assertEqual(headers['Content-Type'], 'application/json')

    def test_tool_image_and_unknown_output_never_replayed(self):
        for kind in ('response.function_call_arguments.delta',
                     'response.image_generation_call.partial_image',
                     'response.reasoning_text.delta', 'future.output.event'):
            with self.subTest(kind=kind):
                MockUpstream.calls = 0
                payload = event({'type': kind, 'delta': 'synthetic'}) + event({'type': 'error', 'error': {'code': 'server_is_overloaded'}})
                MockUpstream.queued = [(200, 'text/event-stream', payload)]
                relay.ARGS.max_attempts = 3
                self.assertEqual(self.request()[2], payload)
                self.assertEqual(MockUpstream.calls, 1)

    def test_multiline_crlf_sse_overload_retries(self):
        overload = b'data: {"type":"response.error",\r\ndata: "error":{"code":"server_is_overloaded"}}\r\n\r\n'
        output = event({'type': 'response.completed'})
        MockUpstream.queued = [(200, 'text/event-stream', overload), (200, 'text/event-stream', output)]
        relay.ARGS.max_attempts = 2
        self.assertEqual(self.request()[2], output)
        self.assertEqual(MockUpstream.calls, 2)

    def test_quota_error_does_not_retry_even_if_message_mentions_overload(self):
        payload = event({'type': 'error', 'error': {'code': 'insufficient_quota', 'message': 'overloaded'}})
        MockUpstream.queued = [(200, 'text/event-stream', payload)]
        relay.ARGS.max_attempts = 3
        self.assertEqual(self.request()[2], payload)
        self.assertEqual(MockUpstream.calls, 1)

    def test_retry_after_outlives_budget_preserves_error_without_resend(self):
        MockUpstream.retry_delay = '17'
        MockUpstream.queued = [(429, 'application/json', b'{"error":"rate limited"}')]
        relay.ARGS.max_attempts = 3
        relay.ARGS.total_budget = 0.2
        started = time.monotonic()
        status, headers, body = self.request()
        self.assertEqual((status, MockUpstream.calls), (429, 1))
        self.assertEqual(headers['Retry-After'], '17')
        self.assertLess(time.monotonic() - started, 2)

    def test_identity_rejects_other_key_and_non_relay_listener(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'key'
            other = Path(tmp) / 'other'
            relay.ARGS.identity_key = identity.init(path)
            identity.init(other)
            relay.ARGS.relay_digest = hashlib.sha256((ROOT / 'relay' / 'relay.py').read_bytes()).hexdigest()
            self.assertTrue(identity.check(path, self.server.server_port, ROOT / 'relay' / 'relay.py'))
            self.assertFalse(identity.check(other, self.server.server_port, ROOT / 'relay' / 'relay.py'))
            self.assertFalse(identity.check(path, self.upstream.server_port, ROOT / 'relay' / 'relay.py'))
            different = Path(tmp) / 'changed.py'
            different.write_text('changed')
            self.assertFalse(identity.check(path, self.server.server_port, different))


class FramingAndCancellationTests(unittest.TestCase):
    def test_bounded_frames_skip_whole_event_and_resume_at_delimiter(self):
        for newline in (b'\n', b'\r', b'\r\n'):
            with self.subTest(newline=newline):
                parser = relay.SSEFrames(max_bytes=64)
                # The embedded data: line must not become a separate event.
                raw = b'data: ' + b'x' * 200 + newline + b'data: fake' + newline * 2 + b'data: next' + newline * 2
                result = []
                for byte in raw:
                    result.extend(parser.feed(bytes([byte])))
                    self.assertLessEqual(len(parser.line) + sum(map(len, parser.data)), 64)
                self.assertEqual(result, [b'next'])
                self.assertEqual(parser.skipped, 1)

    def test_retry_hints_are_finite_and_choose_longest_delay(self):
        self.assertEqual(relay.retry_after({'retry-after': '2', 'Retry-After-Ms': '3500'}), 3.5)
        for value in ('nan', 'inf', '-inf', '-1', 'invalid', {}, [], None):
            self.assertEqual(relay.retry_after({'retry-after-ms': value}), 0)

    def test_frames_across_every_byte_with_all_line_endings(self):
        parser = relay.SSEFrames()
        payload = b'data: {"a":\r\ndata: 1}\r\n\r\n: comment\r\rdata: next\n\n'
        results = []
        for byte in payload:
            results.extend(parser.feed(bytes([byte])))
        self.assertEqual(results, [b'{"a":\n1}', b'next'])

    def test_retry_after_supports_http_date(self):
        with mock.patch.object(relay.time, 'time', return_value=0):
            self.assertEqual(relay.retry_after({'retry-after': 'Thu, 01 Jan 1970 00:00:05 GMT'}), 5)
        self.assertEqual(relay.retry_after({'Retry-After': 'bad'}), 0)

    def run_blocked_attempt(self, cancel=False):
        accepted = threading.Event()
        finished = threading.Event()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            port = listener.getsockname()[1]
            def upstream():
                conn, _ = listener.accept()
                with conn:
                    conn.recv(65536)
                    accepted.set()
                    finished.wait(3)
            worker = threading.Thread(target=upstream, daemon=True)
            worker.start()
            started = time.monotonic()
            cancelled = lambda: cancel and accepted.is_set()
            try:
                with mock.patch.object(relay, 'upstream_connection', side_effect=lambda timeout: http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)):
                    result = relay.attempt('/responses', {}, b'{}', 10, started + (2 if cancel else 0.3), cancelled)
                self.assertEqual(result[0], 'passthrough')
                self.assertIn(result[1], (502, 504))
                self.assertLess(time.monotonic() - started, 1.5)
            finally:
                finished.set()
                worker.join(2)

    def test_https_stream_survives_read_polling_and_commit_deadline(self):
        openssl = shutil.which('openssl')
        if not openssl and Path(r'C:\Program Files\Git\usr\bin\openssl.exe').exists():
            openssl = r'C:\Program Files\Git\usr\bin\openssl.exe'
        if not openssl:
            self.skipTest('openssl not available for disposable TLS fixture')
        with tempfile.TemporaryDirectory() as tmp:
            cert, key = Path(tmp) / 'cert.pem', Path(tmp) / 'key.pem'
            subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=localhost',
                            '-days', '1', '-out', str(cert), '-keyout', str(key)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            first = event({'type': 'response.output_text.delta', 'delta': 'test'})
            last = event({'type': 'response.completed'})
            class SlowTLS(BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_POST(self):
                    self.rfile.read(int(self.headers.get('Content-Length', 0)))
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(first + last)))
                    self.end_headers()
                    self.wfile.write(first)
                    self.wfile.flush()
                    time.sleep(0.5)
                    self.wfile.write(last)
            server = relay.LocalRelayServer(('127.0.0.1', 0), SlowTLS)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            client_context = ssl.create_default_context(cafile=str(cert))
            client_context.check_hostname = False  # isolated localhost fixture certificate
            try:
                with mock.patch.object(relay, 'upstream_connection', side_effect=lambda timeout: http.client.HTTPSConnection('127.0.0.1', server.server_port, timeout=timeout, context=client_context)):
                    mode, status, headers, head, conn, response = relay.attempt('/responses', {}, b'{}', 2, time.monotonic() + 0.4)
                self.assertEqual((mode, status), ('stream', 200))
                try:
                    self.assertEqual(head + response.read(), first + last)
                finally:
                    conn._relay_watch.close()
                    response.close()
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)

    def test_deadline_interrupts_wait_for_headers(self):
        self.run_blocked_attempt()

    def test_cancel_interrupts_wait_for_headers(self):
        self.run_blocked_attempt(cancel=True)


@unittest.skipIf(os.name == 'nt', 'Unix launchers')
class UnixInstallerTests(unittest.TestCase):
    def test_uninstaller_without_editor_does_not_stop_service(self):
        for platform in ('linux', 'mac'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                scripts = home / 'scripts'
                scripts.mkdir()
                script = scripts / ('uninstall-' + platform + '.sh')
                script.write_bytes((ROOT / 'scripts' / script.name).read_bytes())
                env = dict(os.environ, HOME=tmp, CODEX_HOME=str(home / 'codex'),
                           XDG_CONFIG_HOME=str(home / 'xdg-config'),
                           XDG_STATE_HOME=str(home / 'xdg-state'))
                run = subprocess.run(['bash', str(script)], env=env, text=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
                self.assertNotEqual(0, run.returncode, run.stdout)
                self.assertIn('config.toml and the relay were left untouched', run.stdout)

    def test_no_autostart_never_points_config_at_a_dead_port(self):
        for platform in ('linux', 'mac'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                codex = home / 'codex'
                codex.mkdir()
                config = codex / 'config.toml'
                config.write_text('model = "keep"\n')
                env = dict(os.environ, HOME=tmp, CODEX_HOME=str(codex),
                           XDG_CONFIG_HOME=str(home / 'xdg-config'),
                           XDG_STATE_HOME=str(home / 'xdg-state'))
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    port = sock.getsockname()[1]
                run = subprocess.run(['bash', str(ROOT / 'scripts' / ('install-' + platform + '.sh')),
                                      '--port', str(port), '--no-autostart'], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
                self.assertEqual(0, run.returncode, run.stdout)
                self.assertEqual('model = "keep"\n', config.read_text())
                self.assertIn('config.toml was not changed', run.stdout)


if __name__ == '__main__':
    unittest.main()
