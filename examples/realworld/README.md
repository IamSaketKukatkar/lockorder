# Real-code evaluation

This folder holds the inputs and the results of running lockorder on real
threaded test suites: ten modules of CPython's own test suite and the test
suites of six popular pure-Python packages.

Run on 2026-12-24, Apple M5 (10 cores, 16 GB), macOS 26.6, CPython 3.12.16.
Other jobs were running on the machine, so treat wall times as rough.

## Files

| File | What it is |
| --- | --- |
| `targets.json` | the exact commands that were run |
| `results/summary.json` | one row per target: exit codes, test runner summary, lock statistics, findings |
| `results/timing.json` | four targets repeated 5 times each for the wall-time comparison |
| `results/tqdm.txt`, `rich.txt`, `stdlib-test-concurrent-futures.txt` | text reports for targets that had findings |

Stack traces in the text reports show only the last two parts of each path.

## What was tested

| Target | Version |
| --- | --- |
| CPython `Lib/test` | tag `v3.12.16` (commit `2c2462a`), run against the installed 3.12.16 |
| cachetools | commit `e1d6511` (8.0.5) |
| prometheus_client | tag `v0.27.0` (commit `f97233e`) |
| waitress | commit `2b43237` (3.0.2) |
| tqdm | commit `58cfdc6` |
| diskcache | commit `17d3093` (5.6.3) |
| rich | commit `7d14833` (15.1.0) |

Test runner: pytest 9.2.0 (with pytest-asyncio 1.5.0 and pytest-timeout 2.4.0
installed because some suites need them).

## How to reproduce

```sh
WORK=/some/scratch/folder
python3.12 -m venv $WORK/venv
$WORK/venv/bin/pip install -e /path/to/lockorder pytest pytest-asyncio pytest-timeout asgiref attrs

# CPython's test package for the same version as the interpreter
git clone --depth 1 --branch v3.12.16 --filter=blob:none --sparse https://github.com/python/cpython $WORK/cpython
git -C $WORK/cpython sparse-checkout set Lib/test
mkdir $WORK/testpkg && ln -s $WORK/cpython/Lib/test $WORK/testpkg/test

# the packages (then `pip install -e` each one into the venv)
mkdir $WORK/pkgs && cd $WORK/pkgs
git clone https://github.com/tkem/cachetools
git clone https://github.com/prometheus/client_python
git clone https://github.com/Pylons/waitress
git clone https://github.com/tqdm/tqdm
git clone https://github.com/grantjenks/python-diskcache
git clone https://github.com/Textualize/rich

python scripts/realworld.py --python $WORK/venv/bin/python --workdir $WORK \
    --targets examples/realworld/targets.json --out $WORK/out
```

Each target is run twice: once with plain Python and once under
`lockorder run --fail-on never`. The script records both so you can see that
the detector did not change what the tests do.

Notes on the targets:

* `test_threading` is run as a list of its lock, condition, semaphore, event,
  barrier and timer test classes. The whole module also has tests that start
  subprocesses, which hung on this machine even without lockorder.
* `test_concurrent_futures` (6 failures), `test_sqlite3` (6 errors) and tqdm
  (1 failure) fail **the same way with plain Python** on this machine. They
  are kept in the table because the locks they create still count.
* waitress and diskcache are run with `-o addopts=` because their default
  options need coverage plugins. Two diskcache test files that need Django
  are skipped.

## Results

All 16 targets gave the same test result with and without the detector.

| Target | Tests (runner summary) | Locks | Classes | Order edges | Cycles | Findings |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| stdlib test_queue | 54 OK | 838 | 5 | 0 | 0 | none |
| stdlib test_logging | 260 OK (3 skipped) | 909 | 13 | 8 | 1 | 1 error, 1 note |
| stdlib test_socketserver | 27 OK | 1,129 | 2 | 0 | 0 | none |
| stdlib test_concurrent_futures | 255 run, 6 fail (also plain) | 60,528 | 24 | 22 | 0 | 1 note |
| stdlib test_sqlite3 | 107 run, 6 errors (also plain) | 6 | 6 | 0 | 0 | none |
| stdlib test_threading (primitives) | 145 OK (1 skipped) | 223 | 55 | 5 | 0 | none |
| stdlib test_sched | 11 OK | 18 | 5 | 1 | 0 | none |
| stdlib test_httpservers | 78 OK (1 skipped) | 159 | 7 | 0 | 0 | none |
| stdlib test_urllib2_localnet | 23 OK | 73 | 2 | 0 | 0 | none |
| stdlib test_xmlrpc | 93 OK | 138 | 7 | 0 | 0 | none |
| cachetools | 500 passed | 205 | 20 | 4 | 0 | none |
| prometheus_client | 539 passed, 17 skipped | 1,836 | 18 | 7 | 0 | none |
| waitress | 819 passed, 10 skipped | 505 | 11 | 2 | 0 | none |
| tqdm | 192 passed, 1 failed (also plain), 8 skipped | 305 | 24 | 19 | 1 | 1 warning |
| diskcache | 179 passed | 82 | 7 | 1 | 0 | none |
| rich | 956 passed, 25 skipped | 952 | 13 | 8 | 1 | 2 notes |
| **Total** | | **67,906** | **219** | **77** | **3** | 1 error, 1 warning, 4 notes |

"Classes" are counted per target, so the same stdlib lock class appears in
several rows. Some suites are not deterministic: `test_threading` produced 5
order edges in this run and 0 in a later one.

## Every finding, checked by hand

**1. test_logging: potential-deadlock (error).** Two locks inside the
`logging` package were taken in both orders by different threads during the
test run. I read the code at both stack traces and both orders are really
there, so this is a genuine order inversion and not a tool artefact. This
document makes no claim about whether it matters in a real program.

**2. tqdm: single-thread-cycle (warning). Tool false positive.** The report
says "handler lock, then tqdm's write lock" in one place and "tqdm's write
lock, then handler lock" in another. Two things make this harmless:

* The two "handler locks" belong to different objects: tqdm's own logging
  handler in one test, and pytest's log-file handler at the end of the
  session. Every `logging.Handler` creates its lock on the same line, so
  lockorder puts them in one class. With `--per-instance` nothing is reported.
* The second order only exists because one tqdm test leaves tqdm's global
  write lock held by the main thread when the test session ends (checked by
  looking at the lock after the run), and pytest then closes its handler.

**3. rich: gated-cycle (note). Benign as exercised.** `Layout` takes its own
lock, then the console lock, and rendering a child `Layout` inside that takes
the child's lock. Parent and child are the same lock class, so at class level
this looks like "layout, console, layout". It all happens on one thread and
the outer lock is always the parent of the inner one. The "gate lock" wording
of the note is weak here because the gate is the same class as a lock in the
cycle; see the limitations in the main README.

**4. Three same-class-nesting notes. All benign.**

* `concurrent.futures`: 5,296 nested pairs of `Future` conditions.
  `as_completed()` and `wait()` lock all futures through `_AcquireFutures`,
  which sorts them by `id()` first. That is the textbook fix, and the detector
  confirms every pair was consistent with one order.
* `logging`: a test handler that takes its sub-handler's lock inside its own
  `emit()`. A fixed parent-to-child order.
* rich: parent layout, then child layout, as in item 3.

## Summary

* 3 cycles in 67,906 locks and 77 order edges across 16 suites.
* At the default gate (`--fail-on warning`), 2 of 16 suites would fail: one
  for a genuine inversion and one for a false positive. So the measured
  false-positive rate on this set is **1 false warning in 16 suites**, and 14
  of 16 suites are completely clean at the gate level.
* 4 notes, all benign. Notes never fail a run by default.

## Wall time, 5 runs each (seconds)

| Target | Plain median | With lockorder median | Change |
| --- | ---: | ---: | ---: |
| stdlib test_queue | 7.96 | 8.27 | +3.9% |
| stdlib test_threading (primitives) | 11.26 | 11.47 | +1.9% |
| cachetools | 1.74 | 1.93 | +10.9% |
| prometheus_client | 8.81 | 8.68 | -1.5% (noise) |

Most of these suites spend their time in sleeps, sockets and process
start-up, not in locks, so the detector's cost is small next to run-to-run
noise. The micro-benchmark in the main README shows the cost per lock
operation.
