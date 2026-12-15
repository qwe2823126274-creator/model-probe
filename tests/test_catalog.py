import json
from urllib.parse import parse_qs, urlsplit

import pytest

from model_probe import _catalog


class FakeResp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self):
        return self._body if isinstance(self._body, bytes) else json.dumps(self._body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_for(routes, seen=None):
    """routes: {(path, frozenset(query items)) or path: (status, body)}, matched on path + query."""

    def opener(req, timeout=None):
        u = urlsplit(req.full_url)
        if seen is not None:
            seen.append((req.full_url, dict(req.header_items())))
        q = frozenset((k, v[0]) for k, v in parse_qs(u.query).items())
        hit = routes.get((u.path, q), routes.get(u.path))
        if hit is None:
            raise AssertionError(f"unexpected URL {req.full_url}")
        if isinstance(hit, Exception):
            raise hit
        return FakeResp(*hit)

    return opener


@pytest.fixture(autouse=True)
def clean_sources():
    _catalog._sources.clear()
    yield
    _catalog._sources.clear()


def test_openai_source_and_parse():
    sid = _catalog.remember("openai", "https://router.example.com/v1/chat/completions",
                            {"authorization": "Bearer k"}, "fp")
    assert sid == ("openai", "router.example.com", "fp")
    assert _catalog._sources[sid].list_url == "https://router.example.com/v1/models"
    seen = []
    cat = _catalog.fetch(sid,
                         opener=opener_for({"/v1/models": (200, {"data": [{"id": "a/b"}]})}, seen))
    assert cat["models"] == ["a/b"] and cat["complete"] is True
    assert seen[0][1].get("Authorization") == "Bearer k"


def test_anthropic_paging():
    sid = _catalog.remember("anthropic", "https://api.anthropic.com/v1/messages",
                            {"x-api-key": "a", "anthropic-version": "2023-06-01"}, "fp")
    seen = []
    routes = {
        ("/v1/models", frozenset({("limit", "1000")})): (200, {"data": [{"id": "c1"}], "has_more": True, "last_id": "c1"}),
        ("/v1/models", frozenset({("limit", "1000"), ("after_id", "c1")})): (200, {"data": [{"id": "c2"}], "has_more": False}),
    }
    cat = _catalog.fetch(sid, opener=opener_for(routes, seen))
    assert cat["models"] == ["c1", "c2"] and cat["complete"] is True
    hdrs = {k.lower(): v for k, v in seen[0][1].items()}
    assert hdrs["x-api-key"] == "a" and hdrs["anthropic-version"] == "2023-06-01"


def test_gemini_key_in_query_and_paging():
    sid = _catalog.remember(
        "gemini", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent?key=g",
        {}, "fp")
    assert _catalog._sources[sid].list_url == "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000&key=g"
    routes = {
        ("/v1beta/models", frozenset({("pageSize", "1000"), ("key", "g")})): (
            200, {"models": [{"name": "models/gemini-3.8-flash"}], "nextPageToken": "p2"}),
        ("/v1beta/models", frozenset({("pageSize", "1000"), ("key", "g"), ("pageToken", "p2")})): (
            200, {"models": [{"name": "models/gemini-4"}]}),
    }
    cat = _catalog.fetch(sid, opener=opener_for(routes))
    assert cat["models"] == ["gemini-3.8-flash", "gemini-4"] and cat["complete"] is True


@pytest.mark.parametrize("hit", [
    (500, {"error": "x"}),
    (200, b"not json"),
    (200, {"data": []}),
    RuntimeError("boom"),
])
def test_incomplete_cases(hit):
    sid = _catalog.remember("openai", "https://h.example/v1/chat/completions", {}, "fp")
    cat = _catalog.fetch(sid, opener=opener_for({"/v1/models": hit}))
    assert cat["complete"] is False and cat["models"] == [] and cat["error"]


def test_truncate_over_5000():
    sid = _catalog.remember("openai", "https://h.example/v1/chat/completions", {}, "fp")
    big = {"data": [{"id": f"m{i}"} for i in range(5001)]}
    cat = _catalog.fetch(sid, opener=opener_for({"/v1/models": (200, big)}))
    assert cat["complete"] is False and cat["models"] == []


def test_unknown_source_is_incomplete():
    cat = _catalog.fetch(("openai", "gone", ""))
    assert cat["complete"] is False


@pytest.mark.parametrize("status,code,msg", [
    (404, "", ""),
    (400, "model_not_found", ""),
    (400, "", "The model `x` does not exist or invalid model"),
    (404, "not_found_error", ""),
    (400, "", "models/x is not found for API version v1beta"),
])
def test_signal_positives(status, code, msg):
    assert _catalog.is_delist_signal(status, code, msg)


@pytest.mark.parametrize("status,code,msg", [
    (429, "rate_limit", ""),
    (500, "", ""),
    (503, "", "upstream down"),
    (402, "insufficient_quota", ""),
    (200, "", ""),
])
def test_signal_negatives(status, code, msg):
    assert not _catalog.is_delist_signal(status, code, msg)


def test_source_table_bounded():
    for i in range(201):
        _catalog.remember("openai", f"https://h{i}.example/v1/chat/completions", {}, "fp")
    assert len(_catalog._sources) == 200
    assert ("openai", "h0.example", "fp") not in _catalog._sources


def test_recent_sources():
    sid = _catalog.remember("openai", "https://h.example/v1/chat/completions", {}, "fp")
    assert _catalog.recent_sources(7200) == [sid]
    _catalog._sources[sid].last_used -= 10_000
    assert _catalog.recent_sources(7200) == []


def test_redirect_not_followed():
    """Don't follow a 302 to another host: urllib would carry the Authorization header along."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits = []

    class Other(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data": [{"id": "m"}]}')

        def log_message(self, *a):
            pass

    other = HTTPServer(("127.0.0.1", 0), Other)

    class Redir(Other):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other.server_port}/v1/models")
            self.end_headers()

    first = HTTPServer(("127.0.0.1", 0), Redir)
    for s in (other, first):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        sid = _catalog.remember("openai", f"http://127.0.0.1:{first.server_port}/v1/chat/completions",
                                {"authorization": "Bearer secret"}, "fp")
        cat = _catalog.fetch(sid, timeout=5)
    finally:
        first.shutdown()
        other.shutdown()
    assert cat["complete"] is False and hits == []


def test_two_paths_same_source_incomplete():
    """Same host + key on two paths (a gateway routing by path): one list can't vouch for the other."""
    a = _catalog.remember("openai", "https://gw.example/a/v1/chat/completions", {}, "fp")
    b = _catalog.remember("openai", "https://gw.example/b/v1/chat/completions", {}, "fp")
    assert a == b
    cat = _catalog.fetch(a,
                         opener=opener_for({"/b/v1/models": (200, {"data": [{"id": "m"}]})}))
    assert cat["complete"] is False and "model-list URLs" in cat["error"]


def test_openai_paged_list_incomplete():
    sid = _catalog.remember("openai", "https://h.example/v1/chat/completions", {}, "fp")
    cat = _catalog.fetch(sid, opener=opener_for(
        {"/v1/models": (200, {"data": [{"id": "m"}], "has_more": True})}))
    assert cat["complete"] is False


def test_overlong_ids_dropped():
    """Ids over 200 chars are dropped, not stored."""
    sid = _catalog.remember("openai", "https://h.example/v1/chat/completions", {}, "fp")
    cat = _catalog.fetch(sid, opener=opener_for(
        {"/v1/models": (200, {"data": [{"id": "m"}, {"id": "x" * 201}]})}))
    assert cat["models"] == ["m"] and cat["complete"] is True


def test_gateway_503_wording_is_not_a_signal():
    """An outage message that happens to mention "model" must not trigger a catalog check."""
    assert not _catalog.is_delist_signal(503, "", "no healthy account supports this model")


def test_anthropic_has_more_without_cursor_incomplete():
    sid = _catalog.remember("anthropic", "https://gw.example/v1/messages", {"x-api-key": "a"}, "fp")
    cat = _catalog.fetch(sid, opener=opener_for({"/v1/models": (200, {"data": [{"id": "c1"}], "has_more": True})}))
    assert cat["complete"] is False


def test_list_url_reported_without_key():
    sid = _catalog.remember(
        "gemini", "https://generativelanguage.googleapis.com/v1beta/models/g:generateContent?key=SECRET", {}, "fp")
    cat = _catalog.fetch(sid, opener=opener_for({"/v1beta/models": (200, {"models": [{"name": "models/g"}]})}))
    assert cat["list_url"] == "https://generativelanguage.googleapis.com/v1beta/models"


def test_several_keys_same_source_incomplete():
    """With fingerprints off every key looks the same; two keys can see different lists, so don't judge."""
    url = "https://h.example/v1/chat/completions"
    a = _catalog.remember("openai", url, {"authorization": "Bearer A"}, "", "fpA")
    b = _catalog.remember("openai", url, {"authorization": "Bearer B"}, "", "fpB")
    assert a == b
    cat = _catalog.fetch(a, opener=opener_for({"/v1/models": (200, {"data": [{"id": "m"}]})}))
    assert cat["complete"] is False and "keys" in cat["error"]
