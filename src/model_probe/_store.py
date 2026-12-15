"""Local sqlite store: what was called, which catalogs were checked, and which models were judged delisted.

Several processes may share one file (WAL + busy timeout). Every write runs in ``BEGIN IMMEDIATE`` so two
processes judging the same catalog open at most one delist record between them.
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
import threading
from contextlib import contextmanager

IN_USE_WINDOW = 7 * 86400.0  # only models called in the last 7 days are judged
RECOVER_GAP = 1800.0         # a delisted model must be seen twice, 30+ minutes apart, before it counts as back
FAILED_RETRY = 3600.0        # a failed or unfinished catalog check is retried after at most an hour

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    protocol TEXT NOT NULL, host TEXT NOT NULL, key_fp TEXT NOT NULL, model TEXT NOT NULL, call_site TEXT NOT NULL,
    capabilities TEXT NOT NULL DEFAULT '[]', calls INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
    last_status INTEGER, last_error TEXT NOT NULL DEFAULT '', first_seen REAL NOT NULL, last_seen REAL NOT NULL,
    PRIMARY KEY (protocol, host, key_fp, model, call_site)
);
CREATE TABLE IF NOT EXISTS catalog_checks (
    protocol TEXT NOT NULL, host TEXT NOT NULL, key_fp TEXT NOT NULL,
    last_attempt REAL NOT NULL, last_complete REAL, error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (protocol, host, key_fp)
);
CREATE TABLE IF NOT EXISTS catalog_seen (
    protocol TEXT NOT NULL, host TEXT NOT NULL, key_fp TEXT NOT NULL, list_url TEXT NOT NULL, model TEXT NOT NULL,
    first_seen REAL NOT NULL, last_seen REAL NOT NULL,
    PRIMARY KEY (protocol, host, key_fp, list_url, model)
);
CREATE TABLE IF NOT EXISTS delisted (
    id INTEGER PRIMARY KEY, protocol TEXT NOT NULL, host TEXT NOT NULL, key_fp TEXT NOT NULL, model TEXT NOT NULL,
    detected_at REAL NOT NULL, trigger TEXT NOT NULL, acked_at REAL, resolved_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS delisted_open ON delisted (protocol, host, key_fp, model) WHERE resolved_at IS NULL;
CREATE TABLE IF NOT EXISTS seen_again (delisted_id INTEGER PRIMARY KEY, first_at REAL NOT NULL);
"""

_SRC = "protocol = ? AND host = ? AND key_fp = ?"


class Store:
    def __init__(self, path: str, readonly: bool = False):
        self.path = path
        self._lock = threading.Lock()
        if readonly:  # the CLI: never write, so a read-only file or mount still reports
            uri = pathlib.Path(path).absolute().as_uri() + "?mode=ro"
            self._db = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None, check_same_thread=False)
            self._db.execute("SELECT 1 FROM usage LIMIT 1")  # fail now, not mid-report, on a non-model-probe file
            return
        self._db = sqlite3.connect(path, timeout=5.0, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _tx(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    # ---------- usage ----------

    def write_usage(self, rows: list[dict]) -> None:
        with self._tx() as db:
            for r in rows:
                key = (r["protocol"], r["host"], r["key_fp"], r["model"], r["call_site"])
                old = db.execute(f"SELECT capabilities FROM usage WHERE {_SRC} AND model = ? AND call_site = ?",
                                 key).fetchone()
                caps = sorted(set(json.loads(old[0]) if old else ()) | set(r["capabilities"]))
                db.execute(
                    "INSERT INTO usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET "
                    "capabilities = excluded.capabilities, calls = calls + excluded.calls, "
                    "errors = errors + excluded.errors, first_seen = min(first_seen, excluded.first_seen), "
                    "last_status = CASE WHEN excluded.last_seen >= last_seen THEN excluded.last_status ELSE last_status END, "
                    "last_error = CASE WHEN excluded.last_error != '' THEN excluded.last_error ELSE last_error END, "
                    "last_seen = max(last_seen, excluded.last_seen)",
                    (*key, json.dumps(caps), r["calls"], r["errors"], r["last_status"], r["last_error"],
                     r["first_seen"], r["last_seen"]),
                )

    # ---------- catalog checks ----------

    def claim_due(self, sources: list[tuple], interval_s: float, ts: float) -> list[tuple]:
        """Sources whose catalog should be fetched now, marked as claimed so other processes skip them.

        Never checked → due at once (the baseline). Last check complete → due after ``interval_s``.
        Failed or never finished → due after at most an hour.
        """
        out = []
        with self._tx() as db:
            for sid in sources:
                row = db.execute(f"SELECT last_attempt, last_complete, error FROM catalog_checks WHERE {_SRC}",
                                 sid).fetchone()
                if row is not None:
                    last, complete, err = row
                    ok = complete is not None and complete >= last and not err
                    if ts - last < (interval_s if ok else min(interval_s, FAILED_RETRY)):
                        continue
                db.execute("INSERT INTO catalog_checks (protocol, host, key_fp, last_attempt) VALUES (?,?,?,?) "
                           "ON CONFLICT DO UPDATE SET last_attempt = excluded.last_attempt", (*sid, ts))
                out.append(sid)
        return out

    def apply_catalog(self, sid: tuple, cat: dict, ts: float, trigger: str) -> list[dict]:
        """Judge the in-use models of one source against a fetched catalog.

        Returns the delist events this call opened (another process may have opened the same one first).
        An incomplete catalog is only recorded, never judged.
        """
        events = []
        with self._tx() as db:
            db.execute(
                "INSERT INTO catalog_checks VALUES (?,?,?,?,?,?) ON CONFLICT DO UPDATE SET "
                "last_attempt = excluded.last_attempt, error = excluded.error, "
                "last_complete = coalesce(excluded.last_complete, last_complete)",
                (*sid, ts, ts if cat["complete"] else None, "" if cat["complete"] else cat["error"]),
            )
            if not cat["complete"]:
                return []
            listed, list_url = set(cat["models"]), cat.get("list_url", "")
            in_use = {m for (m,) in db.execute(
                f"SELECT DISTINCT model FROM usage WHERE {_SRC} AND last_seen >= ?", (*sid, ts - IN_USE_WINDOW))}
            still_open = dict(db.execute(
                f"SELECT model, id FROM delisted WHERE {_SRC} AND resolved_at IS NULL", sid).fetchall())
            # open records are judged too: a model the app no longer calls can still come back and close
            for m in sorted(in_use | set(still_open)):
                open_id = still_open.get(m)
                if m in listed:
                    db.execute("INSERT INTO catalog_seen VALUES (?,?,?,?,?,?,?) "
                               "ON CONFLICT DO UPDATE SET last_seen = excluded.last_seen", (*sid, list_url, m, ts, ts))
                    if open_id is None:
                        continue
                    db.execute("INSERT OR IGNORE INTO seen_again VALUES (?, ?)", (open_id, ts))
                    (first,) = db.execute("SELECT first_at FROM seen_again WHERE delisted_id = ?",
                                          (open_id,)).fetchone()
                    if ts - first >= RECOVER_GAP:
                        db.execute("UPDATE delisted SET resolved_at = ? WHERE id = ?", (ts, open_id))
                        db.execute("DELETE FROM seen_again WHERE delisted_id = ?", (open_id,))
                    continue
                if open_id is not None:
                    db.execute("DELETE FROM seen_again WHERE delisted_id = ?", (open_id,))
                    continue
                # only a list from the same URL counts: /v1beta and /v1, or a path-routing gateway, list different models
                if db.execute(f"SELECT 1 FROM catalog_seen WHERE {_SRC} AND list_url = ? AND model = ?",
                              (*sid, list_url, m)).fetchone() is None:
                    continue  # never in this catalog: an alias or a typo, not a delisting
                cur = db.execute("INSERT OR IGNORE INTO delisted (protocol, host, key_fp, model, detected_at, trigger) "
                                 "VALUES (?,?,?,?,?,?)", (*sid, m, ts, trigger))
                if cur.rowcount == 1:
                    sites = [s for (s,) in db.execute(
                        f"SELECT DISTINCT call_site FROM usage WHERE {_SRC} AND model = ? ORDER BY call_site",
                        (*sid, m))]
                    events.append({"host": sid[1], "model": m, "call_sites": sites, "detected_at": ts,
                                   "trigger": trigger})
        return events

    # ---------- reading ----------

    def ack(self, host: str, model: str, ts: float) -> int:
        with self._tx() as db:
            return db.execute("UPDATE delisted SET acked_at = ? WHERE host = ? AND model = ? "
                              "AND resolved_at IS NULL AND acked_at IS NULL", (ts, host, model)).rowcount

    def has_active_delist(self, days: float, ts: float) -> bool:
        """An open, un-acked delisting of a model the app still called within ``days``."""
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM delisted d WHERE d.resolved_at IS NULL AND d.acked_at IS NULL AND EXISTS ("
                " SELECT 1 FROM usage u WHERE u.protocol = d.protocol AND u.host = d.host AND u.key_fp = d.key_fp"
                " AND u.model = d.model AND u.last_seen >= ?)", (ts - days * 86400,)).fetchone() is not None

    def report(self, days: float, ts: float) -> list[dict]:
        """One row per (protocol, host, key, model) called within ``days``, newest first per host."""
        with self._lock:
            rows = self._db.execute(
                "SELECT protocol, host, key_fp, model, call_site, capabilities, calls, errors, last_status, "
                "last_error, last_seen FROM usage WHERE last_seen >= ? ORDER BY last_seen",
                (ts - days * 86400,)).fetchall()
            checks = {r[:3]: r[3:] for r in self._db.execute(
                "SELECT protocol, host, key_fp, last_attempt, last_complete, error FROM catalog_checks")}
            seen = set(self._db.execute("SELECT DISTINCT protocol, host, key_fp, model FROM catalog_seen").fetchall())
            open_ = {r[:4]: r[4:] for r in self._db.execute(
                "SELECT protocol, host, key_fp, model, detected_at, acked_at FROM delisted WHERE resolved_at IS NULL")}
        out: dict[tuple, dict] = {}
        for p, h, fp, m, site, caps, calls, errors, status, err, last in rows:
            r = out.setdefault((p, h, fp, m), {"protocol": p, "host": h, "key_fp": fp, "model": m, "calls": 0,
                                               "errors": 0, "call_sites": set(), "capabilities": set()})
            r["calls"] += calls
            r["errors"] += errors
            r["call_sites"].add(site)
            r["capabilities"] |= set(json.loads(caps))
            r.update(last_seen=last, last_status=status, last_error=err or r.get("last_error", ""))
        for key, r in out.items():
            r["call_sites"], r["capabilities"] = sorted(r["call_sites"]), sorted(r["capabilities"])
            check = checks.get(key[:3])
            r["last_checked"], r["check_error"] = (check[0], check[2]) if check else (None, "")
            r["delisted_at"], r["acked_at"] = open_.get(key, (None, None))
            if key in open_:
                r["status"] = "delisted"
            elif key in seen:
                r["status"] = "ok"
            elif check and check[1] is not None:
                r["status"] = "not in catalog (alias?)"
            elif check and check[2]:
                r["status"] = f"last check failed: {check[2]}"
            else:
                r["status"] = "never checked"
        return sorted(out.values(), key=lambda r: (r["host"], -r["last_seen"], r["model"]))
