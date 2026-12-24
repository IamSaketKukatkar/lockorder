"""The wrappers must behave exactly like the real primitives, and install()
must be reversible."""

from __future__ import annotations

import _thread
import concurrent.futures
import logging
import os
import pickle
import queue
import threading

import pytest

import lockorder
from lockorder import wrappers

from .conftest import run_seq, wait_until


@pytest.fixture
def installed():
    det = lockorder.install()
    try:
        yield det
    finally:
        lockorder.uninstall()


def test_install_and_uninstall_restore_the_originals():
    before = {n: getattr(threading, n) for n in wrappers._ORIGINALS}
    det = lockorder.install()
    try:
        assert lockorder.installed() and lockorder.get_detector() is det
        assert lockorder.install() is det  # second call: same detector
        for name, original in before.items():
            assert getattr(threading, name) is not original
    finally:
        assert lockorder.uninstall() is det
    assert not lockorder.installed() and lockorder.get_detector() is None
    for name, original in before.items():
        assert getattr(threading, name) is original
    assert lockorder.uninstall() is None  # harmless when not installed


def test_locks_made_while_installed_keep_working_after_uninstall():
    lockorder.install()
    lock = threading.Lock()
    lockorder.uninstall()
    with lock:
        assert lock.locked()
    assert not lock.locked()


def test_installed_classes_can_be_pickled_by_reference(installed):
    """multiprocessing pickles threading.Lock (the callable) for manager processes."""
    for name in ("Lock", "RLock", "Condition", "Semaphore", "BoundedSemaphore"):
        cls = getattr(threading, name)
        data = pickle.dumps(cls)
        assert pickle.loads(data) is cls
    assert "value=2" in repr(threading.Semaphore(2))
    assert "value=1/1" in repr(threading.BoundedSemaphore(1))


def test_wrapper_names_resolve_to_originals_when_not_installed():
    assert wrappers.Lock is wrappers._ORIGINALS["Lock"]
    assert wrappers.Condition is wrappers._ORIGINALS["Condition"]
    with pytest.raises(AttributeError):
        wrappers.NoSuchThing  # noqa: B018


def test_set_class_needs_install():
    with pytest.raises(RuntimeError):
        lockorder.set_class(object(), "x")


def test_isinstance_still_accepts_real_locks(installed):
    raw = _thread.allocate_lock()
    assert isinstance(raw, threading.Lock)
    assert isinstance(threading.Lock(), threading.Lock)
    assert not isinstance(object(), threading.Lock)


def test_lock_api_matches_the_real_one(p):
    lock = p.Lock()
    assert lock.acquire() is True
    assert lock.locked()
    assert lock.acquire(False) is False
    assert lock.acquire(blocking=True, timeout=0.01) is False
    lock.release()
    assert not lock.locked()
    with pytest.raises(RuntimeError):
        lock.release()  # releasing an unlocked lock
    with pytest.raises(ValueError):
        lock.acquire(False, 1)  # same argument check as the real lock
    with lock as got:
        assert got is True
    assert repr(lock).startswith("<unlocked lockorder Lock object #")
    with pytest.raises(ValueError):
        lock.acquire(timeout=-100)  # same rule as the real lock
    with pytest.raises(OverflowError):
        lock.acquire(timeout=1e100)
    assert not lock.locked() and p.detector.state().held == []
    assert lock._is_owned() is False


def test_rlock_api_matches_the_real_one(p):
    r = p.RLock()
    assert r.acquire() and r.acquire(blocking=False) and r.acquire(timeout=1)
    assert r._recursion_count() == 3 and r._is_owned()
    assert repr(r).startswith("<locked lockorder RLock object") and "count=3" in repr(r)
    errors = []

    def other():
        assert r.acquire(False) is False
        assert r._recursion_count() == 0
        try:
            r.release()
        except RuntimeError as exc:
            errors.append(exc)

    run_seq(other)
    assert len(errors) == 1  # only the owner may release
    for _ in range(3):
        r.release()
    assert not r._is_owned() and not r.locked()
    with pytest.raises(RuntimeError):
        r.release()
    assert p.detector.state().held == []


def test_exception_inside_with_releases(p):
    lock, r = p.Lock(), p.RLock()
    with pytest.raises(KeyError):
        with lock, r:
            raise KeyError("boom")
    assert not lock.locked() and not r._is_owned()
    assert p.detector.state().held == []


def test_condition_wait_and_notify_work(p):
    cond = p.Condition()
    box = []
    waiting = threading.Event()

    def consumer():
        with cond:
            waiting.set()
            assert cond.wait_for(lambda: box, timeout=30)
            box.append("seen")

    t = threading.Thread(target=consumer)
    t.start()
    assert waiting.wait(30)
    with cond:
        box.append("item")
        cond.notify_all()
    t.join(30)
    assert box == ["item", "seen"]
    with cond:
        assert cond.wait(timeout=0.01) is False  # timeout path
    with pytest.raises(RuntimeError):
        cond.wait(0.01)  # waiting without the lock
    assert p.detector.state().held == []


def test_condition_wait_with_reentrant_depth_restores_count(p):
    cond = p.Condition()
    with cond:
        with cond:
            assert cond.wait(timeout=0.01) is False
            assert cond._lock._recursion_count() == 2
    assert not cond._lock._is_owned()


def test_semaphore_counts_and_bounds(p):
    sem = p.Semaphore(2)
    assert sem.acquire() and sem.acquire()
    assert sem.acquire(blocking=False) is False
    assert sem.acquire(timeout=0.01) is False
    sem.release()
    sem.release(1)
    with sem:
        pass
    bounded = p.BoundedSemaphore(1)
    with bounded:
        pass
    with pytest.raises(ValueError):
        bounded.release()  # more releases than acquires
    with pytest.raises(ValueError):
        p.Semaphore(-1)


def test_semaphore_blocks_until_released(p):
    sem = p.Semaphore(0)
    got = []
    t = threading.Thread(target=lambda: got.append(sem.acquire()))
    t.start()
    wait_until(lambda: any(st.waiting for st in p.detector._states.values()))
    sem.release()
    t.join(30)
    assert got == [True]


def test_stdlib_modules_work_on_instrumented_locks(installed):
    q: queue.Queue[int] = queue.Queue(maxsize=4)
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(q.put, i) for i in range(4)]
        concurrent.futures.wait(futures, timeout=30)
        assert sorted(pool.map(lambda _: q.get(timeout=30), range(4))) == [0, 1, 2, 3]
    ev = threading.Event()
    timer = threading.Timer(0.001, ev.set)
    timer.start()
    assert ev.wait(30)
    timer.join(30)
    handler = logging.Handler()
    assert type(handler.lock).__module__ == "lockorder.wrappers"
    barrier = threading.Barrier(2)
    t = threading.Thread(target=barrier.wait, args=(30,))
    t.start()
    barrier.wait(30)
    t.join(30)
    stats = installed.stats()
    assert stats["locks_created"] > 10
    assert [f for f in installed.analyze() if f.severity != "note"] == []


def test_at_fork_reinit_resets_the_lock(p):
    lock, r = p.Lock(), p.RLock()
    lock.acquire()
    r.acquire()
    r.acquire()
    lock._at_fork_reinit()
    r._at_fork_reinit()
    assert not lock.locked() and r._recursion_count() == 0
    assert lock.acquire(False) and r.acquire(False)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork does not exist on Windows")
@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_child_after_fork_can_still_use_the_detector(p):
    a = p.Lock()
    b = p.Lock()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            with a:
                with b:
                    pass
            code = 0 if p.detector.stats()["edges"] == 1 else 2
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0


def test_subclassing_the_wrapped_condition_and_semaphore(installed):
    class MyCond(threading.Condition):
        pass

    class MySem(threading.Semaphore):
        pass

    c, s = MyCond(), MySem(1)
    with c:
        c.notify_all()
    with s:
        pass
    assert installed.state().held == []
