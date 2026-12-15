import json
import time

import pytest

from model_probe._store import Store
from model_probe.cli import main

A = ("openai", "api.example.com", "fp1")
B = ("anthropic", "api.anthropic.com", "fp2")


def use(store, sid, model, ts, site="app:main"):
    store.write_usage([{"protocol": sid[0], "host": sid[1], "key_fp": sid[2], "model": model, "call_site": site,
                        "capabilities": [], "calls": 3, "errors": 1, "last_status": 200, "last_error": "",
                        "first_seen": ts, "last_seen": ts}])


def cat(*models, complete=True, error=""):
    return {"complete": complete, "models": list(models), "error": error}


@pytest.fixture
def db(tmp_path):
    """gpt-gone: delisted · gpt-ok: ok · gpt-alias: never in the list · claude-x: its list fetch failed."""
    p = str(tmp_path / "p.db")
    s, now = Store(p), time.time()
    for m in ("gpt-gone", "gpt-ok", "gpt-alias"):
        use(s, A, m, now - 100)
    s.apply_catalog(A, cat("gpt-gone", "gpt-ok"), now - 50, "scheduled")
    s.apply_catalog(A, cat("gpt-ok"), now - 10, "signal")
    use(s, B, "claude-x", now - 100, site="worker:summarise")
    s.apply_catalog(B, cat(complete=False, error="HTTPError: HTTP Error 401"), now - 10, "scheduled")
    s.close()
    return p


def test_report_table(db, capsys):
    assert main(["report", "--db", db]) == 1
    out = capsys.readouterr().out
    lines = {ln.split()[0]: ln for ln in out.splitlines() if ln.startswith("  ") and ln.split()}
    assert "api.example.com" in out and "api.anthropic.com" in out
    assert "DELISTED since" in lines["gpt-gone"]
    assert lines["gpt-ok"].rstrip().endswith("ok")
    assert "not in catalog (alias?)" in lines["gpt-alias"]
    assert "last check failed: HTTPError: HTTP Error 401" in lines["claude-x"]
    assert "worker:summarise" in out
    assert "model-probe ack api.example.com gpt-gone" in out


def test_report_json_shape(db, capsys):
    assert main(["report", "--db", db, "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["active_delisted"] is True
    got = {m["model"]: m for m in data["models"]}
    assert got["gpt-gone"]["status"] == "delisted" and got["gpt-gone"]["calls"] == 3
    assert set(got["claude-x"]) >= {"host", "protocol", "call_sites", "errors", "last_seen", "status"}
    assert "key_fp" not in got["claude-x"]


def test_never_checked(tmp_path, capsys):
    p = str(tmp_path / "p.db")
    use(Store(p), A, "gpt-new", time.time())
    assert main(["report", "--db", p]) == 0
    assert "never checked" in capsys.readouterr().out


def test_exit_code_and_ack(db, capsys):
    assert main(["ack", "api.example.com", "gpt-gone", "--db", db]) == 0
    assert main(["report", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "acknowledged" in out
    assert main(["ack", "api.example.com", "nope", "--db", db]) == 2
    assert "no open delisting" in capsys.readouterr().err


def test_old_delisting_outside_window_does_not_fail(db, capsys):
    assert main(["report", "--db", db, "--days", "0"]) == 0


def test_missing_db_message(tmp_path, capsys):
    assert main(["report", "--db", str(tmp_path / "nope.db")]) == 2
    assert "model_probe.watch()" in capsys.readouterr().err


def test_report_on_read_only_db(db, capsys):
    import os
    os.chmod(db, 0o444)
    try:
        assert main(["report", "--db", db]) == 1  # still a real answer: gpt-gone is delisted
    finally:
        os.chmod(db, 0o644)
    assert "gpt-gone" in capsys.readouterr().out


def test_report_on_broken_db_exits_2(tmp_path, capsys):
    p = tmp_path / "junk.db"
    p.write_bytes(b"this is not sqlite" * 100)
    assert main(["report", "--db", str(p)]) == 2
    assert "junk.db" in capsys.readouterr().err
