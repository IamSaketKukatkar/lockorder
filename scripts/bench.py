"""Measure what the instrumentation costs.

    python scripts/bench.py                 # everything, prints a table
    python scripts/bench.py --json out.json

Two kinds of measurement:

* **Micro**: the cost of one uncontended acquire+release, in nanoseconds, for
  the real primitive and for the instrumented one, measured in the same
  process on the same loop. The empty-loop cost is subtracted.
* **Workloads**: three small but realistic threaded programs (a
  producer/consumer queue, a thread pool, logging from several threads). Each
  is run in a fresh child process, with and without the detector installed,
  several times; the median wall time is reported.

Numbers depend on the machine and the Python version. The README states which
machine the published numbers came from.
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import subprocess
import sys
import time

MICRO_LOOPS = 500_000
REPEATS = 7


# ---------------------------------------------------------------------- micro


def _time_loop(fn, loops: int) -> float:
    """Best-of-REPEATS nanoseconds per call of ``fn(loops)``'s inner step."""
    best = float("inf")
    for _ in range(REPEATS):
        t0 = time.perf_counter_ns()
        fn(loops)
        best = min(best, (time.perf_counter_ns() - t0) / loops)
    return best


def micro() -> list[dict]:
    import _thread
    import threading

    from lockorder.detector import Detector
    from lockorder.wrappers import make_primitives

    prims = make_primitives(Detector())

    def empty(n):
        for _ in range(n):
            pass

    def with_one(lock):
        def run(n):
            for _ in range(n):
                with lock:
                    pass

        return run

    def acquire_release(lock):
        def run(n):
            acquire, release = lock.acquire, lock.release
            for _ in range(n):
                acquire()
                release()

        return run

    def with_nested(outer, inner):
        def run(n):
            for _ in range(n):
                with outer:
                    with inner:
                        pass

        return run

    def create(factory):
        def run(n):
            for _ in range(n):
                factory()

        return run

    base = _time_loop(empty, MICRO_LOOPS)
    cases = [
        ("Lock: with lock", with_one(_thread.allocate_lock()), with_one(prims.Lock())),
        (
            "Lock: acquire() + release()",
            acquire_release(_thread.allocate_lock()),
            acquire_release(prims.Lock()),
        ),
        ("RLock: with lock", with_one(threading.RLock()), with_one(prims.RLock())),
        (
            "two Locks nested (order already known)",
            with_nested(_thread.allocate_lock(), _thread.allocate_lock()),
            with_nested(prims.Lock(), prims.Lock()),
        ),
        ("create a Lock", create(_thread.allocate_lock), create(prims.Lock)),
    ]
    rows = []
    for name, raw_fn, wrapped_fn in cases:
        loops = MICRO_LOOPS // 5 if name.startswith("create") else MICRO_LOOPS
        raw = max(_time_loop(raw_fn, loops) - base, 0.1)
        wrapped = max(_time_loop(wrapped_fn, loops) - base, 0.1)
        rows.append(
            {
                "case": name,
                "plain_ns": round(raw, 1),
                "lockorder_ns": round(wrapped, 1),
                "added_ns": round(wrapped - raw, 1),
                "ratio": round(wrapped / raw, 1),
            }
        )
    return rows


# ------------------------------------------------------------------ workloads


def workload_queue() -> None:
    import queue
    import threading

    q: queue.Queue = queue.Queue(maxsize=256)
    producers, consumers, per_producer = 4, 4, 25_000
    done = object()

    def produce():
        for i in range(per_producer):
            q.put(i)

    def consume():
        while q.get() is not done:
            pass

    cs = [threading.Thread(target=consume) for _ in range(consumers)]
    ps = [threading.Thread(target=produce) for _ in range(producers)]
    for t in cs + ps:
        t.start()
    for t in ps:
        t.join()
    for _ in cs:
        q.put(done)
    for t in cs:
        t.join()


def workload_pool() -> None:
    import concurrent.futures

    def task(i):
        return i * i

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        total = sum(pool.map(task, range(20_000)))
    assert total > 0


def workload_logging() -> None:
    import io
    import logging
    import threading

    logger = logging.getLogger("bench")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(logging.StreamHandler(io.StringIO()))

    def chatter(n):
        for i in range(10_000):
            logger.info("worker %d message %d", n, i)

    threads = [threading.Thread(target=chatter, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


WORKLOADS = {
    "queue: 4 producers, 4 consumers, 100k items": workload_queue,
    "thread pool: 8 workers, 20k tiny tasks": workload_pool,
    "logging: 8 threads, 80k records": workload_logging,
}


def _child(name: str, mode: str) -> None:
    """Run one workload once and print its wall time in seconds."""
    det = None
    if mode == "lockorder":
        import lockorder

        det = lockorder.install()  # before the workload imports queue/logging
    t0 = time.perf_counter()
    WORKLOADS[name]()
    elapsed = time.perf_counter() - t0
    stats = det.stats() if det is not None else {}
    print(json.dumps({"seconds": elapsed, "stats": stats}))


def workloads(repeats: int) -> list[dict]:
    rows = []
    for name in WORKLOADS:
        times: dict[str, list[float]] = {"plain": [], "lockorder": []}
        stats = {}
        for _ in range(repeats):
            for mode in ("plain", "lockorder"):  # alternate, so drift hits both equally
                out = subprocess.run(  # noqa: S603 - fixed argv
                    [sys.executable, __file__, "--child", name, "--mode", mode],
                    capture_output=True,
                    text=True,
                    timeout=600,
                    check=True,
                ).stdout
                data = json.loads(out.strip().splitlines()[-1])
                times[mode].append(data["seconds"])
                if mode == "lockorder":
                    stats = data["stats"]
        plain = statistics.median(times["plain"])
        wrapped = statistics.median(times["lockorder"])
        rows.append(
            {
                "workload": name,
                "repeats": repeats,
                "plain_s": round(plain, 3),
                "plain_min_max": [round(min(times["plain"]), 3), round(max(times["plain"]), 3)],
                "lockorder_s": round(wrapped, 3),
                "lockorder_min_max": [
                    round(min(times["lockorder"]), 3),
                    round(max(times["lockorder"]), 3),
                ],
                "slowdown": round(wrapped / plain, 2),
                "locks_created": stats.get("locks_created"),
                "edges": stats.get("edges"),
            }
        )
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="lockorder overhead benchmark")
    ap.add_argument("--child", help=argparse.SUPPRESS)
    ap.add_argument(
        "--mode", choices=("plain", "lockorder"), default="plain", help=argparse.SUPPRESS
    )
    ap.add_argument("--repeats", type=int, default=7, help="runs per workload and mode (default 7)")
    ap.add_argument("--json", help="also write the numbers to this file")
    ns = ap.parse_args()
    if ns.child:
        _child(ns.child, ns.mode)
        return 0
    if ns.repeats < 1:
        ap.error("--repeats must be at least 1")

    print(f"Python {platform.python_version()} on {platform.platform()}")
    print(f"\nMicro (best of {REPEATS} runs of {MICRO_LOOPS:,} iterations, loop cost removed)")
    print(f"  {'case':42} {'plain':>9} {'lockorder':>10} {'added':>9} {'ratio':>6}")
    m = micro()
    for r in m:
        print(
            f"  {r['case']:42} {r['plain_ns']:7.1f}ns {r['lockorder_ns']:8.1f}ns "
            f"{r['added_ns']:7.1f}ns {r['ratio']:5.1f}x"
        )
    print(f"\nWorkloads (median of {ns.repeats} fresh processes each)")
    print(f"  {'workload':46} {'plain':>8} {'lockorder':>10} {'slowdown':>9}")
    w = workloads(ns.repeats)
    for r in w:
        line = f"  {r['workload']:46} {r['plain_s']:7.3f}s {r['lockorder_s']:9.3f}s"
        print(f"{line} {r['slowdown']:8.2f}x")
    if ns.json:
        with open(ns.json, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "python": platform.python_version(),
                    "platform": platform.platform(),
                    "micro": m,
                    "workloads": w,
                },
                fh,
                indent=2,
            )
            fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
