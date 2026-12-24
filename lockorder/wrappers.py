"""Instrumented versions of the ``threading`` primitives.

``make_primitives(detector)`` builds ``Lock``, ``RLock``, ``Condition``,
``Semaphore`` and ``BoundedSemaphore`` classes that behave like the originals
and report to one detector. ``install()`` swaps them into the ``threading``
module; ``uninstall()`` puts the originals back.

Each wrapper keeps the real lock inside and calls it for the actual locking,
so the program's behaviour is unchanged. Before a *blocking* acquire, while
the thread already holds something, it calls ``detector._nested`` so the
order is recorded even if the acquire then blocks forever.

Try-locks (``blocking=False``) and acquires with a timeout add no edge: they
give up instead of waiting forever, so on their own they cannot be part of a
deadlock. This is what the kernel's lockdep does for trylocks. Once such a
lock is held it still counts as held for whatever is taken next.
"""

from __future__ import annotations

import _thread
import threading
from types import SimpleNamespace
from typing import Any

from .detector import Detector

_alloc = _thread.allocate_lock
_RawLockType = type(_alloc())

# The originals, captured at import time, before anything is patched.
_ORIGINALS = {
    "Lock": threading.Lock,
    "RLock": threading.RLock,
    "Condition": threading.Condition,
    "Semaphore": threading.Semaphore,
    "BoundedSemaphore": threading.BoundedSemaphore,
}
_RealRLock = threading.RLock
_RealCondition = threading.Condition
_RealSemaphore = threading.Semaphore
_RealBoundedSemaphore = threading.BoundedSemaphore


class _LockMeta(type):
    """Lets ``isinstance(raw_lock, threading.Lock)`` keep working after install."""

    def __instancecheck__(cls, obj: Any) -> bool:
        return type.__instancecheck__(cls, obj) or isinstance(obj, _RawLockType)


def make_primitives(det: Detector) -> SimpleNamespace:
    """Build wrapper classes bound to ``det``."""
    tls = det._tls
    new_state = det._new_state
    nested = det._nested
    register = det.register
    strict = det.strict_timeouts

    class Lock(metaclass=_LockMeta):
        """Drop-in replacement for ``threading.Lock``."""

        __slots__ = ("_lk", "_key", "_serial", "_owner", "__weakref__")
        _plain = True
        _nonreentrant = True

        def __init__(self) -> None:
            self._lk = _alloc()
            self._owner = None
            register(self, "Lock")

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            lk = self._lk
            if timeout == -1:
                if not blocking:
                    if not lk.acquire(False):
                        return False
                else:
                    if st.held:
                        nested(st, self)
                    if not lk.acquire(False):
                        st.waiting = (self, -1)
                        try:
                            lk.acquire()
                        finally:
                            st.waiting = None
                        if st.selfwait is not None:
                            det._handoff(st)
            else:
                # A timeout was given. Hand the arguments to the real lock
                # unchanged, so that it raises exactly the errors it always
                # does for bad values (negative, too large, non-blocking).
                if strict and blocking and st.held and timeout >= 0:
                    nested(st, self)
                st.waiting = (self, timeout)
                try:
                    ok = lk.acquire(blocking, timeout)
                finally:
                    st.waiting = None
                if st.selfwait is not None:
                    det._handoff(st)
                if not ok:
                    return False
            self._owner = st
            st.held.append(self)
            return True

        def __enter__(self) -> bool:
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            if st.held:
                nested(st, self)
            lk = self._lk
            if not lk.acquire(False):
                st.waiting = (self, -1)
                try:
                    lk.acquire()
                finally:
                    st.waiting = None
                if st.selfwait is not None:
                    det._handoff(st)
            self._owner = st
            st.held.append(self)
            return True

        def release(self) -> None:
            st = self._owner
            if st is not None:
                # Bookkeeping first, so nobody is ever listed as the owner of
                # a lock that is already free. ``st`` may be another thread's
                # state: a plain Lock can be released by any thread.
                self._owner = None
                held = st.held
                if held and held[-1] is self:
                    held.pop()
                else:
                    try:
                        held.remove(self)
                    except ValueError:
                        pass
            self._lk.release()

        def __exit__(self, t: object, v: object, tb: object) -> None:
            # Same as release(), written out to save a method call.
            st = self._owner
            if st is not None:
                self._owner = None
                held = st.held
                if held and held[-1] is self:
                    held.pop()
                else:
                    try:
                        held.remove(self)
                    except ValueError:
                        pass
            self._lk.release()

        def locked(self) -> bool:
            return self._lk.locked()

        def _at_fork_reinit(self) -> None:
            reinit = getattr(self._lk, "_at_fork_reinit", None)
            if reinit is not None:
                reinit()
            else:  # Windows has no fork, so its locks lack this method
                self._lk = _alloc()
            self._owner = None

        # Condition uses these three if the lock has them.
        def _release_save(self) -> None:
            self.release()

        def _acquire_restore(self, _state: object) -> None:
            self.acquire()

        def _is_owned(self) -> bool:
            if self._lk.acquire(False):
                self._lk.release()
                return False
            return True

        def __repr__(self) -> str:
            state = "locked" if self._lk.locked() else "unlocked"
            return f"<{state} lockorder Lock object #{self._serial} at {id(self):#x}>"

    class RLock:
        """Drop-in replacement for ``threading.RLock``."""

        __slots__ = ("_lk", "_key", "_serial", "_owner", "_count", "__weakref__")
        _plain = False
        _nonreentrant = False

        def __init__(self) -> None:
            self._lk = _RealRLock()
            self._owner = None
            self._count = 0
            register(self, "RLock")

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            lk = self._lk
            if self._owner is st:
                # Re-entry by the owner: cannot block, adds no ordering.
                lk.acquire(blocking, timeout)
                self._count += 1
                return True
            if timeout == -1:
                if not blocking:
                    if not lk.acquire(False):
                        return False
                else:
                    if st.held:
                        nested(st, self)
                    if not lk.acquire(False):
                        st.waiting = (self, -1)
                        try:
                            lk.acquire()
                        finally:
                            st.waiting = None
            else:
                if strict and blocking and st.held and timeout >= 0:
                    nested(st, self)
                st.waiting = (self, timeout)
                try:
                    ok = lk.acquire(blocking, timeout)
                finally:
                    st.waiting = None
                if not ok:
                    return False
            self._owner = st
            st.held.append(self)
            return True

        def __enter__(self) -> bool:
            # Same as acquire(), written out to save a method call.
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            lk = self._lk
            if self._owner is st:
                lk.acquire()
                self._count += 1
                return True
            if st.held:
                nested(st, self)
            if not lk.acquire(False):
                st.waiting = (self, -1)
                try:
                    lk.acquire()
                finally:
                    st.waiting = None
            self._owner = st
            st.held.append(self)
            return True

        def release(self) -> None:
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            if self._owner is not st:
                self._lk.release()  # raises RuntimeError, like the original
                return
            if self._count:
                self._count -= 1
            else:
                self._owner = None
                held = st.held
                if held and held[-1] is self:
                    held.pop()
                else:
                    try:
                        held.remove(self)
                    except ValueError:
                        pass
            self._lk.release()

        def __exit__(self, t: object, v: object, tb: object) -> None:
            self.release()

        def locked(self) -> bool:
            if hasattr(self._lk, "locked"):
                return bool(self._lk.locked())
            if self._lk.acquire(False):
                # We got it: either it was free, or we already own it.
                owned = self._owner is not None
                self._lk.release()
                return owned
            return True

        def _is_owned(self) -> bool:
            return bool(self._lk._is_owned())

        def _recursion_count(self) -> int:
            try:
                st = tls.st
            except AttributeError:
                return 0
            return self._count + 1 if self._owner is st else 0

        def _release_save(self) -> tuple:
            # Condition.wait(): give the lock up completely, however deep.
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            if self._owner is not st:
                raise RuntimeError("cannot release un-acquired lock")
            count = self._count
            self._count = 0
            self._owner = None
            try:
                st.held.remove(self)
            except ValueError:
                pass
            return (count, self._lk._release_save())

        def _acquire_restore(self, state: tuple) -> None:
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            count, inner = state
            if st.held:
                # Waking up from wait() re-takes the lock while holding
                # whatever else the thread kept: that is a real ordering.
                nested(st, self)
            st.waiting = (self, -1)
            try:
                self._lk._acquire_restore(inner)
            finally:
                st.waiting = None
            self._owner = st
            self._count = count
            st.held.append(self)

        def _at_fork_reinit(self) -> None:
            reinit = getattr(self._lk, "_at_fork_reinit", None)
            if reinit is not None:
                reinit()
            else:  # Windows has no fork, so its locks lack this method
                self._lk = _RealRLock()
            self._owner = None
            self._count = 0

        def __repr__(self) -> str:
            owner = self._owner
            state = "locked" if owner is not None else "unlocked"
            return (
                f"<{state} lockorder RLock object #{self._serial} "
                f"owner={owner.ident if owner is not None else 0} "
                f"count={self._count + 1 if owner is not None else 0} at {id(self):#x}>"
            )

    class Condition(_RealCondition):
        """``threading.Condition`` whose default lock is an instrumented RLock."""

        # Locks held by every notify() seen so far (None: no notify yet).
        _lo_common: frozenset | None = None

        def __init__(self, lock: Any = None) -> None:
            if lock is None:
                lock = RLock()
            super().__init__(lock)

        def wait(self, timeout: float | None = None) -> bool:
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            held = st.held
            if held and (timeout is None or strict):
                if len(held) > 1 or held[0] is not self._lock:
                    det._wait_holding(st, self, self._lock)
            st.cond = (self, timeout)
            try:
                return super().wait(timeout)
            finally:
                st.cond = None

        def wait_for(self, predicate: Any, timeout: float | None = None) -> Any:
            # Calling wait_for() shows the intent to wait here even when the
            # predicate happens to be true already, so record it up front.
            try:
                st = tls.st
            except AttributeError:
                st = new_state()
            held = st.held
            if held and (timeout is None or strict):
                if len(held) > 1 or held[0] is not self._lock:
                    det._wait_holding(st, self, self._lock)
            return super().wait_for(predicate, timeout)

        def notify(self, n: int = 1) -> None:
            common = self._lo_common
            if common is None or common:
                try:
                    st = tls.st
                except AttributeError:
                    st = new_state()
                lk = self._lock
                now = frozenset(h._serial for h in st.held if h is not lk)
                self._lo_common = now if common is None else common & now
            super().notify(n)

        def notify_all(self) -> None:
            self.notify(len(self._waiters))

        notifyAll = notify_all

    def _sem_acquire(real_acquire, self, blocking, timeout):
        try:
            st = tls.st
        except AttributeError:
            st = new_state()
        if blocking:
            if st.held and (timeout is None or strict):
                nested(st, self)
        elif timeout is not None:
            raise ValueError("can't specify timeout for non-blocking acquire")
        if real_acquire(self, False):
            return True
        if not blocking:
            return False
        st.waiting = (self, -1 if timeout is None else timeout)
        try:
            return real_acquire(self, True, timeout)
        finally:
            st.waiting = None

    def _sem_enter(self) -> bool:
        self.acquire()
        # Used as ``with sem:``: the same thread will release it, so it is
        # treated as held (a mutex). A bare acquire() is not, because a
        # semaphore used as a signal is released by somebody else.
        self._lo_holders.append(tls.st)
        tls.st.held.append(self)
        return True

    def _sem_exit(self, *exc: object) -> None:
        st = tls.st
        try:
            st.held.remove(self)
        except ValueError:
            pass
        try:
            self._lo_holders.remove(st)
        except ValueError:
            pass
        self.release()

    def _sem_init(self, value: int, kind: str) -> None:
        # Same fields as threading.Semaphore.__init__, but the internal
        # condition gets a raw lock: it is an implementation detail and
        # should not show up in the graph.
        if value < 0:
            raise ValueError("semaphore initial value must be >= 0")
        self._cond = _RealCondition(_alloc())
        self._value = value
        self._lo_holders = []
        self._owner = None
        register(self, kind)

    class Semaphore(_RealSemaphore):
        """``threading.Semaphore`` that records what is held when it blocks."""

        _plain = False
        _nonreentrant = False

        def __init__(self, value: int = 1) -> None:
            _sem_init(self, value, "Semaphore")

        def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
            return _sem_acquire(_RealSemaphore.acquire, self, blocking, timeout)

        __enter__ = _sem_enter
        __exit__ = _sem_exit

        def __repr__(self) -> str:
            return f"<lockorder.Semaphore at {id(self):#x}: value={self._value}>"

    class BoundedSemaphore(_RealBoundedSemaphore):
        """``threading.BoundedSemaphore`` with the same instrumentation."""

        _plain = False
        _nonreentrant = False

        def __init__(self, value: int = 1) -> None:
            _sem_init(self, value, "BoundedSemaphore")
            self._initial_value = value

        def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
            return _sem_acquire(_RealBoundedSemaphore.acquire, self, blocking, timeout)

        __enter__ = _sem_enter
        __exit__ = _sem_exit

        def __repr__(self) -> str:
            return (
                f"<lockorder.BoundedSemaphore at {id(self):#x}: "
                f"value={self._value}/{self._initial_value}>"
            )

    for cls in (Lock, RLock, Condition, Semaphore, BoundedSemaphore):
        cls.__module__ = "lockorder.wrappers"
        cls.__qualname__ = cls.__name__
    return SimpleNamespace(
        Lock=Lock,
        RLock=RLock,
        Condition=Condition,
        Semaphore=Semaphore,
        BoundedSemaphore=BoundedSemaphore,
        detector=det,
    )


# ------------------------------------------------------------------ install

_install_mu = _alloc()
_current: SimpleNamespace | None = None


def install(
    per_instance: bool = False,
    strict_timeouts: bool = False,
    stack_depth: int = 12,
    detector: Detector | None = None,
) -> Detector:
    """Replace the ``threading`` primitives with instrumented ones.

    Only locks created *after* this call are seen. Call it as early as
    possible, before the code under test is imported. Returns the detector.
    Calling it twice returns the detector that is already installed.
    """
    global _current
    with _install_mu:
        if _current is not None:
            return _current.detector
        det = detector or Detector(
            per_instance=per_instance, strict_timeouts=strict_timeouts, stack_depth=stack_depth
        )
        prims = make_primitives(det)
        for name in _ORIGINALS:
            setattr(threading, name, getattr(prims, name))
        _current = prims
        return det


def uninstall() -> Detector | None:
    """Put the original primitives back. Returns the detector that was active.

    Locks that were created while installed keep working; they simply stay
    instrumented until they are garbage collected.
    """
    global _current
    with _install_mu:
        if _current is None:
            return None
        for name, original in _ORIGINALS.items():
            setattr(threading, name, original)
        det = _current.detector
        _current = None
        return det


def __getattr__(name: str) -> Any:
    """``lockorder.wrappers.Lock`` etc.: the installed class, or the original.

    This exists for pickling. ``multiprocessing`` pickles ``threading.Lock``
    itself (the callable) when it starts a manager process. Pickle stores a
    class as "module + name", so the installed classes must be reachable
    under their names here. In the child process, where nothing is
    installed, the same names give the original primitives.
    """
    if name in _ORIGINALS:
        cur = _current
        return getattr(cur, name) if cur is not None else _ORIGINALS[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def installed() -> bool:
    return _current is not None


def get_detector() -> Detector | None:
    """The detector of the current ``install()``, or ``None``."""
    cur = _current
    return cur.detector if cur is not None else None


def set_class(lock: Any, name: str) -> None:
    """Give ``lock`` a named lock class instead of its creation site.

    Useful when many unrelated locks are created by one helper function and
    would otherwise share a class.
    """
    det = get_detector()
    if det is None:
        raise RuntimeError("lockorder is not installed")
    det.set_class(lock, name)
