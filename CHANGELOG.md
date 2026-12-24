# Changelog

## 0.1.0 (2026-12-24)

First version.

- Instrumented `threading.Lock`, `RLock`, `Condition`, `Semaphore` and
  `BoundedSemaphore`, installed with `lockorder.install()`, `lockorder run`
  or the pytest plugin (`--lockorder`), and removed again with `uninstall()`.
- Lock-order graph keyed by lock class (creation site), with a per-instance
  mode. Incremental cycle detection (Pearce-Kelly dynamic topological order).
- Findings: potential deadlock, single-thread cycle, cycle guarded by a gate
  lock, same-class nesting, self-deadlock, nested monitor lockout.
- Try-locks and timed acquires add no edge (`--strict-timeouts` changes that
  for timeouts).
- Watchdog for real deadlocks: wait-for graph, thread dump, exit code 3.
- Separate experimental mode for `asyncio.Lock` (`lockorder.aio`).
- Approximate static scan of nested `with` statements (`lockorder static`).
- Reports: terminal text, JSON, SARIF 2.1.0, self-contained HTML with the
  graph as inline SVG. Baseline file for accepted findings.
