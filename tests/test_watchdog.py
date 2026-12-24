"""The watchdog on real, forced deadlocks. Threads are driven into the
deadlock with a barrier and freed again by the test, so nothing hangs."""

from __future__ import annotations

import threading

import pytest

from lockorder.watchdog import Watchdog, _find_cycle

from .conftest import wait_until


def make_deadlock(p):
    """Two threads that are guaranteed to deadlock on a/b. Returns a rescue function."""
    a = p.Lock()
    b = p.Lock()
    both_hold_first = threading.Barrier(2)

    def worker(first, second):
        try:
            with first:
                both_hold_first.wait(30)
                with second:
                    pass
        except RuntimeError:
            pass  # the rescue releases a lock on our behalf

    threads = [
        threading.Thread(target=worker, args=(a, b), name="left", daemon=True),
        threading.Thread(target=worker, args=(b, a), name="right", daemon=True),
    ]
    for t in threads:
        t.start()
    wait_until(lambda: sum(1 for st in p.detector._states.values() if st.waiting) == 2)

    def rescue():
        a.release()  # a plain Lock may be released by any thread
        for t in threads:
            t.join(30)
            assert not t.is_alive()

    return rescue


def test_real_deadlock_is_found_and_described(p):
    rescue = make_deadlock(p)
    try:
        wd = Watchdog(p.detector)
        assert wd.check() is None  # first sighting is not yet proof
        report = wd.check()
        assert report is not None and report.kind == "deadlock"
        assert sorted(report.cycle) == ["left", "right"]
        by_name = {t.name: t for t in report.threads}
        assert by_name["left"].waits_owner == "right"
        assert by_name["right"].waits_owner == "left"
        assert len(by_name["left"].holds) == 1 and by_name["left"].waits_for
        assert by_name["left"].stack  # where it is stuck
        text = report.format()
        assert "DEADLOCK" in text and "wait-for cycle" in text and "held by" in text
        assert report.to_dict()["threads"][0]["holds"]
        # The potential-deadlock finding is there too: edges are recorded
        # before the acquire blocks.
        assert [f.kind for f in p.detector.analyze()] == ["potential-deadlock"]
    finally:
        rescue()


def test_background_thread_calls_back(p):
    rescue = make_deadlock(p)
    got = []
    fired = threading.Event()

    def on_report(report):
        got.append(report)
        fired.set()

    wd = Watchdog(p.detector, interval=0.02, on_report=on_report)
    wd.start()
    try:
        assert fired.wait(30)
        assert got[0].kind == "deadlock" and wd.reported is got[0]
    finally:
        rescue()
        wd.stop()


def test_no_report_when_nothing_is_stuck(p):
    lock = p.Lock()
    wd = Watchdog(p.detector, stall_timeout=1000)
    with lock:
        assert wd.check() is None
        assert wd.check() is None


def test_timed_wait_is_never_a_deadlock(p):
    a = p.Lock()
    a.acquire()
    done = threading.Event()

    def waiter():
        a.acquire(timeout=30)
        done.set()

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    wait_until(lambda: any(st.waiting for st in p.detector._states.values()))
    wd = Watchdog(p.detector, stall_timeout=0.001)
    assert wd.check(now=0.0) is None
    assert wd.check(now=1000.0) is None  # timed waits do not count as stalls either
    a.release()
    assert done.wait(30)
    t.join(30)


def test_stall_timeout_reports_a_long_wait(p):
    a = p.Lock()
    a.acquire()
    t = threading.Thread(target=lambda: (a.acquire(), a.release()), name="blocked", daemon=True)
    t.start()
    wait_until(lambda: any(st.waiting for st in p.detector._states.values()))
    wd = Watchdog(p.detector, stall_timeout=5.0)
    assert wd.check(now=100.0) is None  # just started waiting
    assert wd.check(now=104.0) is None
    report = wd.check(now=105.5)
    assert report is not None and report.kind == "stall"
    assert report.threads[0].name == "blocked"
    assert report.threads[0].waited_seconds == pytest.approx(5.5)
    assert "STALL" in report.format()
    a.release()
    t.join(30)
    assert not t.is_alive()


def test_thread_stuck_on_itself_is_a_cycle_of_one(p):
    lock = p.Lock()

    def stuck():
        lock.acquire()
        lock.acquire()

    t = threading.Thread(target=stuck, name="selfish", daemon=True)
    t.start()
    wait_until(lambda: any(st.waiting for st in p.detector._states.values()))
    wd = Watchdog(p.detector)
    wd.check()
    report = wd.check()
    assert report is not None and report.cycle == ["selfish"]
    lock.release()
    t.join(30)
    assert not t.is_alive()


def test_condition_waiter_is_shown_in_the_dump(p):
    state = p.Lock()
    cond = p.Condition()
    woke = []

    def consumer():
        with state:
            with cond:
                woke.append(cond.wait(timeout=60))

    def producer():
        with state:
            pass

    c = threading.Thread(target=consumer, name="consumer", daemon=True)
    c.start()
    wait_until(lambda: any(st.cond for st in p.detector._states.values()))
    pr = threading.Thread(target=producer, name="producer", daemon=True)
    pr.start()
    wait_until(lambda: any(st.waiting for st in p.detector._states.values()))
    wd = Watchdog(p.detector, stall_timeout=1.0)
    wd.check(now=0.0)
    report = wd.check(now=2.0)
    assert report is not None and report.kind == "stall"
    names = {t.name: t for t in report.threads}
    assert names["producer"].waits_owner == "consumer"
    assert names["consumer"].in_condition_wait
    assert "notify() on a Condition" in report.format()
    with cond:
        cond.notify_all()
    c.join(30)
    pr.join(30)
    assert woke == [True]


def test_start_stop_is_clean_and_repeatable(p):
    wd = Watchdog(p.detector, interval=0.01)
    wd.start()
    wd.start()  # second start is a no-op
    wd.stop()
    wd.stop()
    wd.start()
    wd.stop()
    assert wd.reported is None


@pytest.mark.parametrize("kwargs", [{"interval": 0}, {"interval": -1}, {"stall_timeout": 0}])
def test_invalid_options(p, kwargs):
    with pytest.raises(ValueError):
        Watchdog(p.detector, **kwargs)


def test_find_cycle_on_plain_data():
    class S:
        def __init__(self, serial):
            self.serial = serial

    assert _find_cycle({}) is None
    assert _find_cycle({1: S(2), 2: S(3)}) is None  # a chain, not a cycle
    assert sorted(_find_cycle({1: S(2), 2: S(3), 3: S(2)})) == [2, 3]
