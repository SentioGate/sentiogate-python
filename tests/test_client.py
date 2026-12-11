"""Stdlib-only unit tests: python -m unittest discover -s tests"""

import io
import json
import unittest
import urllib.error
import urllib.request
from unittest import mock

import sentiogate
from sentiogate import AutoRouterClient, RouterClientError, VERSION, parse_retry_after


class _Resp:
    def __init__(self, body, lines=None):
        self._body = json.dumps(body).encode("utf-8") if body is not None else b""
        self._lines = lines or []

    def read(self):
        return self._body

    def __iter__(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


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
        self.assertEqual(parse_retry_after("-2"), 0.0)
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

        with mock.patch.object(urllib.request, "urlopen", fail_quota):
            with self.assertRaises(RouterClientError) as ctx:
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


if __name__ == "__main__":
    unittest.main()
