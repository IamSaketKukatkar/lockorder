"""The detector's rules, one test per rule. Interleavings are forced with
events and barriers or avoided completely by running threads one at a time."""

from __future__ import annotations

import _thread
import gc
import threading

import pytest

from lockorder.detector import Detector, stable_path
from lockorder.wrappers import make_primitives

from .conftest import kinds, nest, run_seq, wait_until


def test_no_locks_no_findings(p):
    assert p.detector.analyze() == []
    assert p.detector.stats()["graph_is_acyclic"]


def test_abba_is_flagged_without_deadlocking(p):
    a = p.Lock()
    b = p.Lock()
    run_seq(nest(a, b), nest(b, a))  # threads never overlap: no deadlock possible
    (f,) = p.detector.analyze()
    assert f.kind == "potential-deadlock" and f.severity == "error"
    assert len(f.edges) == 2
    assert {e["thread"] for e in f.edges} == {"t1", "t2"}
    assert all(e["stack"] for e in f.edges)
    assert f.edges[0]["stack"][0][0].endswith("conftest.py")  # where nest() lives


def test_consistent_order_is_clean(p):
    a = p.Lock()
    b = p.Lock()
    c = p.RLock()
    run_seq(nest(a, b, c), nest(a, c), nest(b, c), nest(a, b))
    assert p.detector.analyze() == []
    assert p.detector.stats()["edges"] == 3


def test_three_lock_cycle(p):
    a = p.Lock()
    b = p.Lock()
    c = p.Lock()
    run_seq(nest(a, b), nest(b, c), nest(c, a))
    (f,) = p.detector.analyze()
    assert f.kind == "potential-deadlock" and len(f.locks) == 3


def test_gate_lock_cycle_is_a_note(p):
    gate = p.Lock()
    a = p.Lock()
    b = p.Lock()
    run_seq(nest(gate, a, b), nest(gate, b, a))
    (f,) = p.detector.analyze()
    assert f.kind == "gated-cycle" and f.severity == "note"
    assert len(f.gates) == 1 and "Lock" in f.gates[0]


def test_gate_only_counts_when_every_path_holds_it(p):
    gate = p.Lock()
    a = p.Lock()
    b = p.Lock()
    run_seq(nest(gate, a, b), nest(gate, b, a), nest(b, a))  # third path has no gate
    assert kinds(p.detector, "warning") == ["potential-deadlock"]


def test_single_thread_cycle_is_flagged_separately(p):
    a = p.Lock()
    b = p.Lock()
    nest(a, b)()
    nest(b, a)()  # same thread did both orders
    (f,) = p.detector.analyze()
    assert f.kind == "single-thread-cycle" and f.severity == "warning"


def test_single_thread_cycle_becomes_error_when_second_thread_repeats_an_edge(p):
    a = p.Lock()
    b = p.Lock()
    nest(a, b)()
    nest(b, a)()
    assert kinds(p.detector) == ["single-thread-cycle"]
    run_seq(nest(b, a))  # no new edge, only a new thread on an old edge
    assert kinds(p.detector) == ["potential-deadlock"]


def test_three_cycle_on_two_threads_is_not_an_error(p):
    a = p.Lock()
    b = p.Lock()
    c = p.Lock()

    def first():
        nest(a, b)()
        nest(b, c)()

    run_seq(first, nest(c, a))
    (f,) = p.detector.analyze()
    assert f.kind == "single-thread-cycle"


def test_trylock_adds_no_edge(p):
    a = p.Lock()
    b = p.Lock()

    def t1():
        with a:
            assert b.acquire(blocking=False)
            b.release()

    def t2():
        with b:
            assert a.acquire(blocking=False)
            a.release()

    run_seq(t1, t2)
    assert p.detector.analyze() == []
    assert p.detector.stats()["edges"] == 0


def test_lock_taken_by_trylock_still_counts_as_held(p):
    a = p.Lock()
    b = p.Lock()

    def t1():
        assert a.acquire(False)
        with b:  # blocking, while holding the try-locked a: edge a -> b
            pass
        a.release()

    run_seq(t1, nest(b, a))
    assert kinds(p.detector) == ["potential-deadlock"]


def test_failed_trylock_leaves_no_trace(p):
    a = p.Lock()
    a.acquire()
    result = []
    run_seq(lambda: result.append(a.acquire(False)))
    assert result == [False]
    a.release()
    assert p.detector.state().held == []


def test_timeout_is_not_an_edge_by_default(p):
    a = p.RLock()
    b = p.RLock()

    def t(first, second):
        def fn():
            with first:
                assert second.acquire(timeout=5)
                second.release()

        return fn

    run_seq(t(a, b), t(b, a))
    assert p.detector.analyze() == []


def test_strict_timeouts_treats_timed_acquire_as_blocking():
    p = make_primitives(Detector(strict_timeouts=True))
    a = p.Lock()
    b = p.Lock()

    def t(first, second):
        def fn():
            with first:
                assert second.acquire(timeout=5)
                second.release()

        return fn

    run_seq(t(a, b), t(b, a))
    assert kinds(p.detector) == ["potential-deadlock"]


def test_reentrant_acquire_adds_no_edge(p):
    r = p.RLock()
    x = p.Lock()

    def fn():
        with r:
            with x:
                with r:  # re-entry while holding x: not an x -> r ordering
                    with r:
                        pass
            assert r._is_owned()
        assert not r._is_owned()

    run_seq(fn, fn)
    assert p.detector.analyze() == []
    assert p.detector.stats()["edges"] == 1
    assert p.detector.state().held == []


def test_lock_released_by_another_thread_is_no_longer_held(p):
    signal = p.Lock()
    x = p.Lock()
    released = threading.Event()

    signal.acquire()  # main "holds" it

    def other():
        signal.release()
        released.set()

    run_seq(other)
    assert released.is_set()
    assert p.detector.state().held == []
    with x:  # would be an edge signal -> x if the stale hold were kept
        pass
    assert p.detector.stats()["edges"] == 0


def test_lock_destroyed_while_held_is_forgotten(p):
    """``lock.acquire(); del lock`` must not look like an outer lock forever."""
    for _ in range(3):
        leaked = p.Lock()
        leaked.acquire()
        del leaked
    a = p.Lock()
    b = p.Lock()
    nest(a, b)()
    nest(b, a)()
    stats = p.detector.stats()
    assert stats["edges"] == 2  # only a -> b and b -> a, nothing from the leaked locks
    assert stats["abandoned_while_held"] == 3
    (f,) = p.detector.analyze()
    assert f.kind == "single-thread-cycle" and f.gates == []
    assert p.detector.state().held == []


def test_lock_held_for_a_long_time_but_still_referenced_is_kept(p):
    outer = p.Lock()
    outer.acquire()
    a = p.Lock()
    with a:
        pass
    assert p.detector.stats()["edges"] == 1 and p.detector.stats()["abandoned_while_held"] == 0
    outer.release()


def test_handoff_is_not_a_self_deadlock(p):
    gate = p.Lock()
    gate.acquire()
    main_state = p.detector.state()
    t = threading.Thread(target=lambda: (wait_until(lambda: main_state.waiting), gate.release()))
    t.start()
    gate.acquire()  # blocks until the other thread releases: a hand-off
    t.join(30)
    gate.release()
    assert p.detector.analyze() == []
    assert p.detector.stats()["lock_handoffs"] == 1
    assert main_state.held == []


def test_real_self_deadlock_is_reported_while_the_thread_is_stuck(p):
    lock = p.Lock()
    caught = []

    def stuck():
        lock.acquire()
        lock.acquire()  # waits for itself
        try:
            lock.release()
            lock.release()
        except RuntimeError as exc:
            caught.append(exc)

    t = threading.Thread(target=stuck, name="stuck", daemon=True)
    t.start()
    wait_until(lambda: p.detector.self_deadlocks)
    (f,) = p.detector.analyze()
    assert f.kind == "self-deadlock" and f.severity == "error"
    assert f.edges[0]["thread"] == "stuck"
    lock.release()  # rescue the thread from the test
    t.join(30)
    assert not t.is_alive()


def test_transfer_between_two_accounts_same_lock_class(p):
    class Account:
        def __init__(self):
            self.lock = p.Lock()  # one creation site: one lock class

    x, y = Account(), Account()

    def transfer(src, dst):
        with src.lock:
            with dst.lock:
                pass

    run_seq(lambda: transfer(x, y), lambda: transfer(y, x))
    (f,) = p.detector.analyze()
    assert f.kind == "potential-deadlock"
    assert "same lock class" in f.title
    assert p.detector.stats()["lock_classes"] == 1
    assert p.detector.stats()["same_class_edges"] == 2


def test_ordered_same_class_nesting_is_only_a_note(p):
    locks = [p.Lock() for _ in range(3)]

    def ordered(i, j):
        lo, hi = sorted((i, j))
        return nest(locks[lo], locks[hi])

    run_seq(ordered(0, 1), ordered(1, 0), ordered(2, 0), ordered(1, 2))
    (f,) = p.detector.analyze()
    assert f.kind == "same-class-nesting" and f.severity == "note"


def test_dining_philosophers(p):
    forks = [p.Lock() for _ in range(5)]
    run_seq(*[nest(forks[i], forks[(i + 1) % 5]) for i in range(5)])
    (f,) = p.detector.analyze()
    assert f.kind == "potential-deadlock" and len(f.edges) == 5


def test_class_mode_generalises_across_instances_and_instance_mode_does_not():
    def scenario(per_instance):
        p = make_primitives(Detector(per_instance=per_instance))

        class Pair:
            def __init__(self):
                self.a = p.Lock()
                self.b = p.Lock()

        one, two = Pair(), Pair()
        run_seq(nest(one.a, one.b), nest(two.b, two.a))  # different objects
        return kinds(p.detector, "warning")

    assert scenario(per_instance=False) == ["potential-deadlock"]
    assert scenario(per_instance=True) == []


def test_per_instance_mode_still_finds_a_real_inversion():
    p = make_primitives(Detector(per_instance=True))
    a, b = p.Lock(), p.Lock()
    run_seq(nest(a, b), nest(b, a))
    assert kinds(p.detector) == ["potential-deadlock"]
    assert p.detector.stats()["mode"] == "per-instance"


def test_condition_wait_reacquire_is_an_ordering(p):
    outer = p.Lock()
    cond = p.Condition()
    go = threading.Event()

    def waiter():
        with outer:
            with cond:
                go.set()
                cond.wait(timeout=30)  # timed: wakes up by notify below

    t = threading.Thread(target=waiter, name="waiter")
    t.start()
    assert go.wait(30)
    with cond:  # can only be entered once the waiter is inside wait()
        cond.notify()
    t.join(30)
    assert not t.is_alive()
    run_seq(nest(cond, outer))  # opposite order on another thread
    assert kinds(p.detector, "warning") == ["potential-deadlock"]


def test_nested_monitor_lockout_is_predicted_from_wait_for(p):
    state = p.Lock()
    cond = p.Condition()
    items = []

    def producer():
        with state:
            with cond:
                items.append(1)
                cond.notify_all()

    def consumer():
        with state:
            with cond:
                cond.wait_for(lambda: items)  # already true: nothing blocks

    run_seq(producer, consumer)
    (f,) = [f for f in p.detector.analyze() if f.severity == "error"]
    assert f.kind == "nested-monitor"
    assert f.edges[0]["thread"] == "t2"


def test_wait_holding_a_lock_is_fine_if_notifier_does_not_need_it(p):
    state = p.Lock()
    cond = p.Condition()
    items = []

    def producer():
        with cond:
            items.append(1)
            cond.notify_all()

    def consumer():
        with state:
            with cond:
                cond.wait_for(lambda: items)

    run_seq(producer, consumer)
    assert kinds(p.detector, "warning") == []


def test_condition_built_on_an_instrumented_plain_lock(p):
    lock = p.Lock()
    cond = p.Condition(lock)
    seen = []
    ready = threading.Event()

    def waiter():
        with cond:
            ready.set()
            seen.append(cond.wait(timeout=30))

    t = threading.Thread(target=waiter)
    t.start()
    assert ready.wait(30)
    with cond:
        cond.notify()
    t.join(30)
    assert seen == [True]
    assert not lock.locked()
    assert p.detector.analyze() == []


def test_bare_semaphore_acquire_is_not_treated_as_held(p):
    sem = p.Semaphore(0)
    x = p.Lock()

    def consumer():
        sem.acquire()  # a signal: never released by this thread
        with x:
            pass

    sem.release()
    run_seq(consumer, nest(x, sem) if False else (lambda: None))
    assert p.detector.stats()["edges"] == 0
    assert p.detector.analyze() == []


def test_semaphore_as_context_manager_is_treated_as_a_mutex(p):
    s1 = p.Semaphore(1)
    s2 = p.BoundedSemaphore(1)
    run_seq(nest(s1, s2), nest(s2, s1))
    assert kinds(p.detector) == ["potential-deadlock"]
    assert p.detector.state().held == []


def test_blocking_on_semaphore_while_holding_a_lock_is_an_edge(p):
    lock = p.Lock()
    sem = p.Semaphore(1)

    def holder():
        with lock:
            sem.acquire()
            sem.release()

    run_seq(holder, nest(sem, lock))
    assert kinds(p.detector) == ["potential-deadlock"]


def test_set_class_splits_locks_from_one_factory(p):
    def make():
        return p.Lock()

    a, b = make(), make()
    assert a._key == b._key
    p.detector.set_class(a, "accounts")
    p.detector.set_class(b, "audit-log")
    run_seq(nest(a, b), nest(b, a))
    (f,) = p.detector.analyze()
    assert f.kind == "potential-deadlock"
    assert any("accounts" in name for name in f.locks)
    with pytest.raises(ValueError):
        p.detector.set_class(a, "")
    with pytest.raises(TypeError):
        p.detector.set_class(object(), "x")


def test_fingerprint_is_stable_and_rotation_independent():
    def fp(order):
        p = make_primitives(Detector())
        a = p.Lock()
        b = p.Lock()
        pairs = [nest(a, b), nest(b, a)]
        run_seq(*(pairs if order else pairs[::-1]))
        return p.detector.analyze()[0].fingerprint

    # Same two creation sites inside fp(): same fingerprint either way round.
    assert fp(True) == fp(False)
    assert len(fp(True)) == 16


def test_analyze_is_cached_until_something_changes(p):
    a, b = p.Lock(), p.Lock()
    run_seq(nest(a, b))
    first = p.detector.analyze()
    version = p.detector.version
    run_seq(nest(a, b))  # same chain, new thread: adds a context
    assert p.detector.version > version
    assert first == [] and p.detector.analyze() == []


def test_stack_depth_limits_frames():
    p = make_primitives(Detector(stack_depth=2))
    a, b = p.Lock(), p.Lock()
    run_seq(nest(a, b), nest(b, a))
    for e in p.detector.analyze()[0].edges:
        assert 1 <= len(e["stack"]) <= 2


def test_invalid_detector_options():
    with pytest.raises(ValueError):
        Detector(stack_depth=0)
    with pytest.raises(ValueError):
        Detector(max_nodes=0)


def test_node_limit_makes_extra_locks_untracked():
    p = make_primitives(Detector(per_instance=True, max_nodes=2))
    locks = [p.Lock() for _ in range(5)]
    assert [lk._key is None for lk in locks] == [False, False, True, True, True]
    run_seq(nest(*locks))  # still works as a lock, just not in the graph
    assert p.detector.stats()["untracked_locks"] == 3


def test_detector_mutex_is_a_raw_lock_not_an_instrumented_one(p):
    assert type(p.detector._mu) is type(_thread.allocate_lock())


def test_busy_thread_does_not_reenter_the_detector(p):
    """What happens when a finaliser takes locks while the detector is busy."""
    a, b = p.Lock(), p.Lock()
    st = p.detector.state()
    st.busy = True
    try:
        with a:
            with b:  # must not try to take the detector mutex again
                pass
        late = p.Lock()  # created while busy: left untracked
        assert p.detector.analyze() == []
    finally:
        st.busy = False
    assert late._key is None
    assert p.detector.stats()["edges"] == 0
    with late:
        pass


def test_lock_taken_in_a_finaliser_during_gc(p):
    a, b = p.Lock(), p.Lock()
    inner = p.Lock()
    log = []

    class Noisy:
        def __del__(self):
            with inner:
                log.append("finalised")

    def churn():
        for _ in range(200):
            x = Noisy()
            x.me = x  # reference cycle: collected by the garbage collector
            del x
            with a:
                with b:
                    gc.collect()

    run_seq(churn, timeout=60)
    assert len(log) == 200
    assert kinds(p.detector, "warning") == []


def test_many_threads_hammering_consistent_order(p):
    a, b, c = p.Lock(), p.RLock(), p.Lock()
    n_threads, rounds = 8, 300
    start = threading.Barrier(n_threads)
    counter = [0]

    def worker():
        start.wait(30)
        for _ in range(rounds):
            with a:
                with b:
                    with c:
                        counter[0] += 1

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
        assert not t.is_alive()
    assert counter[0] == n_threads * rounds  # the locks still exclude properly
    assert p.detector.analyze() == []
    assert p.detector.stats()["edges"] == 3
    for st in p.detector._states.values():
        assert st.held == []


def test_contexts_per_edge_are_bounded(p):
    a, b = p.Lock(), p.Lock()
    run_seq(*[nest(a, b) for _ in range(40)])
    (info,) = p.detector.edges.values()
    assert sum(len(v) for v in info.contexts.values()) <= 8


def test_to_dict_has_nodes_edges_and_stats(p):
    a, b = p.Lock(), p.Lock()
    run_seq(nest(a, b), nest(b, a))
    d = p.detector.to_dict()
    assert d["stats"]["locks_created"] == 2
    assert d["stats"]["cycles"] == 1
    assert len(d["nodes"]) == 2 and len(d["edges"]) == 2
    assert d["edges"][0]["first_stack"]


def test_stable_path_handles_windows_and_site_packages():
    assert stable_path(r"C:\venv\Lib\site-packages\pkg\mod.py") == "pkg/mod.py"
    assert stable_path("/usr/lib/python3/dist-packages/pkg/mod.py") == "pkg/mod.py"
    assert stable_path("/somewhere/else/deep/a/b/c.py") == "a/b/c.py"
