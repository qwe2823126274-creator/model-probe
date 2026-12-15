"""``model-probe report`` / ``model-probe ack``: read the local db. Never touches the network."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

from ._store import Store

_DEFAULT_DB = ".model-probe.db"


def _when(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def _status(r: dict) -> str:
    if r["status"] != "delisted":
        return r["status"]
    s = f"DELISTED since {_when(r['delisted_at'])}"
    return s + " (acknowledged)" if r["acked_at"] else s


def _table(rows: list[list[str]], indent: str = "  ") -> list[str]:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    return [indent + "  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[-1] for r in rows]


def _report(store: Store, days: float, as_json: bool) -> int:
    now = time.time()
    rows = store.report(days, now)
    active = store.has_active_delist(days, now)
    if as_json:
        public = [{k: v for k, v in r.items() if k != "key_fp"} for r in rows]
        print(json.dumps({"generated_at": now, "days": days, "active_delisted": active, "models": public}, indent=2))
        return 1 if active else 0
    if not rows:
        print(f"No model calls recorded in the last {days:g} days.")
        return 0
    hosts: dict[tuple, list[dict]] = {}
    for r in rows:
        hosts.setdefault((r["host"], r["protocol"]), []).append(r)
    for (host, protocol), group in hosts.items():
        print(f"{host}  ({protocol})")
        table = [["MODEL", "CALLS", "ERRORS", "LAST CALL", "CALLED FROM", "STATUS"]]
        for r in group:
            sites = ", ".join(r["call_sites"])
            table.append([r["model"], str(r["calls"]), str(r["errors"]), _when(r["last_seen"]),
                          sites if len(sites) <= 48 else sites[:45] + "...", _status(r)])
        print("\n".join(_table(table)))
        print()
    pending = [r for r in rows if r["status"] == "delisted" and not r["acked_at"]]
    if pending:
        print("Delisted models you still call. Switch them to another model, then run:")
        for r in pending:
            print(f"  model-probe ack {r['host']} {r['model']}")
    return 1 if active else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="model-probe", description="Report the LLM models your app calls.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report", help="list models called recently and whether their provider still lists them")
    rp.add_argument("--days", type=float, default=7.0, help="only models called within this many days (default 7)")
    rp.add_argument("--json", action="store_true", help="machine-readable output")
    ak = sub.add_parser("ack", help="stop a delisted model from failing `report` (e.g. after switching away)")
    ak.add_argument("host")
    ak.add_argument("model")
    for p in (rp, ak):
        p.add_argument("--db", default=os.environ.get("MODEL_PROBE_DB") or _DEFAULT_DB,
                       help="sqlite file written by model_probe.watch() (default $MODEL_PROBE_DB or ./.model-probe.db)")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print(f"{args.db} not found. Call model_probe.watch() in your app first, or pass --db.", file=sys.stderr)
        return 2
    try:
        store = Store(args.db, readonly=args.cmd == "report")
    except sqlite3.Error as e:
        print(f"can't read {args.db}: {e}", file=sys.stderr)
        return 2
    try:
        if args.cmd == "report":
            return _report(store, args.days, args.json)
        if store.ack(args.host, args.model, time.time()):
            print(f"acknowledged {args.model} on {args.host}")
            return 0
        print(f"no open delisting for {args.model} on {args.host}", file=sys.stderr)
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
