"""pytest plugin: fail the test session when a lock-order inversion is found.

Enable it with ``--lockorder`` (the plugin is registered through an entry
point, or load it explicitly with ``-p lockorder.pytest_plugin``).

The locks are instrumented in ``pytest_configure``. Anything that created its
locks before that (pytest itself, modules imported by plugins that load
earlier) is not seen. To see everything, use
``lockorder run -m pytest ...`` instead, which installs before pytest starts.
"""

from __future__ import annotations

import pytest

from . import wrappers
from .report import (
    ReportError,
    apply_baseline,
    build_document,
    failing,
    load_baseline,
    make_baseline,
    render_json,
    render_sarif,
    render_text,
    write_text,
)

_KEY = "_lockorder_plugin_state"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("lockorder", "potential deadlock detection")
    group.addoption("--lockorder", action="store_true", help="detect lock-order inversions")
    group.addoption(
        "--lockorder-fail-on",
        choices=("error", "warning", "note", "never"),
        default="warning",
        help="lowest severity that fails the session (default: warning)",
    )
    group.addoption(
        "--lockorder-per-instance", action="store_true", help="one node per lock object"
    )
    group.addoption("--lockorder-baseline", metavar="FILE", help="accepted findings")
    group.addoption("--lockorder-update-baseline", metavar="FILE", help="write a baseline file")
    group.addoption("--lockorder-json", metavar="FILE", help="write the JSON report")
    group.addoption("--lockorder-sarif", metavar="FILE", help="write a SARIF 2.1.0 report")
    group.addoption("--lockorder-html", metavar="FILE", help="write the HTML report")


class _State:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.owns_install = not wrappers.installed()
        self.det = wrappers.install(per_instance=config.getoption("lockorder_per_instance"))
        self.version = self.det.version
        self.seen: set[str] = set()
        self.tests: dict[str, list[str]] = {}
        self.doc: dict | None = None
        self.baseline: set[str] = set()
        path = config.getoption("lockorder_baseline")
        if path:
            try:
                self.baseline = load_baseline(path)
            except ReportError as exc:
                raise pytest.UsageError(f"lockorder: {exc}") from None


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("lockorder", default=False):
        setattr(config, _KEY, _State(config))


def pytest_unconfigure(config: pytest.Config) -> None:
    state = getattr(config, _KEY, None)
    if state is not None:
        if state.owns_install:
            wrappers.uninstall()
        delattr(config, _KEY)


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    state: _State | None = getattr(item.config, _KEY, None)
    if state is None or state.det.version == state.version:
        return
    # Something new was recorded during this test: remember which test first
    # showed each finding. analyze() is O(1) while the graph has no cycle.
    state.version = state.det.version
    for f in state.det.analyze():
        if f.fingerprint not in state.seen:
            state.seen.add(f.fingerprint)
            state.tests[f.fingerprint] = [item.nodeid]


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    config = session.config
    state: _State | None = getattr(config, _KEY, None)
    if state is None:
        return
    doc = build_document(state.det, ["pytest", "--lockorder"], tests=state.tests)
    apply_baseline(doc, state.baseline)
    state.doc = doc
    try:
        if config.getoption("lockorder_update_baseline"):
            write_text(config.getoption("lockorder_update_baseline"), make_baseline(doc))
        if config.getoption("lockorder_json"):
            write_text(config.getoption("lockorder_json"), render_json(doc))
        if config.getoption("lockorder_sarif"):
            write_text(config.getoption("lockorder_sarif"), render_sarif(doc))
        if config.getoption("lockorder_html"):
            from .html_report import render_html

            write_text(config.getoption("lockorder_html"), render_html(doc))
    except ReportError as exc:
        print(f"lockorder: error: {exc}")
        session.exitstatus = pytest.ExitCode.USAGE_ERROR
        return
    if failing(doc, config.getoption("lockorder_fail_on")) and session.exitstatus == 0:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus: int, config: pytest.Config) -> None:
    state: _State | None = getattr(config, _KEY, None)
    if state is None or state.doc is None:
        return
    terminalreporter.section("lockorder")
    terminalreporter.write(render_text(state.doc, config.getoption("lockorder_fail_on")))
