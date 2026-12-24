"""Watchdog for deadlocks that actually happen.

The lock-order graph finds deadlocks that *could* happen. This module handles
the other case: the program really is stuck. A background thread looks at
every thread's state from time to time and builds the **wait-for graph**:
thread T waits for lock L, L is owned by thread U, so T waits for U. A cycle
in that graph is a deadlock. The watchdog then prints who holds what and who
waits for what, and (when used from ``lockorder run``) ends the process with
a non-zero exit code instead of letting CI hang until its global timeout.

A cycle is only reported after it has been seen in two consecutive checks
with every thread still inside the *same* acquire() call. A plain Lock can be
released by a thread that does not own it, so one snapshot is not proof.

The watchdog thread is started with ``_thread`` directly and uses only raw
locks, so it never shows up in the graph it is watching.
"""

from __future__ import annotations

import _thread
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .detector import Detector, ThreadState, short_path


@dataclass
class ThreadDump:
    name: str
    ident: int
    holds: list[str]
    waits_for: str | None
    waits_owner: str | None
    in_condition_wait: bool
    waited_seconds: float
    stack: list[tuple[str, int, str]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "holds": self.holds,
            "waits_for": self.waits_for,
            "waits_owner": self.waits_owner,
            "in_condition_wait": self.in_condition_wait,
            "waited_seconds": round(self.waited_seconds, 3),
            "stack": [list(fr) for fr in self.stack],
        }


@dataclass
class DeadlockReport:
    """What the watchdog found. ``kind`` is ``deadlock`` or ``stall``."""

    kind: str
    cycle: list[str]
    threads: list[ThreadDump]

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "cycle": self.cycle,
            "threads": [t.to_dict() for t in self.threads],
        }

    def format(self) -> str:
        lines = []
        if self.kind == "deadlock":
            lines.append(
                "DEADLOCK: these threads are waiting for each other and will never continue."
            )
            lines.append("  wait-for cycle: " + " -> ".join([*self.cycle, self.cycle[0]]))
        else:
            lines.append(
                "STALL: a thread has been blocked on a lock for longer than the stall timeout."
            )
        for t in self.threads:
            lines.append(f"  thread {t.name!r}")
            lines.append("    holds:     " + (", ".join(t.holds) if t.holds else "(nothing)"))
            if t.waits_for:
                owner = f" (held by {t.waits_owner!r})" if t.waits_owner else " (no single owner)"
                lines.append(f"    waits for: {t.waits_for}{owner}, {t.waited_seconds:.1f}s so far")
            elif t.in_condition_wait:
                lines.append("    waits for: a notify() on a Condition")
            for fn, ln, func in t.stack[:8]:
                lines.append(f"      at {short_path(fn)}:{ln} in {func}")
        return "\n".join(lines)


class Watchdog:
    """Periodically checks a detector's threads for real deadlocks."""

    def __init__(
        self,
        detector: Detector,
        interval: float = 1.0,
        stall_timeout: float | None = None,
        on_report: Callable[[DeadlockReport], None] | None = None,
    ) -> None:
        if interval <= 0:
            raise ValueError("watchdog interval must be greater than 0")
        if stall_timeout is not None and stall_timeout <= 0:
            raise ValueError("stall timeout must be greater than 0")
        self.det = detector
        self.interval = interval
        self.stall_timeout = stall_timeout
        self.on_report = on_report
        self._stop = _thread.allocate_lock()
        self._stop.acquire()
        self._done = _thread.allocate_lock()
        self._running = False
        self._prev_cycle: tuple | None = None
        # id of a waiting-token -> (token, first time it was seen)
        self._first_seen: dict[int, tuple[Any, float]] = {}
        self.reported: DeadlockReport | None = None

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._done.acquire()
        _thread.start_new_thread(self._loop, ())

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop.release()
        self._done.acquire(True, 5)
        if self._done.locked():
            self._done.release()
        self._stop.acquire(False)

    def _loop(self) -> None:
        try:
            while self._running:
                # Sleeps for one interval, or returns at once when stopped.
                if self._stop.acquire(True, self.interval):
                    self._stop.release()
                    return
                report = self.check()
                if report is not None and self.on_report is not None:
                    self.reported = report
                    self.on_report(report)
                    return
        finally:
            self._done.release()

    # ----------------------------------------------------------------- check

    def check(self, now: float | None = None) -> DeadlockReport | None:
        """One look at the program. Safe to call directly (tests do)."""
        now = time.monotonic() if now is None else now
        states = list(self.det._states.values())
        waiting: dict[int, tuple[ThreadState, tuple]] = {}
        for st in states:
            tok = st.waiting
            if tok is not None:
                waiting[st.serial] = (st, tok)

        # Remember when each wait was first seen (for the stall timeout).
        first = {}
        for _st, tok in waiting.values():
            prev = self._first_seen.get(id(tok))
            first[id(tok)] = prev if prev is not None and prev[0] is tok else (tok, now)
        self._first_seen = first

        # Wait-for edges: only untimed waits can be part of a deadlock.
        target: dict[int, ThreadState] = {}
        for serial, (_st, tok) in waiting.items():
            lock, timeout = tok
            if timeout is not None and timeout >= 0:
                continue
            owner = _owner_of(lock)
            if owner is not None:
                target[serial] = owner

        cycle = _find_cycle(target)
        if cycle:
            sig = tuple(sorted((s, id(waiting[s][1])) for s in cycle))
            if sig == self._prev_cycle:
                by_serial = {st.serial: st for st in states}
                return self._report("deadlock", [by_serial[s] for s in cycle], states, now)
            self._prev_cycle = sig
        else:
            self._prev_cycle = None

        if self.stall_timeout is not None:
            for st, tok in waiting.values():
                if tok[1] is not None and tok[1] >= 0:
                    continue
                if now - first[id(tok)][1] >= self.stall_timeout:
                    return self._report("stall", [st], states, now)
        return None

    def _report(
        self, kind: str, members: list[ThreadState], states: list[ThreadState], now: float
    ) -> DeadlockReport:
        frames = sys._current_frames()
        involved = {st.serial for st in members}
        # Also show every other thread that is blocked or holds something.
        rest = [
            st
            for st in states
            if st.serial not in involved
            and (st.waiting or st.cond or st.held)
            and st.ident in frames
        ]
        dumps = []
        for st in [*members, *rest]:
            tok = st.waiting
            waits_for = waits_owner = None
            waited = 0.0
            if tok is not None:
                waits_for = self._lock_name(tok[0])
                owner = _owner_of(tok[0])
                waits_owner = owner.name if owner is not None else None
                seen = self._first_seen.get(id(tok))
                waited = now - seen[1] if seen else 0.0
            stack = []
            f = frames.get(st.ident)
            while f is not None and len(stack) < 12:
                stack.append((f.f_code.co_filename, f.f_lineno, f.f_code.co_name))
                f = f.f_back
            dumps.append(
                ThreadDump(
                    name=st.name,
                    ident=st.ident,
                    holds=[self._lock_name(h) for h in list(st.held)],
                    waits_for=waits_for,
                    waits_owner=waits_owner,
                    in_condition_wait=st.cond is not None,
                    waited_seconds=waited,
                    stack=stack,
                )
            )
        return DeadlockReport(kind, [st.name for st in members], dumps)

    def _lock_name(self, lock: Any) -> str:
        node = self.det.nodes.get(getattr(lock, "_key", None))
        serial = getattr(lock, "_serial", 0)
        if node is None:
            return f"untracked lock #{serial}"
        return f"{node.name} #{serial}"


def _owner_of(lock: Any) -> ThreadState | None:
    owner = getattr(lock, "_owner", None)
    if owner is not None:
        return owner
    holders = getattr(lock, "_lo_holders", None)
    if holders is not None and len(holders) == 1:
        # A semaphore used as ``with sem:`` by exactly one thread.
        try:
            return holders[0]
        except IndexError:
            return None
    return None


def _find_cycle(target: dict[int, ThreadState]) -> list[int] | None:
    """Each thread waits for at most one other, so just follow the pointers."""
    for start in sorted(target):
        seen: list[int] = []
        cur = start
        while cur in target and cur not in seen:
            seen.append(cur)
            cur = target[cur].serial
        if cur in seen:
            return seen[seen.index(cur) :]
    return None
