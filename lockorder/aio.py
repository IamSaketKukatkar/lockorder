"""Separate mode for ``asyncio.Lock`` (experimental).

Tasks on one event loop can deadlock on ``asyncio.Lock`` exactly like threads
do on ``threading.Lock``: task 1 holds A and awaits B, task 2 holds B and
awaits A. The same lock-order graph finds this; the only difference is that
"who holds what" is tracked per *task* instead of per thread.

This uses its own detector, so asyncio locks and threading locks are never
mixed in one graph. There is no watchdog for this mode.
"""

from __future__ import annotations

import asyncio
import weakref
from typing import Any

from .detector import Detector, ThreadState

_original_lock = asyncio.Lock
_current: tuple[Detector, type] | None = None


def make_lock_class(det: Detector) -> type:
    """Build an ``asyncio.Lock`` subclass that reports to ``det``."""
    states: weakref.WeakKeyDictionary[Any, ThreadState] = weakref.WeakKeyDictionary()

    def task_state() -> ThreadState:
        task = asyncio.current_task()
        st = states.get(task)
        if st is None:
            name = task.get_name() if task is not None else "no-task"
            st = det._new_state(name=f"task {name}", store=False)
            st.ident = 0
            states[task] = st
        return st

    class Lock(_original_lock):
        _plain = False
        _nonreentrant = True

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._owner = None
            det.register(self, "asyncio.Lock")

        async def acquire(self) -> bool:
            st = task_state()
            if st.held:
                det._nested(st, self)
            st.waiting = (self, -1)
            try:
                await super().acquire()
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
                self._owner = None
                try:
                    st.held.remove(self)
                except ValueError:
                    pass
            super().release()

    Lock.__qualname__ = "Lock"
    return Lock


def install(per_instance: bool = False, stack_depth: int = 12) -> Detector:
    """Replace ``asyncio.Lock``. Returns the (separate) asyncio detector."""
    global _current
    if _current is not None:
        return _current[0]
    det = Detector(per_instance=per_instance, stack_depth=stack_depth)
    cls = make_lock_class(det)
    asyncio.Lock = cls  # type: ignore[misc]
    asyncio.locks.Lock = cls  # type: ignore[misc]
    _current = (det, cls)
    return det


def uninstall() -> Detector | None:
    global _current
    if _current is None:
        return None
    asyncio.Lock = _original_lock  # type: ignore[misc]
    asyncio.locks.Lock = _original_lock  # type: ignore[misc]
    det = _current[0]
    _current = None
    return det
