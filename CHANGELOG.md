# Changelog: sentiogate-python

> Renamed from `ai-auto-router-client`.

## 1.4.1 (2026-12-17)

Changed:
- Code style and import cleanup to satisfy `ruff` lint checks across `sentiogate/` and `tests/` (no runtime behavior changes).

## 1.4.0 (2026-12-13)

Fixed:
- `stream_chat()` raises `RouterClientError` for an error the gateway sends inside the stream
  (`data: {"error": {...}}`, for example a watchdog stop). It used to yield the error as a chunk, so a truncated
  answer looked like a normal end. The error carries `code`, `error_type`, the message and `status_code`
  (the error's integer `status`, else 502).
- Non-chat methods (`list_models()` through `get_user_license()`) keep `status_code`, `code`, `error_type` and
  `retry_after` on HTTP errors, as `chat()` already did.
- `validate_base_url()` strips one trailing `/v1`, so `base_url="https://api.sentiogate.dev/v1"` no longer calls
  `/v1/v1/...`.
- `parse_retry_after()` accepts only digits with an optional fraction as delta-seconds, as the JS SDK does. Signs,
  exponents and `nan`/`inf` are no longer treated as seconds (`"-2"` returns `None`, was `0.0`).
- `stream_chat()` raises `RouterClientError` for a cut-off chunked stream or a 2xx body that is neither JSON nor SSE.
- A non-JSON 2xx answer to a non-streaming method raises with `status_code` and `response_body` set.
- `stream_chat()` takes `allow_queue`, as `chat()` does.
- README streaming example no longer raises `IndexError` on the final usage chunk (`choices: []`).
- Docstrings no longer call outcomes and session compaction no-ops.

Added:
- `chat()` takes `self_heal` (`True`, `False`, `"escalate"` or a dict) and `allow_queue`.
- `stream_chat()` takes `cache`, `cache_bypass`, `router_metadata` and `self_heal`, matching `chat()` and the JS
  SDK. Each is sent only when set, so existing calls send the same request as before.
- `VERSION` is listed in `sentiogate.__all__`.

Changed:
- `redeem_license()` defaults `user_id` to `"default_user"` (was `"local"`), as the JS SDK does.
- Removed unreachable `202` handling in `chat()` and `enqueue_batch()`. urllib raises `HTTPError` only for
  non-2xx responses, so a 202 is returned by the normal path.
- CI tests Python 3.8 and 3.9 as well (on `ubuntu-22.04`). The publish job runs only for `v*` tags, not for a
  manual run.

## 1.3.5 (2026-12-11)

Fixed:
- Omit `cache` from `chat()` request payloads unless explicitly provided by the caller.

## 1.3.0 (2026-11-03)

Breaking:
- Removed `get_cluster_health()` and `broadcast_cluster_breaker()`. Cluster coordination is not part of the hosted
  gateway (these always answered `accepted: false`).
- Removed `get_edge_status()` and `verify_turnstile()`. They served the SentioGate web app's sign-in page, not API users.
- Removed `evaluate_decision()`, `get_evaluations()` and `fork_evaluation()` (internal tooling; the hosted gateway
  stored nothing).
- `clear_cache()` no longer takes `user_id`; it always flushes the signed-in account's own cache (the server already
  ignored the parameter).

Changed:
- `User-Agent` is now `sentiogate-python/<version> (<OS>)`. Override with `user_agent=` as before.
- Docs: Quickstart now uses the real `chat()` / `stream_chat()` methods, `model="auto"` and `route_preference`
  (the `auto:fastest` / `auto:cost-efficient` aliases shown before never existed). Removed unverified claims.

## 1.2.1

Changed:
- Honest `User-Agent` with the real version and OS. 1.2.0 sent a fixed `Platform=Darwin` string whatever the OS.

## 1.2.0 (2026-10-20)

Fixed:
- **Requests to https://api.sentiogate.dev were refused (HTTP 403)** because urllib's default
  `User-Agent: Python-urllib/3.x` is refused by the gateway's bot check. The client now sends its own
  `User-Agent` (override with `user_agent=`).
- `__version__` reported 1.0.0; it now matches the package version.
- `stream_chat` errors now parse the JSON body (was a raw string) and carry the code / Retry-After.
- `enqueue_batch` / `poll_batch` errors now include `status_code` and `code`.

Changed:
- Default `timeout` raised from 30 s to 130 s (`DEFAULT_TIMEOUT`), so long-running requests no longer time out
  on the client.
- Apache-2.0 `LICENSE` now ships in the sdist and wheel.

Added (backwards compatible):
- `RouterClientError.code`, `.error_type`, `.retry_after` and `.retryable`.
- Opt-in retries: `AutoRouterClient(max_retries=..., max_retry_wait=60.0)`. Default `max_retries=0`
  (unchanged behaviour). Only transient 429s with a Retry-After are retried, after at least 1 s, never longer
  than `max_retry_wait`.
- `parse_retry_after`, `VERSION`, `USER_AGENT`, `RETRYABLE_CODES` exports.

Docs: free community pool (BYOK exclusivity, Retry-After behaviour).

## 1.1.0

- Batch helpers (`enqueue_batch`, `poll_batch`); default base URL `https://api.sentiogate.dev`.
