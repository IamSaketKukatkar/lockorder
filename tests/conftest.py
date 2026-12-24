"""Shared helpers. Every test gets a hang guard: if a test is still running
after 120 seconds, all thread stacks are dumped and the process exits, so a
real deadlock in the tests can never hang CI."""

from __future__ import annotations

import faulthandler
import threading
import time

import pytest

from lockorder.detector import Detector
from lockorder.wrappers import make_primitives

HANG_SECONDS = 120


@pytest.fixture(autouse=True)
def hang_guard():
    faulthandler.dump_traceback_later(HANG_SECONDS, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


@pytest.fixture
def p():
    """Instrumented primitives bound to a private detector (no global patching)."""
    return make_primitives(Detector())


def run_seq(*fns, timeout: float = 30.0) -> None:
    """Run each function in its own thread, one after the other.

    The threads never overlap, so the program cannot deadlock, yet each lock
    order is still recorded on a different thread.
    """
    errors: list[BaseException] = []

    def guard(fn):
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    for i, fn in enumerate(fns):
        t = threading.Thread(target=guard, args=(fn,), name=f"t{i + 1}")
        t.start()
        t.join(timeout)
        assert not t.is_alive(), "test thread did not finish"
    if errors:
        raise errors[0]


def wait_until(cond, timeout: float = 20.0) -> None:
    """Poll until ``cond()`` is true. Fails the test instead of hanging."""
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.002)


def nest(*locks):
    """Return a function that takes the given locks nested, in order."""

    def fn():
        if not locks:
            return
        with locks[0]:
            nest(*locks[1:])()

    return fn


def kinds(det, min_severity: str = "note") -> list[str]:
    rank = {"note": 0, "warning": 1, "error": 2}
    return sorted(f.kind for f in det.analyze() if rank[f.severity] >= rank[min_severity])
