# Walkthrough

This file explains every source file and the important functions in plain
English. It is written so that I can explain the project in an interview
without the code in front of me.

## The one idea

A deadlock needs bad luck with timing, so tests almost never hit it. But the
*cause* of a deadlock is visible on every run: two pieces of code take the
same two locks in opposite orders. So do not wait for the deadlock. Record
the order in which locks are taken, as a graph, and look for a cycle.

* Thread holds A and takes B: draw an arrow **A → B**.
* Some other code holds B and takes A: draw **B → A**.
* A → B → A is a cycle. That is a potential deadlock, found on a run where
  nothing went wrong.

Everything else in the project is there to make that idea correct (fewer
false alarms), cheap (small overhead) and safe (the tool must not deadlock
itself).

## 1. `graph.py`: the lock-order graph (read this first)

`OrderGraph` is a directed graph with **online cycle detection**. It knows
nothing about threads; nodes are just hashable keys.

### `add_edge(a, b)`

Returns `None` normally, or a path `[b, ..., a]` if the new edge closes a
cycle.

The cheap way would be: after every new edge, search from `b` to see if `a`
is reachable. That is one full search per edge. Instead the graph keeps a
**topological order** of its nodes (`_ord`: node → position), which is the
Pearce-Kelly algorithm:

* If `a` is already before `b` in the order, the edge agrees with the order
  and cannot close a cycle. Cost: O(1). In a healthy program almost every
  edge is like this (`fast_inserts` counts them).
* If `a` is after `b`, search forward from `b`, but only through nodes whose
  position is before `a`'s. If the search reaches `a`, there is a cycle.
  Otherwise search backward from `a` and re-number just the nodes that were
  touched, so the order is valid again (`_dag_insert`).

An edge that closes a cycle is put into the set `back` and kept out of the
acyclic part, so the order stays valid. That gives a free answer to "is the
graph still acyclic?": `has_cycle` is simply `bool(self.back)`.

One catch I found while testing: once there is a back edge, a later cycle
can use *two* edges that are outside the order, and the fast check would miss
it. So as soon as `back` is not empty, `add_edge` falls back to a plain
search over all edges (`_find_path`). This only costs anything in a program
that already has a finding. `test_cycle_that_needs_two_back_edges_is_found`
covers it, and `test_incremental_detection_matches_brute_force` compares
every insertion against a brute-force search on random graphs.

### `sccs()` and `cycles()`

Only used when the graph is cyclic. `sccs()` is Tarjan's algorithm, written
with an explicit stack so deep graphs cannot overflow Python's recursion
limit. `cycles()` then lists the elementary cycles inside each component by
a depth-first walk that only visits nodes *later* than the start node, so
each cycle is found once, from its earliest node. The number of cycles can
be exponential, so there are two caps (`max_len`, `max_cycles`) and the
result says whether it was cut short.

## 2. `detector.py`: who holds what

### `ThreadState`

One per thread: `held` (the locks it holds, in order), `chains` (a cache,
below), `busy` (a guard flag, below), `waiting` and `cond` (used by the
watchdog). It lives in thread-local storage, so reading it needs no lock.

### `register(lock, kind)`: lock classes

Called when a lock is created. It walks up the stack to the first frame that
is not inside lockorder and uses **file, line and bytecode offset** as the
lock's *class*. All locks created at that spot share one node in the graph.
This is how the kernel's lockdep works, and it is what lets the tool
generalise: if `Account.lock` of one account is taken before `Audit.lock`,
that order is assumed for every account. The bytecode offset tells apart
`a, b = Lock(), Lock()` on one line; a loop or list comprehension runs the
same instruction again, so `[Lock() for _ in range(5)]` is one class.

With `per_instance=True` every lock gets its own node instead.

### `_nested(st, lock)`: the slow path

Called by the wrappers *before* a blocking acquire, when the thread already
holds something. Before, not after: if the acquire then blocks forever, the
order is already recorded.

1. Build the "chain": the classes of all held locks plus the new one. If this
   thread has seen that exact chain before (`st.chains`), return. This is
   lockdep's chain cache; it is why a hot nested acquire costs one tuple
   build and one set lookup.
2. Otherwise take the detector's mutex and add an edge from **every** held
   lock to the new one (`_edge`). For each edge it stores a `Context`: the
   thread and the stack trace, grouped by the *set of locks held at that
   moment* (the lockset). The lockset is what the gate-lock check needs.
3. Two special cases:
   * The new lock **is** one of the held locks and is not re-entrant: a
     thread waiting for itself. This is only recorded as *pending*; if the
     acquire later succeeds, another thread must have released the lock, so
     it was a hand-off and `_handoff` removes the record.
   * The new lock has the **same class** as a held lock (two accounts): the
     class graph cannot hold a self-edge, so the pair goes into a second,
     instance-level graph, `nest`, keyed by lock serial numbers.

Before any of that, `_nested` cleans the held list. Real programs do things
like `lock.acquire(); del lock` (CPython's own lock tests do). Such a lock
can never be released, and if it stayed in the held list every later lock
would look nested inside it. So a held lock whose only remaining reference
is the held list itself (checked with `sys.getrefcount`) is dropped and
counted in `abandoned_while_held`. I found this by running the tool on
CPython's test suite: it produced 118 bogus edges and 15 fake cycles before
the fix.

### Why the detector cannot deadlock itself

* `_mu` is a raw `_thread.allocate_lock()`. It is never instrumented.
* `st.busy` is set while a thread is in the slow path. If anything on that
  thread re-enters lockorder during that time (a garbage-collector finaliser
  that takes a lock, or `threading` internals creating a lock), the call
  sees `busy` and returns without touching `_mu`.
  `test_lock_taken_in_a_finaliser_during_gc` forces exactly this.
* After `os.fork()` the child gets a fresh mutex (`_after_fork`).

### `analyze()`: from graph to findings

Cached by a `version` counter, so calling it after every test is free when
nothing changed.

For each cycle, `_classify` looks for one observation (thread + lockset) per
edge such that:

* all the threads are different, and
* all the locksets are pairwise disjoint.

That is the Goodlock condition. The search is a small backtracking loop with
a step budget.

| Result | Meaning | Severity |
| --- | --- | --- |
| Both conditions can be met | real potential deadlock | error |
| Disjoint, but not enough different threads | `single-thread-cycle` | warning |
| Threads differ, but every choice shares a lock | `gated-cycle` (that shared lock is the gate) | note |

Other findings: `same-class-nesting` (two instances nested, always in a
consistent order: note), `self-deadlock` (a thread still stuck on itself:
error) and `nested-monitor` (see `Condition` below: error).

Fingerprints are a hash of the kind and the lock classes' stable ids (path
relative to the project or to `site-packages`, function, line), rotated so
the same cycle has the same id whichever lock it starts from.

## 3. `wrappers.py`: the instrumented primitives

`make_primitives(det)` returns classes that close over one detector. The
real lock is inside (`self._lk`); the wrapper only does bookkeeping.

### `Lock.acquire`

```
if blocking and thread already holds something: det._nested(...)
if real.acquire(False):          # uncontended: done, no waiting state
    ...
else:
    st.waiting = (self, timeout) # the watchdog can now see who waits
    real.acquire(True, timeout)
self._owner = st; st.held.append(self)
```

Trying non-blocking first keeps the common path short and means `waiting`
is only set when the thread really blocks.

When a timeout is given, the arguments go to the real lock unchanged, so
bad values raise exactly the errors they always did (`ValueError` for a
negative timeout, `OverflowError` for a huge one). `__enter__` and
`__exit__` repeat the body of `acquire` and `release` instead of calling
them: one Python call less on the hottest path.

`release` does the bookkeeping first (clear `_owner`, remove from the
owner's `held`) and then releases the real lock. `_owner` may be another
thread's state, because a plain `Lock` may be released by any thread.

### `RLock`

Keeps its own `_count`. If `self._owner is st` the acquire is a re-entry:
it cannot block and adds no edge. `_release_save` / `_acquire_restore` are
what `Condition.wait()` calls to drop the lock completely and take it back;
taking it back goes through `_nested`, because waking up from `wait()` while
holding another lock is a real ordering.

### `Condition`

Subclass of the real one; the only change to locking is that its default
lock is an instrumented `RLock`. Three small hooks:

* `wait` marks the thread as "in a condition wait" for the watchdog.
* `wait` and `wait_for` with no timeout, called while holding some *other*
  lock, are recorded (`_wait_holding`).
* `notify` keeps, per condition, the intersection of "locks held at every
  notify so far" (`_lo_common`).

If a waiter holds lock L and every notify ever seen was made while holding
L, the notifier can never get in: that is the `nested-monitor` finding.
Hooking `wait_for` matters: it shows the intent to wait even when the
predicate is already true, so the problem is found on a run where nothing
blocked.

### `Semaphore`

A semaphore has no owner, so it is handled carefully: blocking on one while
holding locks adds edges *into* it, but it only counts as *held* when used
as `with sem:`. A bare `acquire()` is usually a signal that some other
thread will release.

### `install()` / `uninstall()`

`install` replaces five names in the `threading` module; `uninstall` puts
back the originals saved at import time. A metaclass makes
`isinstance(raw_lock, threading.Lock)` keep working while installed.

The module-level `__getattr__` at the bottom exists for pickling.
`multiprocessing` pickles `threading.Lock` itself (the callable) when it
starts a manager process, and pickle stores a class as "module + name". So
`lockorder.wrappers.Lock` must resolve: to the installed class in the
parent, and to the original primitive in a child where nothing is installed.
Also found by running real test suites.

## 4. `watchdog.py`: deadlocks that really happen

`Watchdog.check()` builds the **wait-for graph**: thread T waits for lock L
(`st.waiting`), L's owner is thread U (`lock._owner`), so T waits for U. Each
thread waits for at most one lock, so finding a cycle is just following
pointers (`_find_cycle`).

A cycle is only reported when two checks in a row see it with the *same*
waiting tokens. `st.waiting` is a fresh tuple for every acquire call, so
"same token" means "still stuck in the same call". This avoids a false
alarm from a single unlucky snapshot.

`stall_timeout` is the second, optional trigger: a thread blocked on one
lock for longer than N seconds. This catches hangs that are not a lock
cycle, like the nested monitor case.

The loop runs on a thread started with `_thread.start_new_thread` and sleeps
on a raw lock, so the watchdog never appears in the graph it watches.

## 5. `runner.py` and `cli.py`

`run_target` installs the detector, runs the script or module in the same
process with `runpy`, waits for non-daemon threads, and uninstalls. It maps
`SystemExit`, exceptions and Ctrl-C to an exit code.

`cli.py` is argparse with three subcommands. Details worth knowing:

* `split_run_args` cuts the command line at the script name (or after
  `-m MODULE`), so `lockorder run -q -m pytest -q` gives the first `-q` to
  lockorder and the second to pytest.
* `_Parser.error` raises instead of printing argparse's usage dump, so every
  usage error is one line and exit code 2.
* Numeric flags are validated by `_positive_float` / `_int_range` (rejects
  0, negatives, `nan`, `inf`).
* On a real deadlock the watchdog callback writes all reports and calls
  `os._exit(3)`; a normal exit is impossible because the main thread is one
  of the stuck threads.
* The CLI imports nothing that creates locks at import time (`logging`,
  `queue`, ...) before `install()`. A test checks this.

## 6. `report.py` and `html_report.py`

Everything renders from one dictionary, the run document
(`build_document`). `load_document` validates a saved one (size cap, schema,
field types) before it is trusted.

* `render_text`: the terminal report, with source lines read at report time.
* `render_sarif`: SARIF 2.1.0. One rule per finding kind; each edge becomes
  a `threadFlow`, so GitHub code scanning shows both stacks.
* `write_text`: temp file + `os.replace`, `-` for stdout.
* Baseline: a JSON list of fingerprints; `failing()` ignores those.
* `html_report.render_html`: all run data passes through `html.escape`; the
  CSP is `default-src 'none'` plus inline style only; the graph is an inline
  SVG laid out on a circle; tables are wrapped for narrow screens.

## 7. `static.py`

An `ast.NodeVisitor`. For each `with` item whose expression looks like a
lock (declared from `Lock()` in the file, or named like one) it adds edges
from the enclosing `with` items. Entering a nested function or class resets
the held stack. The same `OrderGraph` finds cycles. It follows no calls and
knows no types, which is why every output says "approximate".

## 8. `aio.py`

The same detector with a `ThreadState` per asyncio task instead of per
thread, and an `asyncio.Lock` subclass. Separate detector, no watchdog.

## 9. `pytest_plugin.py`

`pytest_configure` installs; after each test, if the detector's version
changed, `analyze()` runs and any new fingerprint is attributed to that
test; `pytest_sessionfinish` applies the gate and sets the exit status.

## 10. Tests

* `test_graph.py`: the algorithm, including a differential test against
  brute force.
* `test_detector.py`: one test per rule. Threads run one after another
  (`run_seq`), so nothing can deadlock, yet each order is on its own thread.
* `test_watchdog.py`: real deadlocks, forced with a `Barrier`, then undone
  by the test releasing one lock from outside.
* `test_patterns.py`: the ground-truth suite, in child processes.
* `test_wrappers.py`, `test_report.py`, `test_static.py`, `test_cli.py`,
  `test_aio.py`, `test_pytest_plugin.py`.
* Every test has a hang guard (`faulthandler.dump_traceback_later`), and
  nothing depends on `sleep` for ordering.

## Likely interview questions

**1. How can you find a deadlock that did not happen?**
A deadlock needs four things at once (Coffman): mutual exclusion, hold and
wait, no preemption, and a circular wait. Locks give the first three all the
time. The only missing piece is the circular wait, and that needs a cycle in
the order locks are taken. The order is visible on every run, the unlucky
timing is not. So I record the order and look for the cycle. In my
measurements the seven buggy example programs deadlocked on their own in 0
of 1,400 plain runs, and were flagged in every one of 1,400 detector runs.
With the thread switch interval cut to one microsecond the same programs
deadlocked in 806 of 1,400 runs, so the bugs are real.

**2. Why key the graph by creation site and not by lock object?**
Tests use few objects; production uses many. If the test locks account 1
then the audit log, and other code locks the audit log then account 2, a
per-object graph sees no cycle, but the bug is real for any shared account.
Classes also keep the graph small. The price is false positives when two
locks from one site are really independent; `set_class()` and
`--per-instance` exist for that, and the README says so.

**3. What is a gate lock and why does it matter?**
If both conflicting paths run while holding the same outer lock G, they can
never run at the same time, so the cycle cannot become a deadlock. A plain
cycle check reports it anyway. I store, for every edge, the set of locks
held when it was seen, and only report a cycle as an error if I can pick one
observation per edge with pairwise disjoint locksets and different threads.
In class mode the gate is compared by class, which can be wrong if the two
threads hold different instances; gated cycles are therefore still shown, as
notes.

**4. How do you make sure the detector does not deadlock or slow everything
down?**
Its own mutex is a raw lock that is never instrumented, and a per-thread
`busy` flag stops re-entry. The fast path takes no detector lock at all: it
appends to a thread-local list. The mutex is only taken the first time a
thread sees a new chain of locks. Measured cost is in the README: an
uncontended acquire and release went from about 46 ns to about 228 ns,
because a Python-level method call replaces a C call. Real test suites ran
2% to 11% slower.

**5. What does it miss?**
Anything it did not see: locks created before `install()`, code paths the
run did not execute, locks inside C extensions, the GIL, child processes and
`multiprocessing` locks. It also does not know which threads can never run
at the same time, so it can flag a cycle between a thread that always
finishes before the other starts. And for two locks of the same class it
only reports an inversion when the run exercised both directions.
