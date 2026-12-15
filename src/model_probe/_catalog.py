"""Provider model lists: remember how to fetch them (URL + auth headers, in process memory only),
fetch and parse them, and recognise "this model does not exist" errors.

Keys never leave the process: auth headers live only in ``_sources``; nothing but model ids is stored.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, urlsplit

SourceId = tuple[str, str, str]  # protocol, host, key_fp

MAX_SOURCES = 200
MAX_MODELS = 5000
MAX_PAGES = 20
MAX_ID = 200

_OPENAI_SUFFIXES = ("/chat/completions", "/responses", "/completions", "/embeddings")
_SIGNAL_TOKENS = ("model_not_found", "model not found", "invalid model", "not_found_error", "is not found")


@dataclass
class Source:
    list_url: str
    headers: dict[str, str]
    last_used: float
    list_urls: set[str] = field(default_factory=set)  # every list URL seen for this source; more than one = can't judge
    keys: set[str] = field(default_factory=set)  # in-memory key fingerprints; more than one = can't judge


_sources: dict[SourceId, Source] = {}
_lock = threading.Lock()


def _reset_lock_in_child() -> None:
    global _lock
    _lock = threading.Lock()  # a fork while another thread held it would leave it locked forever


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_lock_in_child)


def _hget(headers, name: str) -> str:
    try:
        return headers.get(name) or headers.get(name.title()) or ""
    except Exception:
        return ""


def _derive(protocol: str, url: str, headers) -> tuple[str, dict[str, str]] | None:
    """(model list URL, auth headers) for a call, or None if it can't be worked out."""
    u = urlsplit(url)
    origin, path = f"{u.scheme}://{u.netloc}", u.path
    auth = {"Authorization": a} if (a := _hget(headers, "authorization")) else {}
    if protocol == "openai":
        suffix = next((s for s in _OPENAI_SUFFIXES if path.endswith(s)), None)
        if suffix is None:
            return None
        return f"{origin}{path[: -len(suffix)]}/models", auth
    if protocol == "anthropic":
        h = dict(auth)
        if k := _hget(headers, "x-api-key"):
            h["x-api-key"] = k
        h["anthropic-version"] = _hget(headers, "anthropic-version") or "2023-06-01"
        return f"{origin}{path[: -len('/v1/messages')]}/v1/models?limit=1000", h
    if protocol == "gemini":
        base = path[: path.find("/models/")]
        h = {"x-goog-api-key": k} if (k := _hget(headers, "x-goog-api-key")) else {}
        key = (parse_qs(u.query).get("key") or [""])[0]
        return f"{origin}{base}/models?pageSize=1000" + (f"&key={quote(key)}" if key else ""), h
    return None


def remember(protocol: str, url: str, headers, key_fp: str, raw_fp: str | None = None) -> SourceId | None:
    """Register the model-list source for this call; keep only the latest auth headers per source.

    ``raw_fp`` tells keys apart even when ``key_fp`` is blank (fingerprints turned off).
    """
    d = _derive(protocol, url, headers)
    if d is None:
        return None
    list_url, hdrs = d
    sid = (protocol, urlsplit(url).hostname or "", key_fp)
    now = time.monotonic()
    with _lock:
        if sid not in _sources and len(_sources) >= MAX_SOURCES:
            del _sources[min(_sources, key=lambda s: _sources[s].last_used)]
        old = _sources.get(sid)
        urls, keys = (old.list_urls, old.keys) if old else (set(), set())
        _sources[sid] = Source(list_url, hdrs, now, urls | {list_url}, keys | {key_fp if raw_fp is None else raw_fp})
    return sid


def recent_sources(within_s: float) -> list[SourceId]:
    now = time.monotonic()
    with _lock:
        return [sid for sid, s in _sources.items() if now - s.last_used <= within_s]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None  # following a redirect could send the auth header to another host; treat 3xx as a failure


_open = urllib.request.build_opener(_NoRedirect).open


def _get_json(opener, url: str, headers: dict, timeout: float):
    req = urllib.request.Request(url, headers=headers, method="GET")
    with opener(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if status != 200:
            raise ValueError(f"HTTP {status}")
        return json.loads(resp.read())


def _page(protocol: str, data: dict) -> tuple[list[str], str | None]:
    """Model ids on one page, and the query string for the next page (None if there is none)."""
    if protocol == "openai":
        if data.get("has_more") or data.get("next_page") or data.get("nextPageToken"):
            raise ValueError("model list is paginated; only got the first page")
        return [str(m["id"]) for m in data.get("data") or [] if m.get("id")], None
    if protocol == "anthropic":
        ids = [str(m["id"]) for m in data.get("data") or [] if m.get("id")]
        if data.get("has_more") and not data.get("last_id"):
            raise ValueError("list says there is more but gives no cursor")
        nxt = data.get("last_id") if data.get("has_more") else None
        return ids, (f"after_id={quote(str(nxt))}" if nxt else None)
    if protocol == "gemini":
        ids = [str(m["name"]).removeprefix("models/") for m in data.get("models") or [] if m.get("name")]
        tok = data.get("nextPageToken")
        return ids, (f"pageToken={quote(str(tok))}" if tok else None)
    raise ValueError(f"unknown protocol {protocol}")


def fetch(sid: SourceId, *, timeout: float = 15.0, opener=None) -> dict:
    """Fetch one model list. Never raises: anything short of a full list gives complete=False and no models."""
    out = {"complete": False, "models": [], "error": "", "list_url": ""}
    opener = opener or _open
    try:
        with _lock:
            src = _sources.get(sid)
        if src is None:
            raise ValueError("this source was never seen in this process")
        out["list_url"] = src.list_url.split("?", 1)[0]  # no query: Gemini keys live there
        if len(src.list_urls) > 1:
            raise ValueError("several model-list URLs for one source (gateway routing by path?); can't judge")
        if len(src.keys) > 1:
            raise ValueError("several API keys share this source (key_fingerprint=False?); can't judge")
        ids: list[str] = []
        url = src.list_url
        for _ in range(MAX_PAGES):
            page, nxt = _page(sid[0], _get_json(opener, url, src.headers, timeout))
            ids += page
            if nxt is None:
                break
            url = f"{src.list_url}&{nxt}"
        else:
            raise ValueError(f"more than {MAX_PAGES} pages")
        ids = [i for i in dict.fromkeys(ids) if len(i) <= MAX_ID]
        if not ids:
            raise ValueError("empty model list")
        if len(ids) > MAX_MODELS:
            raise ValueError(f"more than {MAX_MODELS} models; a truncated list can't prove a model is gone")
        out.update(complete=True, models=ids)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def is_delist_signal(status: int, code: str, message: str) -> bool:
    """Only the ways providers say "this model does not exist"; quota, rate limits and outages don't count."""
    blob = f"{code} {message}".lower()
    return status == 404 or any(t in blob for t in _SIGNAL_TOKENS)
