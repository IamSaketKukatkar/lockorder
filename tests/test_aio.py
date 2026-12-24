from __future__ import annotations

import asyncio

from lockorder import aio
from lockorder.detector import Detector

from .conftest import kinds


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


def test_asyncio_abba_is_flagged_without_deadlocking():
    det = Detector()
    Lock = aio.make_lock_class(det)

    async def main():
        a = Lock()
        b = Lock()

        async def nest(x, y):
            async with x:
                async with y:
                    await asyncio.sleep(0)

        await asyncio.create_task(nest(a, b), name="first")  # finishes before the next starts
        await asyncio.create_task(nest(b, a), name="second")

    run(main())
    (f,) = det.analyze()
    assert f.kind == "potential-deadlock"
    assert {e["thread"] for e in f.edges} == {"task first", "task second"}


def test_asyncio_consistent_order_and_contention_are_clean():
    det = Detector()
    Lock = aio.make_lock_class(det)
    order = []

    async def main():
        a = Lock()
        b = Lock()

        async def worker(i):
            async with a:
                await asyncio.sleep(0)  # others queue up on a
                async with b:
                    order.append(i)

        await asyncio.gather(*(worker(i) for i in range(5)))
        assert not a.locked() and not b.locked()

    run(main())
    assert sorted(order) == list(range(5))
    assert det.analyze() == []
    assert det.stats()["edges"] == 1


def test_asyncio_single_task_cycle_is_a_warning():
    det = Detector()
    Lock = aio.make_lock_class(det)

    async def main():
        a = Lock()
        b = Lock()
        async with a:
            async with b:
                pass
        async with b:
            async with a:
                pass

    run(main())
    assert kinds(det) == ["single-thread-cycle"]


def test_cancelled_waiter_leaves_clean_state():
    det = Detector()
    Lock = aio.make_lock_class(det)

    async def main():
        a = Lock()
        await a.acquire()
        waiter = asyncio.create_task(a.acquire())
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        a.release()
        assert not a.locked()

    run(main())
    assert det.analyze() == []


def test_install_and_uninstall():
    original = asyncio.Lock
    det = aio.install()
    try:
        assert asyncio.Lock is not original and aio.install() is det
        assert issubclass(asyncio.Lock, original)
    finally:
        assert aio.uninstall() is det
    assert asyncio.Lock is original and asyncio.locks.Lock is original
    assert aio.uninstall() is None
