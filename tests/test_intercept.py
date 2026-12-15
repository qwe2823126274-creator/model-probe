import json
import time

import httpx
import pytest
import requests

import model_probe
from model_probe import _catalog, _intercept

OPENAI_KEY = "sk-test-openai-secret"
PROMPT = "secret prompt - must never be stored"


class Collect:
    """A sink that just remembers what the interceptor tells it."""

    def __init__(self):
        self.rows, self.signals = [], []

    def record(self, key, site, status, err_code, err_msg, sid):
        self.rows.append({"protocol": key[0], "host": key[1], "key_fp": key[2], "model": key[3],
                          "capabilities": list(key[4]), "call_site": site, "status": status,
                          "error_code": err_code, "error": err_msg, "sid": sid})

    def signal(self, sid, model):
        self.signals.append((sid, model))

    def models(self):
        return [r["model"] for r in self.rows]


@pytest.fixture
def sink():
    s = Collect()
    _intercept.install(s)
    yield s
    _intercept.uninstall()
    _catalog._sources.clear()


def ok_handler(request):
    return httpx.Response(200, json={"id": "x", "choices": []})


def chat(client, **extra):
    return client.post(
        "https://api.example.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {OPENAI_KEY}"},
        json={"model": "gpt-5.4-mini", "messages": [{"role": "user", "content": PROMPT}], **extra},
    )


def test_openai_compatible_recorded_without_key_or_prompt(sink):
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        chat(c)
        chat(c)
    assert len(sink.rows) == 2
    r = sink.rows[0]
    assert (r["protocol"], r["host"], r["model"], r["status"]) == ("openai", "api.example.com", "gpt-5.4-mini", 200)
    assert len(r["key_fp"]) == 16
    assert r["call_site"] == "test_intercept:chat"
    assert r["sid"] == ("openai", "api.example.com", r["key_fp"])
    raw = json.dumps(sink.rows)
    assert OPENAI_KEY not in raw and PROMPT not in raw


def test_anthropic_and_gemini(sink):
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        c.post("https://api.anthropic.com/v1/messages", headers={"x-api-key": "a"},
               json={"model": "claude-sonnet-5-5", "messages": [],
                     "tools": [{"type": "web_search_20250305", "name": "web_search"}]})
        c.post("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent?key=g",
               json={"contents": [{"parts": [{"inline_data": {"mime_type": "image/png", "data": "AAA"}}]}],
                     "generationConfig": {"responseMimeType": "application/json"}})
    got = {r["model"]: r for r in sink.rows}
    assert got["claude-sonnet-5-5"]["protocol"] == "anthropic"
    assert got["claude-sonnet-5-5"]["capabilities"] == ["web_search"]
    g = got["gemini-3.8-flash"]
    assert g["protocol"] == "gemini" and g["capabilities"] == ["images", "json_schema"] and g["key_fp"]


def test_tasks_path_is_not_a_model_call(sink):
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        c.post("https://agents.example.com/v1/tasks", json={"engine": "e", "model": "m"})
    assert sink.rows == []


@pytest.mark.parametrize("extra,caps", [
    ({}, []),
    ({"response_format": {"type": "json_schema", "json_schema": {}}}, ["json_schema"]),
    ({"web_search_options": {}}, ["web_search"]),
    ({"tools": [{"type": "function", "function": {"name": "web_search"}}]}, []),  # your own search function
    ({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:"}}]}]}, ["images"]),
])
def test_capabilities(sink, extra, caps):
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        chat(c, **extra)
    assert sink.rows[0]["capabilities"] == caps


def test_responses_api_json_schema():
    assert _intercept.capabilities({"text": {"format": {"type": "json_schema"}}}) == ("json_schema",)


def test_embeddings_marked():
    key = _intercept.parse_request("POST", "h", "/v1/embeddings", "", {}, b'{"model": "e"}')
    assert key[4] == ("embeddings",)


def test_non_model_requests_ignored(sink):
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        c.get("https://api.example.com/v1/models")
        c.post("https://example.com/upload", content=b"not json")
    assert sink.rows == []


def test_error_status_message_and_signal(sink):
    def notfound(request):
        return httpx.Response(404, json={"error": {"message": "The model `x` does not exist",
                                                   "type": "invalid_request_error", "code": "model_not_found"}})

    with httpx.Client(transport=httpx.MockTransport(notfound)) as c:
        chat(c)
    [r] = sink.rows
    assert (r["status"], r["error_code"]) == (404, "model_not_found") and "does not exist" in r["error"]
    assert sink.signals == [(r["sid"], "gpt-5.4-mini")]


def test_success_and_rate_limit_are_not_signals(sink):
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(429, json={"error": {"code": "rate_limit"}}))) as c:
        chat(c)
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        chat(c)
    assert sink.signals == []


def test_error_codes_per_provider():
    assert _intercept.error_info(b'{"type":"error","error":{"type":"not_found_error","message":"m"}}') == ("not_found_error", "m")
    assert _intercept.error_info(b'[{"error":{"code":404,"message":"is not found","status":"NOT_FOUND"}}]') == ("NOT_FOUND", "is not found")
    assert _intercept.error_info(b"<html>bad gateway</html>") == ("", "<html>bad gateway</html>")


def test_exception_recorded_and_reraised(sink):
    def boom(request):
        raise httpx.ConnectError("down")

    with httpx.Client(transport=httpx.MockTransport(boom)) as c, pytest.raises(httpx.ConnectError):
        chat(c)
    [r] = sink.rows
    assert (r["status"], r["error_code"]) == (0, "ConnectError")


async def test_async_client(sink):
    async def handler(request):
        return httpx.Response(200, json={})

    async def biz():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await c.post("https://router.example.com/v1/chat/completions", json={"model": "openai/gpt-6"})

    await biz()
    [r] = sink.rows
    assert (r["host"], r["model"], r["call_site"]) == ("router.example.com", "openai/gpt-6",
                                                       "test_intercept:test_async_client.<locals>.biz")


def test_requests_session_and_purpose(sink):
    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kw):
            r = requests.Response()
            r.status_code, r._content, r.url = 200, b"{}", request.url
            return r

        def close(self):
            pass

    s = requests.Session()
    s.mount("https://", Adapter())
    with model_probe.purpose("nightly-digest"):
        s.post("https://api.openai.com/v1/responses", json={"model": "gpt-6", "input": "hi"},
               headers={"Authorization": "Bearer k"})
    [r] = sink.rows
    assert (r["model"], r["call_site"], r["protocol"]) == ("gpt-6", "nightly-digest", "openai")


def test_internal_error_fails_open(sink, monkeypatch):
    monkeypatch.setattr(_intercept, "parse_request", lambda *a: 1 / 0)
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        assert chat(c).status_code == 200


def test_sink_failure_does_not_raise(sink, monkeypatch):
    monkeypatch.setattr(sink, "record", lambda *a: 1 / 0)
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
        assert chat(c).status_code == 200


def test_install_twice_does_not_double_wrap():
    _intercept.install(Collect())
    once = httpx.Client.send
    _intercept.install(Collect())
    assert httpx.Client.send is once
    _intercept.uninstall()
    assert not hasattr(httpx.Client.send, "__model_probe_orig__")


def test_key_fingerprint_off():
    s = Collect()
    _intercept.install(s, key_fingerprint=False)
    try:
        with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
            chat(c)
        assert s.rows[0]["key_fp"] == ""
    finally:
        _intercept.uninstall()


def test_overhead_under_1ms():
    body = {"model": "gpt-5.4-mini", "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": "x" * 2000} for _ in range(20)]}
    n = 2000

    def run():
        with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
            t = time.perf_counter()
            for _ in range(n):
                c.post("https://api.example.com/v1/chat/completions", json=body)
            return time.perf_counter() - t

    base = min(run() for _ in range(3))
    _intercept.install(Collect())
    try:
        wrapped = min(run() for _ in range(3))
    finally:
        _intercept.uninstall()
    per_call_ms = (wrapped - base) / n * 1000
    assert per_call_ms < 1.0, per_call_ms


async def test_httpx2_clients(sink):
    """Newer OpenAI SDKs default to httpx2 (a fork of httpx); without patching it their calls are invisible."""
    import httpx2

    with httpx2.Client(transport=httpx2.MockTransport(lambda r: httpx2.Response(200, json={}))) as c:
        c.post("https://router.example.com/v1/chat/completions", json={"model": "m-sync"})

    async def handler(request):
        return httpx2.Response(200, json={})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as c:
        await c.post("https://router.example.com/v1/chat/completions", json={"model": "m-async"})
    assert sorted(sink.models()) == ["m-async", "m-sync"]


def test_key_in_exception_message_not_recorded(sink):
    """requests/urllib3 connection errors quote the full URL, Gemini's ?key= included."""
    def boom(request):
        raise httpx.ConnectError(f"Max retries exceeded with url: {request.url} (Caused by timeout)")

    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-x:generateContent?key=AIzaSECRETKEY123"
    with httpx.Client(transport=httpx.MockTransport(boom)) as c, pytest.raises(httpx.ConnectError):
        c.post(url, json={})
    assert sink.rows and "AIzaSECRETKEY123" not in json.dumps(sink.rows)


def test_key_echoed_in_error_body_not_recorded():
    _, msg = _intercept.error_info(
        b'{"error":{"message":"bad url https://h/v1/x?key=AIzaSECRET&alt=sse with Bearer sk-abcdefghijkl"}}')
    assert "AIzaSECRET" not in msg and "sk-abcdefghijkl" not in msg and "bad url" in msg


def test_fingerprint_off_still_tells_keys_apart_in_memory():
    s = Collect()
    _intercept.install(s, key_fingerprint=False)
    try:
        with httpx.Client(transport=httpx.MockTransport(ok_handler)) as c:
            for k in ("A", "B"):
                c.post("https://api.example.com/v1/chat/completions", headers={"Authorization": f"Bearer {k}"},
                       json={"model": "m"})
        sid = s.rows[0]["sid"]
        assert sid[2] == "" and len(_catalog._sources[sid].keys) == 2
    finally:
        _intercept.uninstall()
        _catalog._sources.clear()
