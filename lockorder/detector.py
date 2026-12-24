"""The detector: who holds what, which orders were seen, and what that means.

The instrumented locks in ``wrappers.py`` call into this module. The work is
split into a fast path and a slow path:

* **Fast path** (every acquire and release): push or pop the lock on the
  current thread's ``held`` list. No detector lock is taken.
* **Slow path** (the first time a thread takes a lock under a given set of
  held locks): take the detector's own mutex, add edges ``held -> new`` to the
  lock-order graph and remember the stack trace.

The detector's mutex is a raw ``_thread`` lock that is never instrumented, and
a per-thread ``busy`` flag stops the slow path from being entered twice by the
same thread (for example from a garbage-collector finaliser that happens to
take a lock while the mutex is held). That is what keeps the tool from
deadlocking or recursing into itself.
"""

from __future__ import annotations

import _thread
import hashlib
import os
import sys
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any

from .graph import OrderGraph

_PKG_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep

SEVERITY_RANK = {"note": 0, "warning": 1, "error": 2}

# Limits that keep memory bounded on long runs.
MAX_LOCKSETS_PER_EDGE = 32
MAX_THREADS_PER_LOCKSET = 8
CLASSIFY_BUDGET = 20000

_getrefcount = getattr(sys, "getrefcount", None)


def _refcount_of_list_item() -> int:
    """What sys.getrefcount reports for an object that only a list refers to."""
    if _getrefcount is None:  # not CPython
        return -1
    box = [object()]
    return _getrefcount(box[0])


_LIST_ONLY = _refcount_of_list_item()

_detectors: weakref.WeakSet[Detector] = weakref.WeakSet()


def _after_fork_in_child() -> None:
    for det in list(_detectors):
        det._after_fork()


if hasattr(os, "register_at_fork"):  # not on Windows
    os.register_at_fork(after_in_child=_after_fork_in_child)


class ThreadState:
    """What one thread (or one asyncio task) currently holds and waits for."""

    __slots__ = (
        "serial",
        "ident",
        "name",
        "held",
        "chains",
        "busy",
        "waiting",
        "cond",
        "selfwait",
    )

    def __init__(self, serial: int, ident: int, name: str) -> None:
        self.serial = serial
        self.ident = ident
        self.name = name
        self.held: list[Any] = []
        # Lock chains this thread has already reported (lockdep's chain cache).
        self.chains: set[tuple] = set()
        self.busy = False
        # Set to a fresh tuple (lock, timeout) while blocked in acquire().
        self.waiting: tuple | None = None
        # Set to (condition, timeout) while inside Condition.wait().
        self.cond: tuple | None = None
        # The lock this thread is re-acquiring while already holding it.
        self.selfwait: Any = None


@dataclass
class NodeInfo:
    """One node of the lock-order graph: a lock class (or one lock)."""

    key: int
    kind: str
    file: str
    line: int
    func: str
    label: str | None = None
    instances: int = 0
    # 1 for the first lock class created on this source line, 2 for the next.
    ordinal: int = 1

    @property
    def name(self) -> str:
        if self.label:
            return f"{self.label} ({self.kind})"
        nth = f" [{self.ordinal}]" if self.ordinal > 1 else ""
        return f"{short_path(self.file)}:{self.line}{nth} in {self.func} ({self.kind})"

    @property
    def stable_id(self) -> str:
        """Identity used in fingerprints: survives a move of the checkout."""
        if self.label:
            return f"label:{self.label}"
        return f"{stable_path(self.file)}:{self.func}:{self.line}:{self.ordinal}"


@dataclass
class Context:
    """One observation of an edge: which thread, and the stack at that time."""

    thread_serial: int
    thread_name: str
    stack: tuple[tuple[str, int, str], ...]


@dataclass
class EdgeInfo:
    """All observations of one edge, grouped by the set of locks held."""

    contexts: dict[frozenset, dict[int, Context]] = field(default_factory=dict)
    dropped: int = 0

    def candidates(self) -> list[tuple[frozenset, Context]]:
        return [(ls, ctx) for ls, by_thread in self.contexts.items() for ctx in by_thread.values()]

    def first(self) -> tuple[frozenset, Context]:
        ls, by_thread = next(iter(self.contexts.items()))
        return ls, next(iter(by_thread.values()))


@dataclass
class Finding:
    """One thing the report tells the user about."""

    kind: str
    severity: str
    title: str
    detail: str
    locks: list[str]
    lock_ids: list[int]
    edges: list[dict]
    gates: list[str]
    fingerprint: str
    tests: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "locks": self.locks,
            "lock_ids": self.lock_ids,
            "edges": self.edges,
            "gates": self.gates,
            "fingerprint": self.fingerprint,
            "tests": self.tests,
        }

    @classmethod
    def from_dict(cls, d: dict) -> Finding:
        return cls(
            kind=str(d.get("kind", "")),
            severity=str(d.get("severity", "note")),
            title=str(d.get("title", "")),
            detail=str(d.get("detail", "")),
            locks=[str(x) for x in d.get("locks", [])],
            lock_ids=[int(x) for x in d.get("lock_ids", [])],
            edges=list(d.get("edges", [])),
            gates=[str(x) for x in d.get("gates", [])],
            fingerprint=str(d.get("fingerprint", "")),
            tests=[str(x) for x in d.get("tests", [])],
        )


def short_path(path: str) -> str:
    """Last two components, for display."""
    parts = path.replace("\\", "/").split("/")
    return "/".join(parts[-2:]) if len(parts) > 1 else path


def stable_path(path: str) -> str:
    """Path that does not depend on where the checkout or venv lives."""
    p = path.replace("\\", "/")
    for marker in ("/site-packages/", "/dist-packages/"):
        i = p.rfind(marker)
        if i >= 0:
            return p[i + len(marker) :]
    try:
        cwd = os.getcwd().replace("\\", "/").rstrip("/") + "/"
    except OSError:
        cwd = ""
    if cwd and p.startswith(cwd):
        return p[len(cwd) :]
    parts = p.split("/")
    return "/".join(parts[-3:])


def _thread_name(ident: int) -> str:
    # threading.current_thread() can create a dummy Thread object, which
    # creates locks, which would call back into the detector. Look the thread
    # up directly instead.
    active = getattr(threading, "_active", None)
    t = active.get(ident) if active is not None else None
    if t is not None:
        return str(t.name)
    return f"thread-{ident}"


class Detector:
    """Collects lock-order edges and turns them into findings."""

    def __init__(
        self,
        per_instance: bool = False,
        strict_timeouts: bool = False,
        stack_depth: int = 12,
        max_nodes: int = 50000,
        max_nest_edges: int = 20000,
    ) -> None:
        if stack_depth < 1:
            raise ValueError("stack_depth must be at least 1")
        if max_nodes < 1 or max_nest_edges < 1:
            raise ValueError("limits must be at least 1")
        self.per_instance = per_instance
        self.strict_timeouts = strict_timeouts
        self.stack_depth = stack_depth
        self.max_nodes = max_nodes
        self.max_nest_edges = max_nest_edges

        self._mu = _thread.allocate_lock()
        self._tls = _thread._local()
        self._states: dict[int, ThreadState] = {}
        self._state_serial = 0

        self.graph = OrderGraph()
        self.nodes: dict[int, NodeInfo] = {}
        self._site_class: dict[tuple, int] = {}
        self._per_line: dict[tuple[str, int], int] = {}
        self.edges: dict[tuple[int, int], EdgeInfo] = {}

        # Instance-level graph, only for two locks of the same class nested.
        self.nest = OrderGraph()
        self.nest_edges: dict[tuple[int, int], EdgeInfo] = {}
        self.nest_class: dict[int, int] = {}

        # Thread serial -> (node key, Context) for a thread that is blocked
        # on a plain lock it holds itself. Removed again if it gets the lock.
        self.self_deadlocks: dict[int, tuple[int, Context]] = {}
        self.handoffs = 0
        # Condition serial -> (condition, {lock serial: (node key, Context)})
        self.wait_held: dict[int, tuple[Any, dict[int, tuple[int, Context]]]] = {}

        self.locks_created = 0
        self.abandoned = 0
        self.untracked = 0
        self.dropped_contexts = 0
        self.dropped_nest_edges = 0
        self.version = 0
        self._cache: tuple[int, list[Finding], dict] | None = None
        _detectors.add(self)

    # ----------------------------------------------------------- thread state

    def state(self) -> ThreadState:
        try:
            return self._tls.st
        except AttributeError:
            return self._new_state()

    def _new_state(self, name: str | None = None, store: bool = True) -> ThreadState:
        ident = _thread.get_ident()
        with self._mu:
            self._state_serial += 1
            st = ThreadState(self._state_serial, ident, name or _thread_name(ident))
            if len(self._states) >= 512:
                # Forget threads that have exited and hold nothing.
                alive = set(sys._current_frames())
                for k in [
                    k
                    for k, s in self._states.items()
                    if s.ident not in alive and not s.held and s.ident != 0
                ]:
                    del self._states[k]
            self._states[st.serial] = st
        if store:
            self._tls.st = st
        return st

    @staticmethod
    def _name(st: ThreadState) -> str:
        # A new thread takes its first lock (inside Thread._bootstrap_inner)
        # before it is listed in threading._active, so the first lookup can
        # miss. Try again the next time the name is needed.
        if st.name.startswith("thread-") and st.ident == _thread.get_ident():
            st.name = _thread_name(st.ident)
        return st.name

    def _after_fork(self) -> None:
        """In a forked child only the forking thread survives."""
        self._mu = _thread.allocate_lock()
        try:
            me = self._tls.st
        except AttributeError:
            me = None
        self._states = {me.serial: me} if me is not None else {}
        if me is not None:
            me.busy = False
            me.ident = _thread.get_ident()

    # ------------------------------------------------------------ registering

    def register(self, lock: Any, kind: str) -> None:
        """Give a new lock its serial number and its node in the graph."""
        st = self.state()
        if st.busy:
            # Created while this thread is inside the detector (for example by
            # a finaliser). Leave it untracked rather than re-enter.
            lock._key = None
            lock._serial = 0
            self.untracked += 1
            return
        f = sys._getframe(1)
        while f is not None and f.f_code.co_filename.startswith(_PKG_DIR):
            f = f.f_back
        if f is None:
            file, line, func, offset = "<unknown>", 0, "?", 0
        else:
            file, line, func = f.f_code.co_filename, f.f_lineno, f.f_code.co_name
            # The bytecode offset tells apart two locks made on one line
            # (``a, b = Lock(), Lock()``) while a loop or a comprehension,
            # which runs the same instruction again, still gives one class.
            offset = f.f_lasti
        st.busy = True
        try:
            with self._mu:
                self.locks_created += 1
                lock._serial = self.locks_created
                if self.per_instance:
                    key = self._new_node(kind, file, line, func, f"#{self.locks_created}")
                else:
                    site = (file, line, offset)
                    key = self._site_class.get(site)
                    if key is None:
                        key = self._new_node(kind, file, line, func, None)
                        if key is not None:
                            self._site_class[site] = key
                            nth = self._per_line[(file, line)] = (
                                self._per_line.get((file, line), 0) + 1
                            )
                            self.nodes[key].ordinal = nth
                if key is not None:
                    self.nodes[key].instances += 1
                else:
                    self.untracked += 1
                lock._key = key
        finally:
            st.busy = False

    def _new_node(
        self, kind: str, file: str, line: int, func: str, suffix: str | None
    ) -> int | None:
        if len(self.nodes) >= self.max_nodes:
            return None
        key = len(self.nodes) + 1
        node = NodeInfo(key, kind, file, line, func)
        if suffix:
            node.label = f"{short_path(file)}:{line} in {func} {suffix}"
        self.nodes[key] = node
        return key

    def set_class(self, lock: Any, name: str) -> None:
        """Put ``lock`` into a named lock class (like lockdep_set_class)."""
        if not isinstance(name, str) or not name:
            raise ValueError("lock class name must be a non-empty string")
        if not hasattr(lock, "_key"):
            raise TypeError("not a lock created by lockorder")
        st = self.state()
        st.busy = True
        try:
            with self._mu:
                site = ("label", name)
                key = self._site_class.get(site)
                old = self.nodes.get(lock._key) if lock._key is not None else None
                if key is None:
                    kind = old.kind if old else type(lock).__name__
                    key = self._new_node(kind, old.file if old else "<label>", 0, "?", None)
                    if key is None:
                        return
                    self.nodes[key].label = name
                    self._site_class[site] = key
                if old is not None and old.instances > 0:
                    old.instances -= 1
                self.nodes[key].instances += 1
                lock._key = key
        finally:
            st.busy = False

    # -------------------------------------------------------------- slow path

    def _stack(self) -> tuple[tuple[str, int, str], ...]:
        out = []
        f = sys._getframe(1)
        while f is not None and len(out) < self.stack_depth:
            fn = f.f_code.co_filename
            if not fn.startswith(_PKG_DIR):
                out.append((fn, f.f_lineno, f.f_code.co_name))
            f = f.f_back
        return tuple(out)

    def _nested(self, st: ThreadState, lock: Any) -> None:
        """Called before a blocking acquire while the thread holds locks."""
        if st.busy:
            return
        key = lock._key
        if key is None:
            return
        held = st.held
        keys = [h._key for h in held]
        chain: tuple | None = None
        if key not in keys:
            chain = (*keys, key)
            if chain in st.chains:
                return
        st.busy = True
        try:
            stack = self._stack()
            with self._mu:
                if _LIST_ONLY > 0:
                    # A lock that was acquired and then thrown away without a
                    # release (``lock.acquire(); del lock``) can never be
                    # released, so it is not "held" in any useful sense. If
                    # our list is the only thing still referring to it,
                    # forget it; otherwise it would look like an outer lock
                    # around everything this thread does from now on.
                    i = len(held) - 1
                    while i >= 0:
                        try:
                            if _getrefcount(held[i]) <= _LIST_ONLY:
                                del held[i]
                                self.abandoned += 1
                        except IndexError:
                            pass
                        i -= 1
                live = []
                for h in tuple(held):
                    if h._plain and (h._owner is not st or not h._lk.locked()):
                        # Released by another thread: no longer held.
                        try:
                            held.remove(h)
                        except ValueError:
                            pass
                        if h._owner is st:
                            h._owner = None
                        continue
                    if h._key is not None:
                        live.append(h)
                lockset = frozenset(h._key for h in live)
                serials = None
                for h in live:
                    if h is lock:
                        if getattr(h, "_nonreentrant", False):
                            # Looks like a thread waiting for itself. It is
                            # only a deadlock if nobody else releases the
                            # lock; see _handoff().
                            st.selfwait = lock
                            self.self_deadlocks[st.serial] = (
                                key,
                                Context(st.serial, self._name(st), stack),
                            )
                            self.version += 1
                        continue
                    if h._key == key:
                        if serials is None:
                            serials = frozenset(x._serial for x in live)
                        self._nest_edge(h, lock, st, serials, stack)
                        continue
                    self._edge(self.graph, self.edges, h._key, key, st, lockset, stack)
            if chain is not None:
                if len(st.chains) > 100000:
                    st.chains.clear()
                st.chains.add(chain)
        finally:
            st.busy = False

    def _handoff(self, st: ThreadState) -> None:
        """The "self-deadlock" acquire succeeded: another thread released the
        lock, so it was a hand-off (lock used as a signal), not a deadlock."""
        st.selfwait = None
        st.busy = True
        try:
            with self._mu:
                if self.self_deadlocks.pop(st.serial, None) is not None:
                    self.handoffs += 1
                    self.version += 1
        finally:
            st.busy = False

    def _edge(
        self,
        graph: OrderGraph,
        edges: dict[tuple[int, int], EdgeInfo],
        a: int,
        b: int,
        st: ThreadState,
        lockset: frozenset,
        stack: tuple,
    ) -> None:
        info = edges.get((a, b))
        if info is None:
            info = edges[(a, b)] = EdgeInfo()
            graph.add_edge(a, b)
            self.version += 1
        by_thread = info.contexts.get(lockset)
        if by_thread is None:
            if len(info.contexts) >= MAX_LOCKSETS_PER_EDGE:
                info.dropped += 1
                self.dropped_contexts += 1
                return
            by_thread = info.contexts[lockset] = {}
        if st.serial in by_thread:
            return
        if len(by_thread) >= MAX_THREADS_PER_LOCKSET:
            return
        by_thread[st.serial] = Context(st.serial, self._name(st), stack)
        self.version += 1

    def _nest_edge(
        self, h: Any, lock: Any, st: ThreadState, serials: frozenset, stack: tuple
    ) -> None:
        a, b = h._serial, lock._serial
        if (a, b) not in self.nest_edges and len(self.nest_edges) >= self.max_nest_edges:
            self.dropped_nest_edges += 1
            return
        self.nest_class[a] = h._key
        self.nest_class[b] = lock._key
        self._edge(self.nest, self.nest_edges, a, b, st, serials, stack)

    def _wait_holding(self, st: ThreadState, cond: Any, cond_lock: Any) -> None:
        """Condition.wait() with no timeout while other locks stay held."""
        if st.busy:
            return
        others = [h for h in st.held if h is not cond_lock and h._key is not None]
        if not others:
            return
        st.busy = True
        try:
            stack = self._stack()
            with self._mu:
                entry = self.wait_held.get(id(cond))
                if entry is None:
                    if len(self.wait_held) >= 1000:
                        return
                    entry = self.wait_held[id(cond)] = (cond, {})
                for h in others:
                    if h._serial not in entry[1] and len(entry[1]) < 16:
                        entry[1][h._serial] = (h._key, Context(st.serial, self._name(st), stack))
                        self.version += 1
        finally:
            st.busy = False

    # --------------------------------------------------------------- analysis

    def stats(self) -> dict:
        cycles = self._cache[2] if self._cache and self._cache[0] == self.version else {}
        return {
            "mode": "per-instance" if self.per_instance else "lock-class",
            "locks_created": self.locks_created,
            "lock_classes": len(self.nodes),
            "edges": self.graph.edge_count,
            "same_class_edges": self.nest.edge_count,
            "threads_seen": self._state_serial,
            "untracked_locks": self.untracked,
            "lock_handoffs": self.handoffs,
            "abandoned_while_held": self.abandoned,
            "dropped_contexts": self.dropped_contexts,
            "dropped_same_class_edges": self.dropped_nest_edges,
            "graph_is_acyclic": not (self.graph.has_cycle or self.nest.has_cycle),
            **cycles,
        }

    def analyze(self, max_len: int = 8, max_cycles: int = 200) -> list[Finding]:
        """Turn the graph into findings. Cheap when nothing has changed."""
        st = self.state()
        if st.busy:
            return []
        st.busy = True
        try:
            with self._mu:
                if self._cache is not None and self._cache[0] == self.version:
                    return list(self._cache[1])
                findings: list[Finding] = []
                cyc, trunc1 = self.graph.cycles(max_len, max_cycles)
                for c in cyc:
                    findings.append(self._classify(c, self.edges, nest=False))
                ncyc, trunc2 = self.nest.cycles(max_len, max_cycles)
                in_cycle: set[int] = set()
                for c in ncyc:
                    in_cycle.add(self.nest_class[c[0]])
                    findings.append(self._classify(c, self.nest_edges, nest=True))
                findings.extend(self._nesting_notes(in_cycle))
                findings.extend(self._self_deadlock_findings())
                findings.extend(self._nested_monitor_findings())
                findings = _dedupe(findings)
                findings.sort(key=lambda f: (-SEVERITY_RANK[f.severity], f.kind, f.fingerprint))
                extra = {
                    "cycles": len(cyc) + len(ncyc),
                    "cycle_search_truncated": trunc1 or trunc2,
                }
                self._cache = (self.version, findings, extra)
                return list(findings)
        finally:
            st.busy = False

    def _node_name(self, key: int, nest: bool) -> str:
        if nest:
            return f"{self.nodes[self.nest_class[key]].name} instance #{key}"
        return self.nodes[key].name

    def _lockset_names(self, lockset: frozenset, nest: bool) -> list[str]:
        if nest:
            return sorted(f"lock #{s}" for s in lockset)
        return sorted(self.nodes[k].name for k in lockset if k in self.nodes)

    def _classify(self, cycle: list[int], edges: dict, nest: bool) -> Finding:
        n = len(cycle)
        pairs = [(cycle[i], cycle[(i + 1) % n]) for i in range(n)]
        cands = [edges[p].candidates() for p in pairs]

        def search(distinct_threads: bool, disjoint: bool):
            budget = [CLASSIFY_BUDGET]
            chosen: list[tuple[frozenset, Context]] = []

            def rec(i: int) -> bool | None:
                if i == n:
                    return True
                for ls, ctx in cands[i]:
                    budget[0] -= 1
                    if budget[0] < 0:
                        return None
                    ok = True
                    for ls2, ctx2 in chosen:
                        if distinct_threads and ctx2.thread_serial == ctx.thread_serial:
                            ok = False
                            break
                        if disjoint and not ls.isdisjoint(ls2):
                            ok = False
                            break
                    if not ok:
                        continue
                    chosen.append((ls, ctx))
                    r = rec(i + 1)
                    if r:
                        return True
                    chosen.pop()
                    if r is None:
                        return None
                return False

            r = rec(0)
            return r, list(chosen)

        names = [self._node_name(k, nest) for k in cycle]
        gates: list[str] = []
        unverified = False
        r, witness = search(True, True)
        if r is None:
            # Too many observations to check them all: stay on the safe side.
            unverified = True
            witness = [c[0] for c in cands]
            kind, severity = "potential-deadlock", "error"
        elif r:
            kind, severity = "potential-deadlock", "error"
        else:
            r2, witness = search(False, True)
            if r2:
                kind, severity = "single-thread-cycle", "warning"
            else:
                r3, witness = search(True, False)
                if not r3:
                    witness = [c[0] for c in cands]
                kind, severity = "gated-cycle", "note"
                common: set = set()
                for i in range(n):
                    for j in range(i + 1, n):
                        common |= witness[i][0] & witness[j][0]
                gates = self._lockset_names(frozenset(common), nest)

        edge_dicts = []
        for (a, b), (ls, ctx) in zip(pairs, witness, strict=True):
            info = edges[(a, b)]
            threads = sorted({c.thread_name for _, c in info.candidates()})
            edge_dicts.append(
                {
                    "from": self._node_name(a, nest),
                    "to": self._node_name(b, nest),
                    "thread": ctx.thread_name,
                    "all_threads": threads,
                    "holding": self._lockset_names(ls, nest),
                    "stack": [list(fr) for fr in ctx.stack],
                }
            )

        arrow = " -> ".join([*names, names[0]])
        if nest:
            cls = self.nodes[self.nest_class[cycle[0]]]
            ids = [cls.key]
            fp_parts = ["same-class", cls.stable_id]
            where = f"{n} locks of the same lock class ({cls.name})"
        else:
            ids = list(cycle)
            stable = [self.nodes[k].stable_id for k in cycle]
            i = stable.index(min(stable))
            fp_parts = stable[i:] + stable[:i]
            where = f"{n} lock classes"
        if kind == "potential-deadlock":
            title = f"Potential deadlock: lock-order inversion between {where}"
            detail = (
                "Different threads took these locks in conflicting orders, and no common "
                "outer lock protects them. If the threads interleave at the wrong moment, "
                "each ends up holding one lock and waiting for the next, forever."
            )
            if unverified:
                detail += " (Too many observations to check every combination; reported as-is.)"
        elif kind == "single-thread-cycle":
            title = f"Lock-order inversion seen on too few threads ({where})"
            detail = (
                "The orders conflict, but in this run the conflicting acquisitions were not "
                "made by enough different threads to deadlock. It becomes a real deadlock "
                "as soon as different threads run these code paths at the same time."
            )
        else:
            title = f"Cycle guarded by a gate lock ({where})"
            detail = (
                "The orders conflict, but every conflicting acquisition was made while "
                "holding a common outer lock, so the threads cannot interleave here. "
                "Not a deadlock as long as that gate lock is always taken first."
            )
        return Finding(
            kind=kind,
            severity=severity,
            title=title,
            detail=f"{detail} Cycle: {arrow}",
            locks=names,
            lock_ids=ids,
            edges=edge_dicts,
            gates=gates,
            fingerprint=_fingerprint(kind, fp_parts),
        )

    def _nesting_notes(self, in_cycle: set[int]) -> list[Finding]:
        per_class: dict[int, list[tuple[int, int]]] = {}
        for a, b in self.nest_edges:
            per_class.setdefault(self.nest_class[a], []).append((a, b))
        out = []
        for ckey, pairs in per_class.items():
            if ckey in in_cycle:
                continue
            node = self.nodes[ckey]
            ls, ctx = self.nest_edges[pairs[0]].first()
            out.append(
                Finding(
                    kind="same-class-nesting",
                    severity="note",
                    title=f"Two locks of the same class nested ({node.name})",
                    detail=(
                        f"{len(pairs)} ordered pair(s) of instances were nested and every "
                        "pair was consistent with one order in this run. This is only safe "
                        "if the code always orders the two instances the same way (for "
                        "example by id). If the test never tried the opposite direction, "
                        "an inversion could still be hiding here."
                    ),
                    locks=[node.name],
                    lock_ids=[ckey],
                    edges=[
                        {
                            "from": self._node_name(pairs[0][0], True),
                            "to": self._node_name(pairs[0][1], True),
                            "thread": ctx.thread_name,
                            "all_threads": [ctx.thread_name],
                            "holding": self._lockset_names(ls, True),
                            "stack": [list(fr) for fr in ctx.stack],
                        }
                    ],
                    gates=[],
                    fingerprint=_fingerprint("same-class-nesting", [node.stable_id]),
                )
            )
        return out

    def _self_deadlock_findings(self) -> list[Finding]:
        out = []
        for key, ctx in self.self_deadlocks.values():
            node = self.nodes[key]
            out.append(
                Finding(
                    kind="self-deadlock",
                    severity="error",
                    title=f"Thread re-acquired a non-reentrant lock it already holds ({node.name})",
                    detail=(
                        "A blocking acquire() with no timeout was made on a plain Lock by "
                        "the thread that already holds it, and the acquire never "
                        "returned: the thread is waiting for itself. Use an RLock if "
                        "re-entry is intended."
                    ),
                    locks=[node.name],
                    lock_ids=[key],
                    edges=[
                        {
                            "from": node.name,
                            "to": node.name,
                            "thread": ctx.thread_name,
                            "all_threads": [ctx.thread_name],
                            "holding": [node.name],
                            "stack": [list(fr) for fr in ctx.stack],
                        }
                    ],
                    gates=[],
                    fingerprint=_fingerprint("self-deadlock", [node.stable_id]),
                )
            )
        return out

    def _nested_monitor_findings(self) -> list[Finding]:
        out = []
        for cond, held in self.wait_held.values():
            common = getattr(cond, "_lo_common", None)
            if not common:
                # No notify seen, or at least one notify made without the lock.
                continue
            for serial, (key, ctx) in held.items():
                if serial not in common or key not in self.nodes:
                    continue
                node = self.nodes[key]
                out.append(
                    Finding(
                        kind="nested-monitor",
                        severity="error",
                        title=(
                            "Condition.wait() while holding a lock every notifier needs "
                            f"({node.name})"
                        ),
                        detail=(
                            "A thread called wait() with no timeout while still holding "
                            "another lock, and every notify() seen on this condition was "
                            "made while holding that same lock. wait() releases only the "
                            "condition's own lock, so the notifier can never get in and the "
                            "waiter is never woken (nested monitor lockout)."
                        ),
                        locks=[node.name],
                        lock_ids=[key],
                        edges=[
                            {
                                "from": node.name,
                                "to": "Condition.wait()",
                                "thread": ctx.thread_name,
                                "all_threads": [ctx.thread_name],
                                "holding": [node.name],
                                "stack": [list(fr) for fr in ctx.stack],
                            }
                        ],
                        gates=[],
                        fingerprint=_fingerprint("nested-monitor", [node.stable_id]),
                    )
                )
        return out

    # ----------------------------------------------------------------- export

    def to_dict(self) -> dict:
        """Everything needed to rebuild a report later (see ``report.py``)."""
        findings = self.analyze()
        st = self.state()
        st.busy = True
        try:
            with self._mu:
                nodes = [
                    {
                        "id": n.key,
                        "name": n.name,
                        "kind": n.kind,
                        "file": n.file,
                        "line": n.line,
                        "func": n.func,
                        "instances": n.instances,
                    }
                    for n in self.nodes.values()
                ]
                edges = []
                for (a, b), info in self.edges.items():
                    ls, ctx = info.first()
                    edges.append(
                        {
                            "from": a,
                            "to": b,
                            "threads": sorted({c.thread_name for _, c in info.candidates()}),
                            "locksets": len(info.contexts),
                            "first_thread": ctx.thread_name,
                            "first_stack": [list(fr) for fr in ctx.stack],
                        }
                    )
                stats = self.stats()
        finally:
            st.busy = False
        return {
            "stats": stats,
            "nodes": nodes,
            "edges": edges,
            "findings": [f.to_dict() for f in findings],
        }


def _fingerprint(kind: str, parts: list[str]) -> str:
    h = hashlib.sha256()
    h.update(kind.encode("utf-8"))
    for p in parts:
        h.update(b"\0")
        h.update(p.encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def _dedupe(findings: list[Finding]) -> list[Finding]:
    """Keep one finding per fingerprint (the most severe one)."""
    best: dict[str, Finding] = {}
    for f in findings:
        cur = best.get(f.fingerprint)
        if cur is None or SEVERITY_RANK[f.severity] > SEVERITY_RANK[cur.severity]:
            best[f.fingerprint] = f
    return list(best.values())
