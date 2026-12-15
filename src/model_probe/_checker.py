"""The background side of ``watch()``: buffer calls in memory, write them to the local db, fetch provider
model lists and judge them, and tell the app when a model it uses has been dropped.

Everything here runs off the request path. Nothing raises into the app.
"""

from __future__ import annotations

import atexit
import logging
import os
import sqlite3
import threading
import time

from . import _catalog
from ._store import Store

log = logging.getLogger("model_probe")

SIGNAL_DEDUPE_S = 600.0  # one catalog fetch per provider + model per 10 minutes on "model not found" errors
RECENT_S = 7200.0        # scheduled checks only cover providers this process called in the last 2 hours

current: "Checker | None" = None


def _after_fork_in_child() -> None:
    if current is not None:
        current._after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


class Checker:
    def __init__(self, db_path: str, on_delisted=None, check_interval: float = 86400.0,
                 flush_interval: float = 30.0, max_keys: int = 2000, fetch=None):
        self.db_path, self.on_delisted = db_path, on_delisted
        self.check_interval, self.flush_interval, self.max_keys = check_interval, flush_interval, max_keys
        self._fetch = fetch or _catalog.fetch
        self._new_locks()
        self._buf: dict[tuple, dict] = {}
        self._wanted: dict[tuple, str] = {}
        self._last_signal: dict[tuple, float] = {}
        self._known: set[tuple] = set()
        self._pid: int | None = None
        self._stopped = False
        self._warned = False
        self._write_warned = False
        self._store: Store | None = None
        self._store_pid: int | None = None
        self._open_store()  # open now so a bad path is reported at watch() time, not later
        atexit.register(self._at_exit)

    def _new_locks(self) -> None:
        self._lock = threading.Lock()        # buffer (request path)
        self._flush_lock = threading.Lock()  # writing calls to the db: the only thing exit waits for
        self._tick_lock = threading.Lock()   # catalog checks, which may take a while on the network
        self._wake = threading.Event()

    def _after_fork(self) -> None:
        """A fork while our thread held a lock would leave it held forever in the child: start clean."""
        self._new_locks()
        self._buf, self._wanted, self._known, self._pid = {}, {}, set(), None

    # ---------- sink interface (called on the request path; must be cheap) ----------

    def record(self, key: tuple, site: str, status: int, err_code: str, err_msg: str, sid) -> None:
        now = time.time()
        new_source = False
        with self._lock:
            if self._pid != os.getpid():  # first call in this process (or after a fork): own buffer, own thread
                self._buf.clear()
                self._wanted.clear()
                self._known.clear()
                self._pid = os.getpid()
                threading.Thread(target=self._loop, name="model-probe", daemon=True).start()
            k = (key, site)
            agg = self._buf.get(k)
            if agg is None:
                if len(self._buf) >= self.max_keys:
                    return
                agg = self._buf[k] = {"calls": 0, "errors": 0, "last_error": "", "first_seen": now}
            agg["calls"] += 1
            agg["last_status"], agg["last_seen"] = status, now
            if status == 0 or status >= 400:
                agg["errors"] += 1
                agg["last_error"] = f"{err_code}: {err_msg}" if err_code else err_msg
            if sid and sid not in self._known:
                self._known.add(sid)
                new_source = True
        if new_source:
            self._wake.set()  # get the baseline catalog soon, even for a short-lived process

    def signal(self, sid: tuple, model: str) -> None:
        now = time.monotonic()
        with self._lock:
            k = (sid, model)
            if now - self._last_signal.get(k, -SIGNAL_DEDUPE_S) < SIGNAL_DEDUPE_S:
                return
            if len(self._last_signal) > 1000:
                self._last_signal = {kk: t for kk, t in self._last_signal.items() if now - t < SIGNAL_DEDUPE_S}
            self._last_signal[k] = now
            self._wanted[sid] = model
        self._wake.set()

    # ---------- background work ----------

    def _loop(self) -> None:
        pid = os.getpid()
        while not self._stopped and pid == os.getpid():
            self._wake.wait(self.flush_interval)
            self._wake.clear()
            if not self._stopped:
                self.tick()

    def tick(self, catalogs: bool = True) -> None:
        """Write buffered calls, then fetch and judge whatever catalogs are due. Never raises."""
        self._flush()  # usage first: the judgement below only looks at models already in the db
        if not catalogs:
            return
        with self._tick_lock:
            try:
                self._check()
            except Exception:
                log.debug("model-probe: catalog check failed", exc_info=True)

    def _flush(self) -> None:
        with self._flush_lock:
            with self._lock:
                buf, self._buf = self._buf, {}
            store = self._open_store()
            if store is None or not buf:
                return
            try:
                store.write_usage([{
                    "protocol": key[0], "host": key[1], "key_fp": key[2], "model": key[3],
                    "capabilities": list(key[4]), "call_site": site, **agg} for (key, site), agg in buf.items()])
            except Exception as e:
                if not self._write_warned:
                    self._write_warned = True
                    log.warning("model-probe: can't write to %s (%s); some model calls were not recorded",
                                self.db_path, e)
                else:
                    log.debug("model-probe: write failed again", exc_info=True)

    def _check(self) -> None:
        with self._lock:
            wanted, self._wanted = self._wanted, {}
        store = self._open_store()
        if store is None:
            return
        now = time.time()
        jobs = [(sid, "signal") for sid in wanted]
        recent = [s for s in _catalog.recent_sources(RECENT_S) if s not in wanted]
        jobs += [(sid, "scheduled") for sid in store.claim_due(recent, self.check_interval, now)]
        for sid, trigger in jobs:
            cat = self._fetch(sid)
            for ev in store.apply_catalog(sid, cat, time.time(), trigger):
                self._announce(ev)

    def _announce(self, ev: dict) -> None:
        log.warning("model-probe: %s is no longer in %s's model list; calls to it will start failing "
                    "(called from %s). Switch these call sites to another model.",
                    ev["model"], ev["host"], ", ".join(ev["call_sites"]) or "unknown")
        if self.on_delisted is not None:
            try:
                self.on_delisted(ev)
            except Exception:
                log.debug("model-probe: on_delisted callback raised", exc_info=True)

    def _open_store(self) -> Store | None:
        """The db for this process (a forked child opens its own). Failing to open warns once, then no-ops."""
        if self._store is not None and self._store_pid == os.getpid():
            return self._store
        if self._warned:
            return None
        try:
            self._store, self._store_pid = Store(self.db_path), os.getpid()
            return self._store
        except (sqlite3.Error, OSError) as e:
            self._warned = True
            log.warning("model-probe: can't open %s (%s); model calls are not being recorded", self.db_path, e)
            return None

    def _at_exit(self) -> None:
        self._flush()  # only the write: never wait for a catalog fetch at exit

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()
        atexit.unregister(self._at_exit)
        self._flush()
        if self._store is not None and self._store_pid == os.getpid():
            self._store.close()
        self._store = None
