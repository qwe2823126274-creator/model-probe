"""Patch the public ``send`` methods of httpx / requests to see which provider and model each LLM call uses.

The request is never modified. Exceptions from the app's own call are re-raised untouched; any error inside
model-probe itself is swallowed and the original request goes through.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import sysconfig
from contextvars import ContextVar
from urllib.parse import parse_qs, urlsplit

from . import _catalog

log = logging.getLogger("model_probe")

purpose_var: ContextVar[str | None] = ContextVar("model_probe_purpose", default=None)

_sink = None  # set by install(); None means "not watching"
_key_fingerprint = True

_OPENAI_SUFFIXES = ("/chat/completions", "/responses", "/completions", "/embeddings")
_GEMINI = re.compile(r"/models/([^/:]+):(?:generateContent|streamGenerateContent)$")
_SEARCH_TOOL_KEYS = ("google_search", "googleSearch", "google_search_retrieval", "googleSearchRetrieval")
_IMAGE_TYPES = {"image_url", "input_image", "image"}
_JSON_SCHEMA_KEYS = ("responseSchema", "response_schema", "responseJsonSchema", "response_json_schema")


# ---------- recognising a model call ----------

def classify(method: str, host: str, path: str) -> str | None:
    """Protocol from the URL; None for anything that is not a model call (its body is never parsed)."""
    if method != "POST":
        return None
    if path.endswith("/v1/messages"):
        return "anthropic"
    if path.endswith(_OPENAI_SUFFIXES):
        return "openai"
    if _GEMINI.search(path):
        return "gemini"
    return None


def key_fp(headers, query: str) -> str:
    """First 8 bytes of the key's SHA-256 (what gets stored; empty with key_fingerprint=False)."""
    return _raw_fp(headers, query) if _key_fingerprint else ""


def _raw_fp(headers, query: str) -> str:
    """The same fingerprint regardless of the setting: kept in memory only, to tell keys apart."""
    key = headers.get("authorization") or headers.get("x-api-key") or headers.get("x-goog-api-key")
    if not key and query:
        key = (parse_qs(query).get("key") or [""])[0]
    if not key:
        return ""
    if key[:7].lower() == "bearer ":
        key = key[7:]
    return hashlib.sha256(key.strip().encode()).hexdigest()[:16]


def _has_image(node, depth: int = 0) -> bool:
    if depth > 8:
        return False
    if isinstance(node, list):
        return any(_has_image(x, depth + 1) for x in node)
    if isinstance(node, dict):
        if node.get("type") in _IMAGE_TYPES:
            return True
        for k in ("inline_data", "inlineData", "file_data", "fileData"):
            d = node.get(k)
            if isinstance(d, dict) and str(d.get("mime_type") or d.get("mimeType") or "").startswith("image/"):
                return True
        return any(_has_image(v, depth + 1) for v in node.values() if isinstance(v, (list, dict)))
    return False


def capabilities(body: dict) -> tuple[str, ...]:
    """What the call relies on (web search, structured output, images): a replacement model needs the same."""
    caps = set()
    if "web_search_options" in body:
        caps.add("web_search")
    for t in body.get("tools") or ():
        if isinstance(t, dict) and (
            str(t.get("type", "")).startswith("web_search") or any(k in t for k in _SEARCH_TOOL_KEYS)
        ):
            caps.add("web_search")
    rf = body.get("response_format")
    if isinstance(rf, dict) and rf.get("type") in ("json_schema", "json_object"):
        caps.add("json_schema")
    text = body.get("text")
    if isinstance(text, dict) and isinstance(text.get("format"), dict) and text["format"].get("type") == "json_schema":
        caps.add("json_schema")
    gc = body.get("generationConfig") or body.get("generation_config")
    if isinstance(gc, dict) and (
        (gc.get("responseMimeType") or gc.get("response_mime_type")) == "application/json"
        or any(k in gc for k in _JSON_SCHEMA_KEYS)
    ):
        caps.add("json_schema")
    oc = body.get("output_config")
    if "output_format" in body or (isinstance(oc, dict) and "format" in oc):
        caps.add("json_schema")
    if _has_image(body.get("messages") or body.get("input") or body.get("contents")):
        caps.add("images")
    return tuple(sorted(caps))


def parse_request(method: str, host: str, path: str, query: str, headers, body) -> tuple | None:
    """Record key (protocol, host, key_fp, model, capabilities); None if this is not a model call."""
    protocol = classify(method, host, path)
    if protocol is None:
        return None
    try:
        data = json.loads(body) if body else {}
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    model = _GEMINI.search(path).group(1) if protocol == "gemini" else data.get("model")
    if not isinstance(model, str) or not model:
        return None
    caps = capabilities(data)
    if path.endswith("/embeddings"):  # switching embedding models invalidates stored vectors
        caps = tuple(sorted({*caps, "embeddings"}))
    return (protocol, host, key_fp(headers, query), model[:200], caps)


# ---------- call site ----------

_LIB_DIRS = tuple({p for k in ("stdlib", "platstdlib", "purelib", "platlib") if (p := sysconfig.get_paths().get(k))})
_OWN_DIR = os.path.dirname(os.path.abspath(__file__))
_skip_cache: dict[str, bool] = {}


def call_site() -> str:
    """The first stack frame outside the stdlib, installed packages (SDKs) and model-probe, as ``module:function``."""
    name = purpose_var.get()
    if name:
        return name[:200]
    f = sys._getframe(1)
    while f is not None:
        fn = f.f_code.co_filename
        skip = _skip_cache.get(fn)
        if skip is None:
            skip = _skip_cache[fn] = fn.startswith("<") or fn.startswith(_OWN_DIR) or fn.startswith(_LIB_DIRS)
        if not skip:
            return f"{f.f_globals.get('__name__', '?')}:{f.f_code.co_qualname}"[:200]
        f = f.f_back
    return "unknown"


# ---------- responses ----------

_URL_QUERY = re.compile(r"(https?://[^\s?'\"]+)\?[^\s'\"]*")
_SECRETS = re.compile(r"(?i)\b(key|api_key|apikey|access_token|token)=[^&\s'\"]+|\bbearer\s+\S+|\bsk-[\w-]{6,}")


def redact(text: str) -> str:
    """Drop URL query strings and anything key-shaped from an error message before it is stored."""
    return _SECRETS.sub("***", _URL_QUERY.sub(r"\1?***", text))


def error_info(content: bytes) -> tuple[str, str]:
    """Error code and the first 200 characters of the error message from an error response."""
    try:
        d = json.loads(content)
    except (ValueError, TypeError):
        return "", redact(content[:400].decode("utf-8", "replace"))[:200]
    if isinstance(d, list) and d:  # Gemini streaming endpoints return errors as an array
        d = d[0]
    err = d.get("error", d) if isinstance(d, dict) else {}
    if isinstance(err, str):
        return "", redact(err)[:200]
    if not isinstance(err, dict):
        return "", ""
    c = err.get("code")
    code = c if isinstance(c, str) and c else (err.get("type") or err.get("status") or c or "")
    return str(code)[:64], redact(str(err.get("message") or ""))[:200]


# ---------- wrapping send ----------

def _inspect_httpx(request):
    if _sink is None:
        return None
    url = request.url
    try:
        body = request.content
    except Exception:  # streaming request body not read yet: leave it alone
        body = b""
    query = url.query.decode()
    key = parse_request(request.method, url.host, url.path, query, request.headers, body)
    return key and (key, call_site(), _remember(key, str(url), request.headers, query))


def _inspect_requests(request):
    if _sink is None:
        return None
    u = urlsplit(request.url)
    body = request.body if isinstance(request.body, (bytes, str)) else b""
    key = parse_request(request.method, u.hostname or "", u.path, u.query, request.headers, body)
    return key and (key, call_site(), _remember(key, request.url, request.headers, u.query))


def _remember(key: tuple, url: str, headers, query: str):
    """Register where this provider's model list lives (auth headers stay in memory only)."""
    try:
        return _catalog.remember(key[0], url, headers, key[2], _raw_fp(headers, query))
    except Exception:
        log.debug("model-probe: failed to register the catalog source", exc_info=True)
        return None


def _finish(info, status: int, content: bytes | None):
    key, site, sid = info
    code, msg = error_info(content) if status >= 400 and content else ("", "")
    sink = _sink
    if sink is not None:
        sink.record(key, site, status, code, msg, sid)
        if sid and status >= 400 and _catalog.is_delist_signal(status, code, msg):
            sink.signal(sid, key[3])


def _response_content(resp, stream: bool) -> bytes | None:
    """Only read error bodies of non-streaming responses (the SDK has already read them: no extra network I/O)."""
    if stream or resp.status_code < 400:
        return None
    return resp.content


def _safe(fn, *args):
    try:
        return fn(*args)
    except Exception:
        log.debug("model-probe internal error, request let through", exc_info=True)
        return None


def _wrap_sync(orig, inspect):
    def send(self, request, *args, **kwargs):
        info = _safe(inspect, request)
        if not info:
            return orig(self, request, *args, **kwargs)
        try:
            resp = orig(self, request, *args, **kwargs)
        except Exception as e:
            _safe(_record_exc, info, e)
            raise
        _safe(lambda: _finish(info, resp.status_code, _response_content(resp, kwargs.get("stream", False))))
        return resp

    send.__model_probe_orig__ = orig
    return send


def _wrap_async(orig):
    async def send(self, request, *args, **kwargs):
        info = _safe(_inspect_httpx, request)
        if not info:
            return await orig(self, request, *args, **kwargs)
        try:
            resp = await orig(self, request, *args, **kwargs)
        except Exception as e:
            _safe(_record_exc, info, e)
            raise
        _safe(lambda: _finish(info, resp.status_code, _response_content(resp, kwargs.get("stream", False))))
        return resp

    send.__model_probe_orig__ = orig
    return send


def _record_exc(info, e: BaseException):
    sink = _sink
    if sink is not None:
        sink.record(info[0], info[1], 0, type(e).__name__, redact(str(e))[:200], info[2])


def _targets():
    import importlib

    out = []
    # httpx2 is a drop-in fork of httpx used by newer OpenAI SDKs; patch it too or those calls are invisible
    for name in ("httpx", "httpx2"):
        try:
            mod = importlib.import_module(name)
        except ImportError:
            continue
        out += [(mod.Client, lambda o: _wrap_sync(o, _inspect_httpx)), (mod.AsyncClient, _wrap_async)]
    try:
        import requests

        out.append((requests.Session, lambda o: _wrap_sync(o, _inspect_requests)))
    except ImportError:
        pass
    return out


def install(sink, key_fingerprint: bool = True) -> None:
    global _sink, _key_fingerprint
    _sink, _key_fingerprint = sink, key_fingerprint
    for cls, wrap in _targets():
        if not hasattr(cls.send, "__model_probe_orig__"):
            cls.send = wrap(cls.send)


def uninstall() -> None:
    global _sink
    _sink = None
    for cls, _ in _targets():
        orig = getattr(cls.send, "__model_probe_orig__", None)
        if orig is not None:
            cls.send = orig
