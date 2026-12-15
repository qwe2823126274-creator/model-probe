import pytest

from model_probe._store import Store

SID = ("openai", "api.example.com", "fp1")
DAY = 86400.0
T0 = 1_800_000_000.0


def use(store, model, ts, site="app:main", sid=SID, calls=1, errors=0, caps=()):
    store.write_usage([{
        "protocol": sid[0], "host": sid[1], "key_fp": sid[2], "model": model, "call_site": site,
        "capabilities": list(caps), "calls": calls, "errors": errors, "last_status": 200, "last_error": "",
        "first_seen": ts, "last_seen": ts,
    }])


def cat(*models, complete=True, error=""):
    return {"complete": complete, "models": list(models), "error": error}


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "p.db"))


def test_usage_accumulates_across_writes(store):
    use(store, "m", T0, calls=2, errors=1, caps=["json_schema"])
    use(store, "m", T0 + 60, calls=3, caps=["images"])
    [r] = store.report(days=7, ts=T0 + 60)
    assert (r["calls"], r["errors"], r["last_seen"]) == (5, 1, T0 + 60)
    assert r["capabilities"] == ["images", "json_schema"]


def test_never_seen_model_not_delisted(store):
    use(store, "typo-model", T0)
    assert store.apply_catalog(SID, cat("other"), T0, "scheduled") == []
    assert store.report(7, T0)[0]["status"] == "not in catalog (alias?)"


def test_delisted_after_seen_then_missing(store):
    use(store, "m", T0, site="app:a")
    use(store, "m", T0, site="app:b")
    assert store.apply_catalog(SID, cat("m", "n"), T0, "scheduled") == []
    assert store.report(7, T0)[0]["status"] == "ok"
    [ev] = store.apply_catalog(SID, cat("n"), T0 + 100, "signal")
    assert ev == {"host": "api.example.com", "model": "m", "call_sites": ["app:a", "app:b"],
                  "detected_at": T0 + 100, "trigger": "signal"}
    assert store.apply_catalog(SID, cat("n"), T0 + 200, "scheduled") == []  # already open: no second event
    assert store.report(7, T0 + 200)[0]["status"] == "delisted"


def test_incomplete_catalog_records_check_only(store):
    use(store, "m", T0)
    store.apply_catalog(SID, cat("m"), T0, "scheduled")
    assert store.apply_catalog(SID, cat(complete=False, error="HTTPError: 500"), T0 + 1, "scheduled") == []
    r = store.report(7, T0 + 1)[0]
    assert r["status"] == "ok" and r["check_error"] == "HTTPError: 500"


def test_never_checked_and_failed_status(store):
    use(store, "m", T0)
    assert store.report(7, T0)[0]["status"] == "never checked"
    store.apply_catalog(SID, cat(complete=False, error="URLError: timeout"), T0, "scheduled")
    assert store.report(7, T0)[0]["status"] == "last check failed: URLError: timeout"


def test_two_stores_same_file_open_once(tmp_path):
    a, b = Store(str(tmp_path / "p.db")), Store(str(tmp_path / "p.db"))
    use(a, "m", T0)
    a.apply_catalog(SID, cat("m"), T0, "scheduled")
    got = a.apply_catalog(SID, cat("x"), T0 + 1, "signal") + b.apply_catalog(SID, cat("x"), T0 + 1, "signal")
    assert len(got) == 1


def test_recover_needs_two_sightings_30min_apart(store):
    use(store, "m", T0)
    store.apply_catalog(SID, cat("m"), T0, "scheduled")
    store.apply_catalog(SID, cat("x"), T0 + 10, "scheduled")
    store.apply_catalog(SID, cat("m"), T0 + 20, "scheduled")          # back once
    assert store.report(7, T0 + 20)[0]["status"] == "delisted"
    store.apply_catalog(SID, cat("x"), T0 + 30, "scheduled")          # gone again: sighting reset
    store.apply_catalog(SID, cat("m"), T0 + 40, "scheduled")
    store.apply_catalog(SID, cat("m"), T0 + 40 + 1799, "scheduled")   # under 30 min since the reset sighting
    assert store.report(7, T0 + 2000)[0]["status"] == "delisted"
    store.apply_catalog(SID, cat("m"), T0 + 40 + 1800, "scheduled")
    assert store.report(7, T0 + 2000)[0]["status"] == "ok"
    assert not store.has_active_delist(7, T0 + 2000)


def test_unused_for_7_days_not_judged(store):
    use(store, "m", T0)
    store.apply_catalog(SID, cat("m"), T0, "scheduled")
    assert store.apply_catalog(SID, cat("x"), T0 + 7 * DAY + 1, "scheduled") == []


def test_ack_and_window(store):
    use(store, "m", T0)
    use(store, "old", T0)
    store.apply_catalog(SID, cat("m", "old"), T0, "scheduled")
    assert len(store.apply_catalog(SID, cat("x"), T0 + 1, "scheduled")) == 2
    use(store, "m", T0 + 5 * DAY)  # still calling m; nobody has called "old" since T0
    assert store.has_active_delist(days=7, ts=T0 + 5 * DAY)
    assert store.ack("api.example.com", "m", T0 + 5 * DAY) == 1
    assert store.has_active_delist(days=7, ts=T0 + 5 * DAY)       # "old" still counts inside 7 days
    assert not store.has_active_delist(days=3, ts=T0 + 5 * DAY)   # ...but not inside 3
    assert store.ack("api.example.com", "nope", T0) == 0


def test_claim_due(store):
    other = ("anthropic", "api.anthropic.com", "")
    assert store.claim_due([SID, other], interval_s=DAY, ts=T0) == [SID, other]  # never fetched: baseline now
    assert store.claim_due([SID, other], interval_s=DAY, ts=T0 + 1) == []        # claimed: no double fetch
    store.apply_catalog(SID, cat("m"), T0 + 2, "scheduled")
    store.apply_catalog(other, cat(complete=False, error="boom"), T0 + 2, "scheduled")
    assert store.claim_due([SID, other], interval_s=DAY, ts=T0 + 3602) == [other]  # failures retry within an hour
    assert store.claim_due([SID], interval_s=DAY, ts=T0 + DAY + 2) == [SID]


def test_seen_in_another_list_url_does_not_count(store):
    """Gemini /v1beta lists preview models that /v1 doesn't: a /v1 list can't prove a /v1beta model is gone."""
    use(store, "preview", T0)
    store.apply_catalog(SID, {**cat("preview", "m"), "list_url": "https://h/v1beta/models"}, T0, "scheduled")
    assert store.apply_catalog(SID, {**cat("m"), "list_url": "https://h/v1/models"}, T0 + 1, "scheduled") == []
    assert len(store.apply_catalog(SID, {**cat("m"), "list_url": "https://h/v1beta/models"}, T0 + 2, "scheduled")) == 1
