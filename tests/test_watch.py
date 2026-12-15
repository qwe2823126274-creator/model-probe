import json
import logging
import os
import sqlite3
import time
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

import model_probe
from model_probe import _catalog, _checker
from model_probe._store import Store


class Provider:
    """A tiny OpenAI-compatible server: chat calls 404 once their model leaves ``models``."""

    def __init__(self):
        self.models = {"gpt-a", "gpt-b"}
        self.list_hits = 0
        self.list_delay = 0.0
        prov = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                prov.list_hits += 1
                time.sleep(prov.list_delay)
                self._send(200, {"data": [{"id": m} for m in sorted(prov.models)]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if body["model"] in prov.models:
                    self._send(200, {"choices": []})
                else:
                    self._send(404, {"error": {"code": "model_not_found", "message": "no such model"}})

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def call(self, model):
        return httpx.post(self.url, json={"model": model, "messages": []}, headers={"Authorization": "Bearer sk-x"})


@pytest.fixture
def prov():
    p = Provider()
    yield p
    p.server.shutdown()


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("MODEL_PROBE_DISABLED", raising=False)
    monkeypatch.delenv("MODEL_PROBE_DB", raising=False)
    yield
    model_probe.unwatch()
    _catalog._sources.clear()


def report(path):
    import time

    return Store(path).report(7, time.time())


def test_watch_records_to_db(prov, tmp_path):
    db = str(tmp_path / "p.db")
    model_probe.watch(db=db)
    prov.call("gpt-a")
    prov.call("gpt-a")
    model_probe.unwatch()
    [r] = report(db)
    assert (r["host"], r["model"], r["calls"], r["call_sites"]) == ("127.0.0.1", "gpt-a", 2, ["test_watch:Provider.call"])


def test_db_path_from_env_and_default(prov, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    model_probe.watch()
    prov.call("gpt-a")
    model_probe.unwatch()
    assert report(str(tmp_path / ".model-probe.db"))[0]["model"] == "gpt-a"
    monkeypatch.setenv("MODEL_PROBE_DB", str(tmp_path / "env.db"))
    model_probe.watch()
    prov.call("gpt-b")
    model_probe.unwatch()
    assert report(str(tmp_path / "env.db"))[0]["model"] == "gpt-b"


def test_baseline_then_signal_detects_delist(prov, tmp_path, caplog):
    db, events = str(tmp_path / "p.db"), []
    model_probe.watch(db=db, on_delisted=events.append)
    prov.call("gpt-a")
    _checker.current.tick()  # first sighting of this provider: baseline catalog
    assert report(db)[0]["status"] == "ok"
    prov.models.discard("gpt-a")
    with caplog.at_level(logging.WARNING, logger="model_probe"):
        assert prov.call("gpt-a").status_code == 404
        _checker.current.tick()
    [ev] = events
    assert (ev["host"], ev["model"], ev["trigger"], ev["call_sites"]) == ("127.0.0.1", "gpt-a", "signal", ["test_watch:Provider.call"])
    assert any("gpt-a" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert report(db)[0]["status"] == "delisted"


def test_scheduled_check_shared_through_db(prov, tmp_path):
    db = str(tmp_path / "p.db")
    model_probe.watch(db=db, check_interval=3600)
    prov.call("gpt-a")
    _checker.current.tick()
    _checker.current.tick()
    assert prov.list_hits == 1
    model_probe.unwatch()
    _catalog._sources.clear()
    model_probe.watch(db=db, check_interval=3600)  # e.g. a second worker process
    prov.call("gpt-a")
    _checker.current.tick()
    assert prov.list_hits == 1  # the db says it was checked minutes ago


def test_callback_error_swallowed(prov, tmp_path, caplog):
    def boom(ev):
        raise RuntimeError("callback bug")

    model_probe.watch(db=str(tmp_path / "p.db"), on_delisted=boom)
    prov.call("gpt-a")
    _checker.current.tick()
    prov.models.discard("gpt-a")
    prov.call("gpt-a")
    with caplog.at_level(logging.WARNING, logger="model_probe"):
        _checker.current.tick()  # must not raise
    assert any("gpt-a" in r.getMessage() for r in caplog.records)


def test_unwritable_db_warns_once_and_calls_work(prov, tmp_path, caplog):
    bad = str(tmp_path / "missing-dir" / "p.db")
    with caplog.at_level(logging.WARNING, logger="model_probe"):
        model_probe.watch(db=bad)
        assert prov.call("gpt-a").status_code == 200
        _checker.current.tick()
        prov.call("gpt-a")
        _checker.current.tick()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_disabled_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MODEL_PROBE_DISABLED", "1")
    orig = httpx.Client.send
    model_probe.watch(db=str(tmp_path / "p.db"))
    assert httpx.Client.send is orig and not (tmp_path / "p.db").exists()


def test_watch_twice_replaces(prov, tmp_path):
    model_probe.watch(db=str(tmp_path / "a.db"))
    model_probe.watch(db=str(tmp_path / "b.db"))
    prov.call("gpt-a")
    model_probe.unwatch()
    assert report(str(tmp_path / "b.db"))[0]["calls"] == 1


def test_atexit_flush_short_script(prov, tmp_path):
    db = str(tmp_path / "p.db")
    code = f"import httpx, model_probe; model_probe.watch(db={db!r}); httpx.post({prov.url!r}, json={{'model': 'gpt-b'}})"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=30, env={**os.environ})
    assert report(db)[0]["model"] == "gpt-b"


def test_unwatch_does_not_wait_for_a_slow_catalog(prov, tmp_path):
    db = str(tmp_path / "p.db")
    prov.list_delay = 5.0
    model_probe.watch(db=db)
    prov.call("gpt-a")  # new provider: the background thread starts the (slow) baseline fetch
    time.sleep(0.5)
    t = time.monotonic()
    model_probe.unwatch()
    assert time.monotonic() - t < 2
    assert report(db)[0]["calls"] == 1


def test_write_failure_after_start_warns_once(prov, tmp_path, caplog, monkeypatch):
    model_probe.watch(db=str(tmp_path / "p.db"))
    store = _checker.current._open_store()

    def locked(rows):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "write_usage", locked)
    with caplog.at_level(logging.WARNING, logger="model_probe"):
        for _ in range(2):
            prov.call("gpt-a")
            _checker.current.tick()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_fork_while_locks_held_does_not_hang(tmp_path):
    """A fork while the background thread holds a lock must not leave the child stuck on it forever."""
    model_probe.watch(db=str(tmp_path / "p.db"))
    c = _checker.current
    held = [c._tick_lock, c._lock, _catalog._lock]
    for lock in held:
        lock.acquire()
    try:
        pid = os.fork()
        if pid == 0:
            ok = False
            try:
                cc = _checker.current
                ok = all(lk.acquire(timeout=2) for lk in (cc._tick_lock, cc._flush_lock, cc._lock, _catalog._lock))
            finally:
                os._exit(0 if ok else 1)
    finally:
        for lock in held:
            lock.release()
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
