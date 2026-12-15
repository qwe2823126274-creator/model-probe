"""model-probe: know which LLM models your app calls, and find out the moment a provider drops one."""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager

from . import _checker, _intercept

__version__ = "0.1.0"
__all__ = ["watch", "unwatch", "purpose", "__version__"]

log = logging.getLogger("model_probe")


def watch(db: str | None = None, *, on_delisted=None, check_interval: float = 86400.0,
          key_fingerprint: bool = True, flush_interval: float = 30.0) -> None:
    """Start recording the LLM calls this process makes through httpx / requests.

    db: sqlite file (default ``$MODEL_PROBE_DB`` or ``./.model-probe.db``).
    on_delisted: called from a background thread with a dict when a model you use leaves its provider's list.
    check_interval: seconds between scheduled model-list checks per provider (default one day).
    Set ``MODEL_PROBE_DISABLED=1`` to turn this into a no-op.
    """
    if os.environ.get("MODEL_PROBE_DISABLED") == "1":
        return
    unwatch()
    try:
        path = db or os.environ.get("MODEL_PROBE_DB") or ".model-probe.db"
        _checker.current = _checker.Checker(path, on_delisted=on_delisted, check_interval=check_interval,
                                            flush_interval=flush_interval)
        _intercept.install(_checker.current, key_fingerprint)
    except Exception:
        log.warning("model-probe: failed to start; your app is unaffected", exc_info=True)


def unwatch() -> None:
    """Stop recording and write out what is buffered."""
    _intercept.uninstall()
    c, _checker.current = _checker.current, None
    if c is not None:
        c.stop()


@contextmanager
def purpose(name: str):
    """Name the model calls made inside this block (instead of the automatic ``module:function``)."""
    tok = _intercept.purpose_var.set(name)
    try:
        yield
    finally:
        _intercept.purpose_var.reset(tok)
