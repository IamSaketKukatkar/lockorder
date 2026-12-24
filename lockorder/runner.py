"""Running a script or module under the detector (``lockorder run``)."""

from __future__ import annotations

import os
import runpy
import sys
import threading
import traceback

from . import wrappers
from .detector import Detector
from .watchdog import DeadlockReport, Watchdog

EXIT_DEADLOCK = 3


def run_target(
    script: str | None,
    module: str | None,
    args: list[str],
    detector_options: dict,
    watchdog_options: dict | None,
    on_deadlock,
) -> tuple[Detector, int]:
    """Install, run the program in this process, uninstall.

    Returns the detector and the program's own exit code (0 if it finished
    normally, 1 for an uncaught exception, 130 for Ctrl-C, or whatever it
    passed to ``sys.exit``).
    """
    det = wrappers.install(**detector_options)
    wd = None
    if watchdog_options is not None:

        def report(rep: DeadlockReport) -> None:
            on_deadlock(det, rep)

        wd = Watchdog(det, on_report=report, **watchdog_options)
        wd.start()

    saved_argv = sys.argv[:]
    saved_path = sys.path[:]
    code = 0
    try:
        if module is not None:
            sys.argv = [module, *args]
            if "" not in sys.path and os.getcwd() not in sys.path:
                sys.path.insert(0, os.getcwd())
            runpy.run_module(module, run_name="__main__", alter_sys=True)
        elif script is not None:
            sys.argv = [script, *args]
            sys.path.insert(0, os.path.dirname(os.path.abspath(script)))
            runpy.run_path(script, run_name="__main__")
        _join_other_threads()
    except SystemExit as exc:
        code = _exit_code(exc)
    except KeyboardInterrupt:
        code = 130
    except BaseException:  # noqa: BLE001 - show the program's own traceback, like python does
        traceback.print_exc()
        code = 1
    finally:
        sys.argv = saved_argv
        sys.path[:] = saved_path
        if wd is not None:
            wd.stop()
        wrappers.uninstall()
    return det, code


def _exit_code(exc: SystemExit) -> int:
    if exc.code is None:
        return 0
    if isinstance(exc.code, int):
        return exc.code
    print(exc.code, file=sys.stderr)
    return 1


def _join_other_threads() -> None:
    """Wait for non-daemon threads, as the interpreter would at exit."""
    me = threading.current_thread()
    for t in threading.enumerate():
        if t is not me and not t.daemon:
            t.join()
