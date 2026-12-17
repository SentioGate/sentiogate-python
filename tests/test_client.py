"""Stdlib-only unit tests: python -m unittest discover -s tests"""

import http.client
import io
import json
import os
import unittest
import urllib.error
import urllib.request
from unittest import mock

import sentiogate
from sentiogate import (
    VERSION,
    AutoRouterClient,
    RouterClientError,
    parse_retry_after,
    validate_base_url,
)


class _Resp:
    def __init__(self, body, lines=None):
        self._body = json.dumps(body).encode("utf-8") if body is not None else b""
        self._lines = lines or []
        self._unread = iter(self._lines)

    def read(self):
        return self._body

    def read1(self, n=-1):
        return next(self._unread, b"")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _StreamResp:
    """A streaming response: ``read()`` returns the whole body, ``read1()`` returns one line at a time."""

    def __init__(self, lines, headers=None, status=200):
        self._lines = lines
        self._unread = iter(lines)
        self.headers = headers if headers is not None else {"Content-Type": "text/event-stream"}
        self.status = status

    def read(self):
        return b"".join(self._lines)

    def read1(self, n=-1):
        return next(self._unread, b"")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _hdrs(req):
    """Request headers with lower-cased names (urllib stores them capitalized)."""
    merged = {**req.unredirected_hdrs, **req.headers}
    return {k.lower(): v for k, v in merged.items()}


def _http_err(code, reason, body_dict, headers=None):
    raw = json.dumps(body_dict).encode("utf-8")
    return urllib.error.HTTPError(
        "https://api.test.com/v1/chat/completions",
        code,
        reason,
        headers or {},
        io.BytesIO(raw),
    )


class ClientTests(unittest.TestCase):
    def test_version_and_user_agent(self):
        self.assertEqual(sentiogate.__version__, VERSION)
        self.assertTrue(sentiogate.USER_AGENT.startswith(f"sentiogate-python/{VERSION} ("))

    def test_default_base_url(self):
        self.assertEqual(AutoRouterClient().base_url, "https://api.sentiogate.dev")

    def test_validate_base_url_scheme(self):
        with self.assertRaises(ValueError):
            AutoRouterClient(base_url="file:///etc/passwd")
        with self.assertRaises(ValueError):
            AutoRouterClient(base_url="ftp://evil.com")
        with self.assertRaises(ValueError):
            AutoRouterClient(base_url="not-a-url")

    def test_internal_methods_removed(self):
        client = AutoRouterClient()
        for name in (
            "get_cluster_health",
            "broadcast_cluster_breaker",
            "get_edge_status",
            "verify_turnstile",
            "evaluate_decision",
            "get_evaluations",
            "fork_evaluation",
        ):
            self.assertFalse(hasattr(client, name), name)

    def test_parse_retry_after(self):
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("   "))
        self.assertIsNone(parse_retry_after("not-a-date"))
        self.assertEqual(parse_retry_after("5"), 5.0)
        self.assertEqual(parse_retry_after("1.5"), 1.5)
        # Same as the JS SDK: no sign, exponent, nan or inf in delta-seconds
        for bad in ("-2", "1e3", "nan", "inf", "+3"):
            self.assertIsNone(parse_retry_after(bad), bad)
        self.assertAlmostEqual(
            parse_retry_after("Wed, 21 Oct 2015 07:28:10 GMT", now=1445412480.0),
            10.0,
        )

    def test_clear_cache_is_caller_scoped(self):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append((req.full_url, req.get_method()))
            return _Resp({"status": "cleared"})

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            AutoRouterClient(base_url="https://api.test.com").clear_cache()
        self.assertEqual(seen, [("https://api.test.com/v1/cache", "DELETE")])
        with self.assertRaises(TypeError):
            AutoRouterClient().clear_cache("someone_else")

    def test_m33_chat_sends_no_cache_field_unless_set(self):
        bodies = []

        def fake_urlopen(req, timeout=None):
            bodies.append(json.loads(req.data.decode("utf-8")))
            return _Resp({"choices": [{"message": {"content": "ok"}}]})

        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            client.chat([{"role": "user", "content": "hi"}])
            client.chat([{"role": "user", "content": "hi"}], cache=True)
        self.assertNotIn("cache", bodies[0], "no default cache:false on the wire")
        self.assertIs(bodies[1]["cache"], True)

    def test_chat_sends_auto_and_route_preference(self):
        sent = {}

        def fake_urlopen(req, timeout=None):
            sent.update(json.loads(req.data.decode("utf-8")))
            sent["_ua"] = req.get_header("User-agent")
            sent["_auth"] = req.get_header("Authorization")
            return _Resp({"choices": [{"message": {"content": "hi"}}]})

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            out = AutoRouterClient(base_url="https://api.test.com", api_key="sg_live_abc").chat(
                messages=[{"role": "user", "content": "x"}],
                cache_bypass=True,
                extra_body={"route_preference": "latency", "allow_queue": True},
            )
        self.assertEqual(out["choices"][0]["message"]["content"], "hi")
        self.assertEqual(sent["model"], "auto")
        self.assertEqual(sent["route_preference"], "latency")
        self.assertEqual(sent["_auth"], "Bearer sg_live_abc")
        self.assertTrue(sent["_ua"].startswith("sentiogate-python/"))

    def test_chat_retries_transient_429_and_respects_non_retryable(self):
        calls = {"n": 0}
        sleeps = []

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _http_err(
                    429,
                    "Too Many Requests",
                    {"error": {"code": "upstream_rate_limited", "type": "rate_limit_error", "message": "busy"}},
                    headers={"Retry-After": "2"},
                )
            return _Resp({"choices": [{"message": {"content": "recovered"}}]})

        client = AutoRouterClient(base_url="https://api.test.com", max_retries=1)
        client._sleep = sleeps.append
        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            out = client.chat(messages=[{"role": "user", "content": "hi"}])
        self.assertEqual(out["choices"][0]["message"]["content"], "recovered")
        self.assertEqual(sleeps, [2.0])

        # Non-retryable quota code should not retry even with Retry-After
        def fail_quota(req, timeout=None):
            raise _http_err(
                429,
                "Too Many Requests",
                {"error": {"code": "community_pool_exhausted", "type": "rate_limit_error"}},
                headers={"Retry-After": "5"},
            )

        with (
            mock.patch.object(urllib.request, "urlopen", fail_quota),
            self.assertRaises(RouterClientError) as ctx,
        ):
            client.chat(messages=[{"role": "user", "content": "hi"}])
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(ctx.exception.code, "community_pool_exhausted")

    def test_stream_chat_parses_sse_and_skips_bad_lines(self):
        sse_lines = [
            b": heartbeat\n",
            b'data: {"choices":[{"delta":{"content":"hello"}}]}\n',
            b"data: {not-json}\n",
            b'data: {"choices":[{"delta":{"content":" world"}}]}\n',
            b"data: [DONE]\n",
        ]

        def fake_urlopen(req, timeout=None):
            return _Resp(None, lines=sse_lines)

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            chunks = list(
                AutoRouterClient(base_url="https://api.test.com").stream_chat(
                    messages=[{"role": "user", "content": "hi"}]
                )
            )
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "hello")
        self.assertEqual(chunks[1]["choices"][0]["delta"]["content"], " world")

    def test_batch_and_resource_endpoints(self):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/v1/models"):
                return _Resp({"data": [{"id": "auto"}]})
            if req.full_url.endswith("/v1/benchmarks"):
                return _Resp({"benchmarks": [{"provider": "openai"}]})
            if req.full_url.endswith("/v1/custom-providers?user_id=u1"):
                return _Resp({"data": [{"provider_id": "ollama"}]})
            return _Resp({"ok": True})

        c = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            c.enqueue_batch(messages=[{"role": "user", "content": "q"}])
            c.poll_batch("/v1/batch/poll/job/with/slash")
            models = c.list_models()
            benches = c.get_benchmarks()
            custom = c.list_custom_providers(user_id="u1")
            c.delete_custom_provider("my/prov", user_id="u1")
            c.get_cache_stats()
            c.get_capacity_pool()

        self.assertEqual(models, [{"id": "auto"}])
        self.assertEqual(benches, [{"provider": "openai"}])
        self.assertEqual(custom, [{"provider_id": "ollama"}])
        self.assertIn(("GET", "https://api.test.com/v1/batch/poll/job%2Fwith%2Fslash"), seen)
        self.assertIn(("DELETE", "https://api.test.com/v1/custom-providers/my%2Fprov?user_id=u1"), seen)


SSE_CONTENT = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n'
SSE_ERROR = b'data: {"error":{"message":"stream watchdog stopped the stream","code":"stream_watchdog","type":"server_error"}}\n'
SSE_DONE = b"data: [DONE]\n"


class StreamErrorTests(unittest.TestCase):
    """S-M1: an error the gateway sends inside the stream must raise, not look like a normal end."""

    def _stream(self, lines, headers=None, status=200):
        def fake_urlopen(req, timeout=None):
            return _StreamResp(lines, headers=headers, status=status)

        # The generator calls urlopen only when iterated, so the patch must stay active until the test is done.
        patcher = mock.patch.object(urllib.request, "urlopen", fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        client = AutoRouterClient(base_url="https://api.test.com")
        return client.stream_chat(messages=[{"role": "user", "content": "hi"}])

    def test_error_chunk_before_done_raises_after_yielding_content(self):
        gen = self._stream([SSE_CONTENT, SSE_ERROR, SSE_DONE])
        self.assertEqual(next(gen)["choices"][0]["delta"]["content"], "partial")
        with self.assertRaises(RouterClientError) as ctx:
            next(gen)
        err = ctx.exception
        self.assertEqual(err.code, "stream_watchdog")
        self.assertEqual(err.error_type, "server_error")
        self.assertIn("stream watchdog stopped the stream", str(err))
        self.assertEqual(err.status_code, 502)
        self.assertEqual(err.response_body["error"]["code"], "stream_watchdog")

    def test_error_chunk_with_integer_status_uses_it(self):
        error = b'data: {"error":{"message":"busy","status":503,"code":"upstream_overloaded"}}\n'
        with self.assertRaises(RouterClientError) as ctx:
            list(self._stream([error, SSE_DONE]))
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.code, "upstream_overloaded")

    def test_error_status_code_field_is_used_when_status_missing(self):
        cases = (
            (b'data: {"error":{"message":"x","statusCode":429}}\n', 429),
            (b'data: {"error":{"message":"x","status":"503","statusCode":503}}\n', 503),
            (b'data: {"error":{"message":"x","status":true,"statusCode":418}}\n', 418),
            (b'data: {"error":{"message":"x","status":true}}\n', 502),
        )
        for error, expected in cases:
            with self.subTest(error=error):
                with self.assertRaises(RouterClientError) as ctx:
                    list(self._stream([error, SSE_DONE]))
                self.assertEqual(ctx.exception.status_code, expected)

    def test_error_in_data_fallback_path_raises(self):
        # A non-SSE content type with data: lines takes the fallback reader; it must check errors too.
        lines = [SSE_CONTENT, SSE_ERROR]
        gen = self._stream(lines, headers={"Content-Type": "application/json"})
        self.assertEqual(next(gen)["choices"][0]["delta"]["content"], "partial")
        with self.assertRaises(RouterClientError) as ctx:
            next(gen)
        self.assertEqual(ctx.exception.code, "stream_watchdog")

    def test_missing_content_type_stream_yields_content_and_raises_on_error(self):
        # No Content-Type header: the client treats the body as SSE and must still check each chunk.
        gen = self._stream([SSE_CONTENT, SSE_ERROR, SSE_DONE], headers={})
        self.assertEqual(next(gen)["choices"][0]["delta"]["content"], "partial")
        with self.assertRaises(RouterClientError) as ctx:
            next(gen)
        self.assertEqual(ctx.exception.code, "stream_watchdog")

    def test_non_json_non_sse_body_raises(self):
        for body in (b"<html>gateway page</html>", b"", b"\xff<html>", b"<style>url(data:text/css,a)</style> No data: x"):
            with self.subTest(body=body):
                with self.assertRaises(RouterClientError) as ctx:
                    list(self._stream([body], headers={"Content-Type": "text/html"}))
                self.assertIn("not JSON (HTTP 200)", str(ctx.exception))
                expected = (200, body.decode("utf-8", errors="replace"))
                self.assertEqual((ctx.exception.status_code, ctx.exception.response_body), expected)

    def test_truncated_chunked_stream_raises(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
        # One line split across two chunks, then an unterminated last line.
        parts = (SSE_CONTENT[:20], SSE_CONTENT[20:], SSE_CONTENT.rstrip())
        body = head + b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in parts)

        def respond(raw):
            sock = mock.Mock()
            sock.makefile.return_value = io.BufferedReader(io.BytesIO(raw))
            resp = http.client.HTTPResponse(sock)
            resp.begin()
            return resp

        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", lambda req, timeout=None: respond(body + b"0\r\n\r\n")):
            self.assertEqual(len(list(client.stream_chat(messages=[]))), 2)  # clean end without [DONE]
        with mock.patch.object(urllib.request, "urlopen", lambda req, timeout=None: respond(body)):
            gen = client.stream_chat(messages=[])
            self.assertEqual(next(gen)["choices"][0]["delta"]["content"], "partial")
            with self.assertRaises(RouterClientError) as ctx:
                list(gen)
        self.assertIn("IncompleteRead", str(ctx.exception))

    def test_stream_without_read1_falls_back_to_iteration(self):
        # F-2-1-3: an iterate-only response (no read1) must still yield its SSE chunks.
        class IterOnlyResp:
            def __init__(self, lines):
                self.headers = {"Content-Type": "text/event-stream"}
                self.status = 200
                self._lines = lines

            def __iter__(self):
                return iter(self._lines)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        resp = IterOnlyResp([SSE_CONTENT, SSE_DONE])
        self.assertFalse(hasattr(resp, "read1"))
        with mock.patch.object(urllib.request, "urlopen", lambda req, timeout=None: resp):
            chunks = list(AutoRouterClient(base_url="https://api.test.com").stream_chat(messages=[]))
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "partial")

    def test_chunk_with_choices_and_error_is_not_an_error(self):
        mixed = b'data: {"choices":[{"delta":{"content":"ok"}}],"error":{"message":"x"}}\n'
        chunks = list(self._stream([mixed, SSE_DONE]))
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "ok")

    def test_normal_stream_and_usage_chunk_with_empty_choices_still_yield(self):
        usage = b'data: {"choices":[],"usage":{"total_tokens":7}}\n'
        chunks = list(self._stream([SSE_CONTENT, usage, SSE_DONE]))
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[1]["usage"]["total_tokens"], 7)

    def test_readme_streaming_line_survives_usage_chunk(self):
        # S-L9: the README loop must not raise IndexError on the final chunk with choices []
        readme_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "README.md")
        with open(readme_path, encoding="utf-8") as fh:
            line = next(ln.strip() for ln in fh if ln.strip().startswith("delta = "))
        for chunk, expected in (
            ({"choices": [], "usage": {"total_tokens": 7}}, ""),
            ({"choices": [{"delta": {"content": "hi"}}]}, "hi"),
        ):
            ns = {"chunk": chunk}
            exec(line, ns)  # noqa: S102
            self.assertEqual(ns["delta"], expected)


class RequestOptionTests(unittest.TestCase):
    """S-L7: the options JS sends on the wire, and nothing extra when callers don't pass them."""

    def _capture(self):
        """Records (body, headers) per request; streamed requests get an empty SSE stream, others a JSON answer."""
        seen = []

        def fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen.append((body, _hdrs(req)))
            if body.get("stream"):
                return _StreamResp([SSE_DONE])
            return _Resp({"choices": [{"message": {"content": "ok"}}]})

        return seen, fake_urlopen

    def test_stream_chat_defaults_send_no_new_fields(self):
        seen, fake = self._capture()
        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake):
            list(client.stream_chat(messages=[{"role": "user", "content": "hi"}]))
        body, headers = seen[0]
        for key in ("cache", "router_metadata", "self_heal"):
            self.assertNotIn(key, body)
        for name in ("x-sentiogate-metadata", "x-sentiogate-cache", "x-sentiogate-self-heal"):
            self.assertNotIn(name, headers)
        self.assertEqual(headers["accept"], "text/event-stream")

    def test_stream_chat_cache_fields(self):
        seen, fake = self._capture()
        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake):
            list(client.stream_chat(messages=[{"role": "user", "content": "hi"}], cache=False, cache_bypass=True))
            list(client.stream_chat(messages=[{"role": "user", "content": "hi"}], cache=True))
        self.assertIs(seen[0][0]["cache"], False)
        self.assertEqual(seen[0][1]["x-sentiogate-cache"], "bypass")
        self.assertIs(seen[1][0]["cache"], True)
        self.assertNotIn("x-sentiogate-cache", seen[1][1])

    def test_stream_chat_router_metadata(self):
        seen, fake = self._capture()
        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake):
            list(client.stream_chat(messages=[{"role": "user", "content": "hi"}], router_metadata=True))
        self.assertIs(seen[0][0]["router_metadata"], True)
        self.assertEqual(seen[0][1]["x-sentiogate-metadata"], "enabled")

    def test_self_heal_wire_forms(self):
        cases = [
            (True, "on", None),
            ("escalate", "escalate", None),
            (False, "off", None),
            ({"enabled": True, "escalate": True}, "escalate", {"enabled": True, "escalate": True}),
            ({"escalate": False}, "on", {"escalate": False}),
            ({"enabled": False}, None, {"enabled": False}),
        ]
        client = AutoRouterClient(base_url="https://api.test.com")
        for value, header, body_value in cases:
            seen, fake = self._capture()
            with mock.patch.object(urllib.request, "urlopen", fake):
                list(client.stream_chat(messages=[{"role": "user", "content": "hi"}], self_heal=value))
                client.chat(messages=[{"role": "user", "content": "hi"}], self_heal=value)
            (stream_body, stream_headers), (chat_body, chat_headers) = seen
            for body, headers in ((stream_body, stream_headers), (chat_body, chat_headers)):
                self.assertEqual(headers.get("x-sentiogate-self-heal"), header, repr(value))
                if body_value is None:
                    self.assertNotIn("self_heal", body, repr(value))
                else:
                    self.assertEqual(body["self_heal"], body_value, repr(value))

    def test_chat_defaults_send_no_new_fields(self):
        seen, fake = self._capture()
        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake):
            client.chat(messages=[{"role": "user", "content": "hi"}])
        body, headers = seen[0]
        self.assertNotIn("self_heal", body)
        self.assertNotIn("x-sentiogate-self-heal", headers)
        self.assertNotIn("x-sentiogate-allow-queue", headers)

    def test_chat_allow_queue_header_only(self):
        seen, fake = self._capture()
        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake):
            client.chat(messages=[{"role": "user", "content": "hi"}], allow_queue=True)
        body, headers = seen[0]
        self.assertEqual(headers["x-sentiogate-allow-queue"], "true")
        # Like the JS SDK, the option travels as a header; it is not added to the body.
        self.assertNotIn("allow_queue", body)
        self.assertNotIn("allowQueue", body)

    def test_stream_chat_allow_queue_header_only(self):
        seen, fake = self._capture()
        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake):
            list(client.stream_chat(messages=[], allow_queue=True))
            list(client.stream_chat(messages=[]))
        self.assertEqual(seen[0][1]["x-sentiogate-allow-queue"], "true")
        self.assertNotIn("allow_queue", seen[0][0])
        self.assertNotIn("x-sentiogate-allow-queue", seen[1][1])

    def test_chat_extra_body_allow_queue_still_works(self):
        seen, fake = self._capture()
        client = AutoRouterClient(base_url="https://api.test.com")
        with mock.patch.object(urllib.request, "urlopen", fake):
            client.chat(messages=[{"role": "user", "content": "hi"}], extra_body={"allowQueue": True})
        self.assertEqual(seen[0][1]["x-sentiogate-allow-queue"], "true")


class BaseUrlTests(unittest.TestCase):
    """S-L6: one trailing /v1 is stripped; the client still appends /v1/... once."""

    def test_validate_base_url_strips_one_trailing_v1(self):
        self.assertEqual(validate_base_url("https://api.sentiogate.dev/v1"), "https://api.sentiogate.dev")
        self.assertEqual(validate_base_url("https://api.sentiogate.dev/v1/"), "https://api.sentiogate.dev")
        self.assertEqual(validate_base_url("https://api.sentiogate.dev/"), "https://api.sentiogate.dev")
        self.assertEqual(validate_base_url("https://host.test/v1/v1"), "https://host.test/v1")
        self.assertEqual(validate_base_url("https://api.sentiogate.dev/V1"), "https://api.sentiogate.dev")
        self.assertEqual(validate_base_url("https://api.sentiogate.dev/V1/"), "https://api.sentiogate.dev")
        self.assertEqual(validate_base_url("https://host.test/proxy"), "https://host.test/proxy")
        self.assertEqual(validate_base_url(None), "https://api.sentiogate.dev")

    def test_chat_with_v1_base_url_calls_single_v1(self):
        urls = []

        def fake_urlopen(req, timeout=None):
            urls.append(req.full_url)
            return _Resp({"choices": [{"message": {"content": "ok"}}]})

        client = AutoRouterClient(base_url="https://api.test.com/v1")
        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            client.chat(messages=[{"role": "user", "content": "hi"}])
        self.assertEqual(urls, ["https://api.test.com/v1/chat/completions"])


class NonChatErrorTests(unittest.TestCase):
    """S-L4: non-chat methods keep status, code and Retry-After on HTTP errors."""

    def test_http_errors_keep_status_code_and_retry_after(self):
        def fake_urlopen(req, timeout=None):
            raise _http_err(
                429,
                "Too Many Requests",
                {"error": {"code": "rate_limited", "type": "rate_limit_error", "message": "slow down"}},
                headers={"Retry-After": "3"},
            )

        client = AutoRouterClient(base_url="https://api.test.com")
        calls = {
            "list_models": lambda: client.list_models(),
            "get_benchmarks": lambda: client.get_benchmarks(),
            "get_session_handoff": lambda: client.get_session_handoff("s1"),
            "compact_session": lambda: client.compact_session("s1", [{"role": "user", "content": "x"}]),
            "list_custom_providers": lambda: client.list_custom_providers(),
            "register_custom_provider": lambda: client.register_custom_provider("p", "P", "https://x.test"),
            "delete_custom_provider": lambda: client.delete_custom_provider("p"),
            "get_cache_stats": lambda: client.get_cache_stats(),
            "clear_cache": lambda: client.clear_cache(),
            "get_capacity_pool": lambda: client.get_capacity_pool(),
            "redeem_license": lambda: client.redeem_license("CODE"),
            "get_user_license(user)": lambda: client.get_user_license("u1"),
            "get_user_license(self)": lambda: client.get_user_license(None),
        }
        self.assertEqual(len(calls), 13)
        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            for name, call in calls.items():
                with self.subTest(method=name):
                    with self.assertRaises(RouterClientError) as ctx:
                        call()
                    err = ctx.exception
                    self.assertEqual(err.status_code, 429)
                    self.assertEqual(err.code, "rate_limited")
                    self.assertEqual(err.error_type, "rate_limit_error")
                    self.assertEqual(err.retry_after, 3.0)
                    self.assertIn("429", str(err))
                    self.assertIn("slow down", str(err))


class ApiSurfaceTests(unittest.TestCase):
    def test_non_json_success_keeps_status_and_body(self):
        client = AutoRouterClient(base_url="https://api.test.com")
        calls = (lambda: client.chat([]), client.list_models, client.enqueue_batch, client.get_user_license)
        with mock.patch.object(urllib.request, "urlopen", lambda req, timeout=None: _StreamResp([b"<html>"])):
            for call in calls:
                with self.assertRaises(RouterClientError) as ctx:
                    call()
                self.assertEqual((ctx.exception.status_code, ctx.exception.response_body), (200, "<html>"))

    def test_version_is_exported_in_all(self):
        self.assertIn("VERSION", sentiogate.__all__)
        for name in sentiogate.__all__:
            self.assertTrue(hasattr(sentiogate, name), f"missing exported symbol {name}")
        self.assertEqual(sentiogate.VERSION, VERSION)

    def test_redeem_license_defaults_to_default_user(self):
        bodies = []

        def fake_urlopen(req, timeout=None):
            bodies.append(json.loads(req.data.decode("utf-8")))
            return _Resp({"ok": True})

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            AutoRouterClient(base_url="https://api.test.com").redeem_license("CODE")
        self.assertEqual(bodies[0], {"code": "CODE", "user_id": "default_user"})


if __name__ == "__main__":
    unittest.main()
