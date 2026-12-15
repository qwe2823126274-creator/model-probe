"""model-probe: know which LLM models your app calls, and find out the moment a provider drops one."""

from __future__ import annotations

from contextlib import contextmanager

from . import _intercept

__version__ = "0.1.0"
__all__ = ["purpose", "__version__"]


@contextmanager
def purpose(name: str):
    """Name the model calls made inside this block (instead of the automatic ``module:function``)."""
    tok = _intercept.purpose_var.set(name)
    try:
        yield
    finally:
        _intercept.purpose_var.reset(tok)
