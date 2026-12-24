# lockorder

![CI](https://github.com/IamSaketKukatkar/lockorder/actions/workflows/ci.yml/badge.svg)

**Find deadlocks in threaded Python code before they happen.**

A deadlock needs unlucky timing, so tests almost never hit it. But the cause,
two code paths taking the same locks in opposite orders, is visible on every
run. lockorder watches the order in which your threads take locks during one
normal test run, and reports any order that *could* deadlock, with the stack
trace of each side. It is the idea behind the Linux kernel's lockdep and
ThreadSanitizer's deadlock detector, for Python's `threading` module.

No dependencies. Python 3.11 or newer.

## Headline result

Measured on 2026-12-24 (Apple M5, macOS 26.6, CPython 3.12.16):

* **Ground truth: 7 of 7 deadlock bugs flagged, 0 of 8 safe programs
  flagged**, in every one of 200 runs each. In those 3,000 detector runs the
  program never actually hung.
* **The same 7 buggy programs, run 200 times each with plain Python,
  deadlocked 0 times out of 1,400.** A test suite would call them healthy.
  (They are real: with thread switches made more frequent, the same files deadlocked in 806 of 1,400 runs.)
* **Real code: 16 test suites** (10 CPython standard-library test modules and
  6 popular packages), 67,906 locks created, 77 lock-order edges, **3 cycles
  reported**. Checked by hand: 1 genuine order inversion, 1 false positive,
  1 harmless note. See [Results on real code](#results-on-real-code).

## Why this exists

Deadlocks are the worst kind of bug to test for:

* The program works thousands of times, then hangs once in production.
* When it hangs there is no exception and no stack trace.
* Running the test again makes the problem disappear.

Every deadlock between locks needs a *circular wait*: thread 1 holds A and
wants B, while thread 2 holds B and wants A. The circle can only form if the
code takes A-then-B in one place and B-then-A in another. That ordering
mistake is there on every run, even when the timing is kind. So instead of
waiting for the hang, lockorder records "B was taken while holding A" as an
arrow A → B, and looks for a loop in the arrows.

## Quick start

```sh
pip install -e .            # from a clone of this repository

lockorder run my_script.py              # run a script under the detector
lockorder run -m pytest tests/          # or a module, like python -m
pytest -p lockorder.pytest_plugin --lockorder   # or as a pytest plugin
lockorder static src/                   # approximate scan, runs nothing
```

`lockorder run` is the best way to use it, because the detector is installed
before your code is imported. Everything after the script name (or after
`-m module`) is passed to your program.

From Python:

```python
import lockorder

lockorder.install()  # as early as possible
import my_app  # locks created from here on are tracked

my_app.run_tests()

detector = lockorder.uninstall()
for finding in detector.analyze():
    print(finding.severity, finding.title)
```

Useful options of `lockorder run` (see `lockorder run --help` for all):

| Option | Meaning |
| --- | --- |
| `--json FILE`, `--sarif FILE`, `--html FILE` | write reports (`-` means stdout for JSON and SARIF) |
| `--fail-on error\|warning\|note\|never` | lowest severity that makes the exit code 1 (default `warning`) |
| `--baseline FILE` / `--update-baseline FILE` | accept known findings, fail only on new ones |
| `--per-instance` | one graph node per lock object instead of per creation site |
| `--strict-timeouts` | treat `acquire(timeout=...)` like a blocking acquire |
| `--stall-timeout SECONDS` | also stop if a thread waits this long for one lock |
| `--no-watchdog` | do not watch for deadlocks that really happen |

The pytest plugin has the same switches with a `--lockorder-` prefix
(`--lockorder-fail-on`, `--lockorder-baseline`, `--lockorder-json`, ...). It
fails the session when a finding appears and names the first test that
showed it.

## A real example run

`examples/patterns/d_abba.py` has two threads. One takes lock `a` then `b`,
the other takes `b` then `a`, 200 times each. It finished normally; this is
the actual output from 2026-12-24 (also saved in `examples/demo/` as text,
JSON, SARIF and HTML):

```text
$ lockorder run examples/patterns/d_abba.py
lockorder: 4 locks created in 3 lock classes, 2 order edges, 0 same-class nestings, 3 threads
Findings: 1 error, 0 warning, 0 note

1. [ERROR] Potential deadlock: lock-order inversion between 2 lock classes
   id 1881215a7b002aec  kind potential-deadlock
   Different threads took these locks in conflicting orders, and no common
   outer lock protects them. If the threads interleave at the wrong moment,
   each ends up holding one lock and waiting for the next, forever. Cycle:
   patterns/d_abba.py:5 in <module> (Lock) -> patterns/d_abba.py:6 in <module>
   (Lock) -> patterns/d_abba.py:5 in <module> (Lock)
   step 1: thread 'Thread-1 (forward)' took
           patterns/d_abba.py:6 in <module> (Lock)
           while holding patterns/d_abba.py:5 in <module> (Lock)
             at patterns/d_abba.py:13 in forward
                with b:
             at python3.12/threading.py:1012 in run
                self._target(*self._args, **self._kwargs)
             ...
   step 2: thread 'Thread-2 (backward)' took
           patterns/d_abba.py:5 in <module> (Lock)
           while holding patterns/d_abba.py:6 in <module> (Lock)
             at patterns/d_abba.py:20 in backward
                with a:
             ...

FAILED: 1 finding(s) at severity 'warning' or above.
finished without deadlocking this time
```

The last line is printed by the program itself. It did not deadlock, and the
bug was still found. (Two stack frames per step are cut here for space.)

## Results

All numbers below are from runs I did on 2026-12-24 on one machine: Apple M5,
10 cores, 16 GB, macOS 26.6, CPython 3.12.16. Other jobs were running on the
machine at the same time, so timings are rough. The raw results are in
`examples/results/` and `examples/realworld/results/`.

### Ground truth: 15 small programs

`examples/patterns/` has 7 programs with a known deadlock bug and 8 programs
that look similar but are safe. `scripts/groundtruth.py` ran each one 200
times under the detector, and each buggy one 200 times with plain Python
(a run that does not finish in 3 seconds counts as a deadlock).

```sh
python scripts/groundtruth.py --detector-runs 200 --plain-runs 200 --stress-runs 200 --timeout 3
```

| Program | Truth | Flagged by lockorder | Plain Python deadlocked | Plain, 1 µs switch interval |
| --- | --- | ---: | ---: | ---: |
| AB/BA | bug | 200 / 200 | 0 / 200 | 86 / 200 |
| three-lock cycle | bug | 200 / 200 | 0 / 200 | 97 / 200 |
| dining philosophers | bug | 200 / 200 | 0 / 200 | 66 / 200 |
| transfer(a, b) vs transfer(b, a) | bug | 200 / 200 | 0 / 200 | 186 / 200 |
| AB/BA with RLocks | bug | 200 / 200 | 0 / 200 | 177 / 200 |
| binary semaphores used as mutexes | bug | 200 / 200 | 0 / 200 | 192 / 200 |
| Condition misuse (nested monitor) | bug | 200 / 200 | 0 / 200 | 2 / 200 |
| consistent order | safe | 0 / 200 | | |
| gate lock | safe | 0 / 200 | | |
| trylock with backoff | safe | 0 / 200 | | |
| timeout with retry | safe | 0 / 200 | | |
| re-entrant RLock | safe | 0 / 200 | | |
| transfer with ordered locks | safe | 0 / 200 | | |
| Condition / Queue / Event producer-consumer | safe | 0 / 200 | | |
| lock released by another thread | safe | 0 / 200 | | |

Confusion matrix:

|  | flagged | not flagged |
| --- | ---: | ---: |
| has a deadlock bug | 7 | 0 |
| safe | 0 | 8 |

How to read this honestly:

* I wrote these programs and I wrote the detector, so a perfect score here
  shows the rules work as designed. It is not a false-positive rate for real
  code. That is what the next section is for.
* Plain Python never hung because CPython switches threads only every 5 ms
  and these critical sections are tiny, so one thread usually finishes before
  the other starts. The last column runs the same files with
  `sys.setswitchinterval(1e-6)` to show the bugs are real.
  The Condition example hung only 2 times even then, because it needs the
  consumer thread to start before the producer; with the two
  `threading.Thread` lines swapped in a scratch copy it hung 10 times out
  of 10.
* None of the 3,000 detector runs hung, so every report came from the order
  graph and not from the watchdog.

The static mode (`lockorder static examples/patterns`) is much weaker, as
expected: it flags 2 of the 7 bugs and 1 of the 8 safe programs (the gate
lock). On the whole CPython 3.12 standard library (1,119 files) it found 70
lock-like names, 2 nesting orders and no conflicts.

### Results on real code

`scripts/realworld.py` ran 16 real test suites twice: with plain Python and
under `lockorder run`. Details, versions and how to reproduce are in
[examples/realworld/README.md](examples/realworld/README.md).

| Target | Locks | Order edges | Cycles | Findings |
| --- | ---: | ---: | ---: | --- |
| stdlib `test_queue` | 838 | 0 | 0 | none |
| stdlib `test_logging` | 909 | 8 | 1 | 1 error, 1 note |
| stdlib `test_socketserver` | 1,129 | 0 | 0 | none |
| stdlib `test_concurrent_futures` | 60,528 | 22 | 0 | 1 note |
| stdlib `test_sqlite3` | 6 | 0 | 0 | none |
| stdlib `test_threading` (lock, condition, semaphore, event, barrier, timer classes) | 223 | 5 | 0 | none |
| stdlib `test_sched` | 18 | 1 | 0 | none |
| stdlib `test_httpservers` | 159 | 0 | 0 | none |
| stdlib `test_urllib2_localnet` | 73 | 0 | 0 | none |
| stdlib `test_xmlrpc` | 138 | 0 | 0 | none |
| cachetools 8.0.5 | 205 | 4 | 0 | none |
| prometheus_client 0.27.0 | 1,836 | 7 | 0 | none |
| waitress 3.0.2 | 505 | 2 | 0 | none |
| tqdm (commit `58cfdc6`) | 305 | 19 | 1 | 1 warning |
| diskcache 5.6.3 | 82 | 1 | 0 | none |
| rich 15.1.0 | 952 | 8 | 1 | 2 notes |
| **Total** | **67,906** | **77** | **3** | 1 error, 1 warning, 4 notes |

Every finding was checked by hand:

| Finding | Verdict |
| --- | --- |
| `test_logging`, error | **Genuine order inversion.** Two locks inside the `logging` package were taken in both orders by different threads, and both orders are in the source. I make no claim here about whether it matters in a real program. |
| tqdm, warning | **Tool false positive.** Two different `logging.Handler` objects were merged into one lock class because every handler creates its lock on the same line, and one of the two orders only exists because a tqdm test leaves a global lock held at the end of the session. `--per-instance` reports nothing. |
| rich, note (gated cycle) | **Harmless as exercised.** A parent `Layout` and its child share a lock class, all on one thread. |
| 3 notes (same-class nesting) | **Harmless.** For example `concurrent.futures` nests 5,296 pairs of future locks, always sorted by `id()` first. |

So on this set: **14 of 16 suites pass the default gate cleanly, one fails
for a genuine inversion and one fails for a false positive.** The measured
false-positive rate is 1 false warning in 16 suites.

All 16 suites gave the same test results with and without the detector
(three of them have a few tests that fail on this machine either way; the
table in `examples/realworld/` says which).

Running real code also found bugs in lockorder itself, which are now fixed
and tested: locks that are acquired and then thrown away used to stay "held"
forever (118 bogus edges and 15 fake cycles in CPython's lock tests), and
the wrapper classes could not be pickled by `multiprocessing`.

### Cost

`scripts/bench.py`, CPython 3.12.16, best of 7 runs of 500,000 iterations,
empty-loop cost removed:

| Operation (uncontended) | Plain | With lockorder | Added |
| --- | ---: | ---: | ---: |
| `with lock:` on a Lock | 93 ns | 293 ns | +200 ns (3.2x) |
| `lock.acquire(); lock.release()` | 46 ns | 228 ns | +182 ns (5.0x) |
| `with rlock:` on an RLock | 94 ns | 354 ns | +259 ns (3.7x) |
| two Locks nested (order already known) | 202 ns | 786 ns | +584 ns (3.9x) |
| create a Lock | 76 ns | 843 ns | +767 ns (11.1x) |

Three small threaded workloads, median of 9 fresh processes each:

| Workload | Plain | With lockorder | Slowdown |
| --- | ---: | ---: | ---: |
| queue: 4 producers, 4 consumers, 100k items | 0.123 s | 0.195 s | 1.59x |
| thread pool: 8 workers, 20k tiny tasks | 0.137 s | 0.227 s | 1.65x |
| logging: 8 threads, 80k records | 0.927 s | 0.988 s | 1.07x |

Wall time of real test suites, median of 5 runs each:

| Suite | Plain | With lockorder | Change |
| --- | ---: | ---: | ---: |
| stdlib `test_queue` (54 tests) | 7.96 s | 8.27 s | +3.9% |
| stdlib `test_threading` classes (145 tests) | 11.26 s | 11.47 s | +1.9% |
| cachetools (500 tests) | 1.74 s | 1.93 s | +10.9% |
| prometheus_client (539 tests) | 8.81 s | 8.68 s | -1.5% (noise) |

The absolute numbers moved a lot with machine load between runs (an earlier
run on a busier machine measured 75 ns and 394 ns for acquire + release); the
ratios stayed between 3x and 6x for lock operations.

In short: a lock operation gets a few times slower, because a Python method
now wraps what used to be one C call. That adds a few hundred nanoseconds
per operation. Lock-heavy toy workloads ran 1.1x to 1.7x slower, and real
test suites, which mostly wait on I/O and sleeps, ran 2% to 11% slower. This
is a tool for test runs, not for production.

## How it works

1. **Wrap the locks.** `lockorder.install()` replaces `threading.Lock`,
   `RLock`, `Condition`, `Semaphore` and `BoundedSemaphore` with wrappers
   that hold the real lock inside. `uninstall()` puts the originals back.
2. **Remember what each thread holds.** Each thread has a list of the locks
   it holds right now.
3. **Draw arrows.** When a thread that holds A asks for B, the detector adds
   the arrow A → B to one global graph and saves the stack trace the first
   time. This happens *before* the thread waits, so the order is recorded
   even if the acquire then blocks forever.
4. **Group locks into classes.** A graph node is not one lock object. It is
   the place in the code where the lock was created (file, line and position
   in the line). All `Account` objects share one node. So an order learned on
   accounts 1 and 2 applies to every pair of accounts, and the graph stays
   small. This is lockdep's "lock class" idea.
5. **Look for a loop as arrows arrive.** The graph keeps a topological order
   of its nodes (the Pearce-Kelly algorithm). A new arrow that agrees with
   the order costs nothing. One that disagrees triggers a search of only the
   nodes between its two ends, and either the order is repaired or a cycle
   is found.
6. **Decide how serious each loop is.** For every arrow the detector also
   stores which thread made it and which other locks were held. A loop is an
   **error** only if its arrows can come from different threads that hold no
   lock in common (see gate locks below).
7. **Watch for the real thing.** A watchdog thread builds a "who waits for
   whom" graph. If threads are really stuck in a circle, it prints who holds
   and who waits for each lock, with stack traces, and exits with code 3
   instead of hanging your CI job.

The fast path is short. A thread that takes a lock while holding nothing
does no graph work at all. A thread that repeats a nesting it has done
before finds it in a per-thread cache and takes no detector lock.

## Design decisions

**Trylock and timeouts add no arrow.** `acquire(blocking=False)` never
waits, so it cannot be one side of a circular wait. lockorder still records
that the lock is held (so later acquires get arrows *from* it) but adds no
arrow *into* it. This is what lockdep does: its source says a trylock "does
not add new dependencies, because trylock can be done in any order".
`acquire(timeout=5)` is treated the same way by default, because it cannot
hang forever. It can still stall for five seconds, so `--strict-timeouts`
treats timed acquires as blocking.

**Gate locks.** If both conflicting paths only run while holding the same
outer lock G, they can never run at the same time and the loop is harmless.
A plain cycle check reports it anyway. lockorder follows the improved
Goodlock algorithm of Bensalem and Havelund: a cycle counts only if one
observation can be picked per arrow so that the threads are all different
and the sets of held locks do not overlap. A guarded loop is still shown,
as a **note** that names the gate lock, because it turns into a real
deadlock the day someone takes the inner locks without the gate.

**Single-thread cycles are flagged separately.** If one thread did A → B
and later the same thread did B → A, nothing can deadlock in that run. But
tests often run on one thread what production runs on many, so this is a
**warning**, not silence and not an error.

**Two locks of the same class.** `transfer(a, b)` locks two accounts
created on the same line. At class level that is "account while holding
account", which says nothing. So same-class nesting goes into a second graph
keyed by lock *object*. If both `a → b` and `b → a` were seen, that is a
cycle and is reported like any other (an error when different threads did
it). If only one direction was seen, lockorder reports a note: the code
may be ordering correctly (by id, say) or the test may simply not have
tried the other direction. It cannot tell, and says so.

**Re-entrant locks.** Taking an `RLock` you already own cannot block and
adds no arrow. Taking a plain `Lock` you already hold is reported as a
**self-deadlock**, but only if the acquire never returns: if it returns,
another thread must have released the lock, and that is a hand-off.

**Locks released by another thread.** Python allows any thread to release a
plain `Lock`. The wrapper removes the lock from the *owner's* held list
whoever calls `release()`.

**Condition.wait.** `wait()` releases the condition's lock and takes it back
later. Taking it back while holding other locks is a real ordering and gets
arrows. Waiting on a condition while holding a *different* lock that every
notifier also needs is reported as a **nested-monitor** error. `wait_for()`
is hooked too, so this is found even on a run where the predicate was
already true and nothing waited.

**Semaphores.** A semaphore has no owner. Blocking on one while holding
locks adds arrows into it, but it only counts as "held" when used as
`with semaphore:`. A bare `acquire()` is usually a signal that another
thread will `release()`.

**The detector must not deadlock.** Its own mutex is a raw
`_thread.allocate_lock()` that is never instrumented, a per-thread flag
stops it from re-entering itself, and all its state is reset in the child
after `os.fork()`.

**Severity and the gate.** error: potential-deadlock (between lock classes
or between two objects of one class), self-deadlock, nested-monitor. warning: single-thread cycle, static
inversion. note: gated cycle, same-class nesting. The default gate fails on
warnings and errors.

## Output and exit codes

* Terminal text (default), `--json`, `--sarif` (SARIF 2.1.0, for code
  scanning tools) and `--html`.
* The HTML report is one file with no scripts and no network requests. All
  program text is escaped, the page sets a strict Content-Security-Policy
  (`default-src 'none'`), and the lock graph is inline SVG.
* `lockorder report saved.json --format html --out report.html` re-renders a
  saved JSON report.
* A baseline file lists accepted findings by a stable id, so CI fails only
  on new ones.

| Code | Meaning |
| --- | --- |
| 0 | no findings at or above the `--fail-on` level |
| 1 | findings at or above the `--fail-on` level |
| 2 | usage error, or a file could not be read or written |
| 3 | the watchdog stopped the program: a real deadlock, or `--stall-timeout` passed |
| 130 | interrupted with Ctrl-C |

If your program itself exits with a non-zero code (failing tests, for
example), `lockorder run` passes that code through. Errors are one plain
line on stderr.

## Limitations

Please read these before trusting a clean report.

* **It only sees code that ran.** An inversion on a path your tests never
  execute is invisible. A clean report means "no problem in what ran".
* **It only sees locks created after `install()`.** Locks made at import
  time by modules loaded earlier are not tracked. `lockorder run` installs
  first; the pytest plugin installs later, after pytest's own imports and
  any `conftest.py` loaded before it.
* **C-level locks and the GIL are invisible.** Locks inside extension
  modules (`sqlite3` connections, I/O buffers, NumPy) never pass through
  the wrappers. `queue.SimpleQueue` and the import lock are C code.
* **`multiprocessing` locks and child processes are out of scope.** Only
  the process that called `install()` is watched.
* **Lock classes cause false positives.** Unrelated locks created on the
  same line (every `logging.Handler` lock, for example) share a class. This
  caused the one false positive in the real-code table. `--per-instance`
  and `lockorder.set_class(lock, "name")` are the ways out; per-instance
  mode in turn misses inversions between different objects.
* **Gate locks are compared by class too**, so two threads holding
  *different* objects of the gate's class look guarded when they are not.
  That is one reason guarded cycles are shown as notes and never hidden.
* **No "these threads never overlap" analysis.** If thread 1 always
  finishes before thread 2 starts, a cycle between them cannot deadlock,
  and lockorder reports it anyway. The Goodlock papers handle this with
  thread segments; I did not implement that.
* **Same-class inversions need both directions to run.** A wrong
  `transfer()` that the test only calls one way gets a note, not an error.
* **Only locks.** Deadlocks through `Thread.join()`, queues, events,
  futures or sockets are not modelled. The watchdog only understands waits
  on instrumented locks.
* **It can change behaviour slightly.** The wrappers are slower, lock
  `repr()` text is different, and code that checks `type(lock)` exactly
  may notice.
* **Free-threaded Python.** The test suite passes on a free-threaded
  CPython 3.15.1 build. I did not have a 3.13t build, so 3.13t is untested.
  The benchmarks were not run on a free-threaded build.
* **asyncio** support (`lockorder.aio`) is a small separate mode for
  `asyncio.Lock` only and has had far less testing.
* **The static mode is a rough extra.** It matches lock *names* in nested
  `with` statements and knows nothing about what the program does.

Compared with the tools it copies: lockdep also tracks interrupt contexts
and read/write locks and has validated the kernel for years; ThreadSanitizer
works on compiled code with no source changes. lockorder is about 3,300
lines of Python code, tested on 15 small programs and 16 real test suites. Treat
it as a careful portfolio project, not as an industrial tool.

## What it follows

Sources I opened and read while building this:

* Linux kernel, "Runtime locking correctness validator" (lockdep design):
  <https://www.kernel.org/doc/html/latest/locking/lockdep-design.html>.
  Lock classes, and proving an order wrong from one observation.
* Linux kernel source, `kernel/locking/lockdep.c`:
  <https://raw.githubusercontent.com/torvalds/linux/master/kernel/locking/lockdep.c>.
  The trylock rule and the chain cache.
* ThreadSanitizer deadlock detector:
  <https://github.com/google/sanitizers/wiki/ThreadSanitizerDeadlockDetector>.
  A lock-order graph with a report at the first cycle.
* S. Bensalem and K. Havelund, "Dynamic Deadlock Analysis of Multi-Threaded
  Programs" (2005): <https://havelund.com/Publications/padtad05.pdf>.
  Single-threaded, guarded and thread-segmented cycles. The paper itself
  says the method is neither sound nor complete.
* R. Agarwal, S. Bensalem, E. Farchi, K. Havelund, Y. Nir-Buchbinder,
  S. D. Stoller, S. Ur and L. Wang, "Detection of deadlock potentials in
  multithreaded programs", IBM Journal of Research and Development 54(5),
  2010: <https://havelund.com/Publications/deadlock-IBM-2010.pdf>.
* D. J. Pearce and P. H. J. Kelly, "A Dynamic Topological Sort Algorithm
  for Directed Acyclic Graphs", ACM Journal of Experimental Algorithmics,
  2007: <https://whileydave.com/publications/pk07_jea/>. I read this
  summary page, not the full paper.

Sources I could **not** open:

* E. G. Coffman, M. Elphick and A. Shoshani, "System Deadlocks", ACM
  Computing Surveys, 1971 (<https://dl.acm.org/doi/10.1145/356586.356588>):
  the page refused my request. I know the four conditions only from the
  Wikipedia article <https://en.wikipedia.org/wiki/Deadlock_(computer_science)>.
* K. Havelund, "Using Runtime Analysis to Guide Model Checking of Java
  Programs" (SPIN 2000), the original Goodlock paper: I only saw it listed
  on <https://havelund.com/publications/> and did not read it. What I know
  of the original algorithm comes from the two papers above.

## Project layout

```
lockorder/
  graph.py          lock-order graph, incremental cycle detection
  detector.py       per-thread state, edges, gate-lock check, findings
  wrappers.py       instrumented Lock, RLock, Condition, Semaphore; install()
  watchdog.py       wait-for graph for deadlocks that really happen
  runner.py         runs a script or module under the detector
  cli.py            the lockorder command
  report.py         text, JSON, SARIF, baseline
  html_report.py    self-contained HTML report with SVG graph
  static.py         approximate scan of nested with-statements
  aio.py            experimental asyncio.Lock mode
  pytest_plugin.py  pytest integration
examples/
  patterns/         7 deadlock bugs and 8 safe programs, with manifest.json
  demo/             the example report above as text, JSON, SARIF and HTML
  results/          ground-truth and benchmark results
  realworld/        targets, results and hand analysis for the 16 suites
scripts/
  groundtruth.py    confusion matrix and deadlock-frequency experiment
  realworld.py      runs real test suites with and without the detector
  bench.py          micro-benchmark and workloads
docs/WALKTHROUGH.md every file explained, plus interview questions
tests/              246 tests
```

## Running the tests

```sh
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/python scripts/groundtruth.py     # confusion matrix, exits 1 on any miss
```

The tests force their interleavings with events and barriers, never with
sleeps, and every test has a hang guard that kills the run with a stack dump
after 120 seconds. On 2026-12-24 all 246 tests passed on CPython 3.11.18,
3.12.16, 3.13.18, 3.15.1 and the free-threaded build of 3.15.1 on macOS. CI
is set up for Linux, macOS and Windows on 3.11 to 3.13, but it has not run
yet because this repository has not been pushed, so Windows and Linux are
untested so far.

## License

MIT. See [LICENSE](LICENSE).
