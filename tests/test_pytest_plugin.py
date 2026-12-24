"""The pytest plugin, run in a child pytest process through pytester."""

from __future__ import annotations

import json

pytest_plugins = ["pytester"]

BUGGY = """
import threading

a = None
b = None

def setup_module():
    global a, b
    a = threading.Lock()
    b = threading.Lock()

def in_thread(fn):
    t = threading.Thread(target=fn)
    t.start()
    t.join(30)

def test_forward():
    def fn():
        with a:
            with b:
                pass
    in_thread(fn)

def test_backward():
    def fn():
        with b:
            with a:
                pass
    in_thread(fn)
"""

CLEAN = BUGGY.replace("with b:\n            with a:", "with a:\n            with b:")


def run(pytester, *args):
    return pytester.runpytest_subprocess(
        "-p", "lockorder.pytest_plugin", "-p", "no:cacheprovider", *args
    )


def test_session_fails_when_an_inversion_is_found(pytester):
    pytester.makepyfile(test_buggy=BUGGY)
    result = run(pytester, "--lockorder", "--lockorder-json", "out.json")
    result.assert_outcomes(passed=2)  # every test passed on its own...
    assert result.ret == 1  # ...but the session fails
    result.stdout.fnmatch_lines(["*lockorder*", "*Potential deadlock*", "*FAILED: 1 finding*"])
    doc = json.loads((pytester.path / "out.json").read_text(encoding="utf-8"))
    (finding,) = [f for f in doc["findings"] if f["severity"] == "error"]
    assert finding["tests"] == ["test_buggy.py::test_backward"]  # the test that closed the cycle


def test_clean_suite_passes(pytester):
    pytester.makepyfile(test_clean=CLEAN)
    result = run(pytester, "--lockorder")
    result.assert_outcomes(passed=2)
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*No lock-order problems found*"])


def test_plugin_is_off_without_the_flag(pytester):
    pytester.makepyfile(test_buggy=BUGGY)
    result = run(pytester)
    assert result.ret == 0
    assert "Potential deadlock" not in result.stdout.str()
    assert "lock classes" not in result.stdout.str()


def test_baseline_and_fail_on(pytester):
    pytester.makepyfile(test_buggy=BUGGY)
    assert run(pytester, "--lockorder", "--lockorder-fail-on", "never").ret == 0
    assert run(pytester, "--lockorder", "--lockorder-update-baseline", "base.json").ret == 1
    result = run(pytester, "--lockorder", "--lockorder-baseline", "base.json")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*in baseline*"])


def test_failing_tests_keep_their_own_exit_code(pytester):
    pytester.makepyfile(test_x="def test_bad():\n    assert False\n")
    result = run(pytester, "--lockorder")
    result.assert_outcomes(failed=1)
    assert result.ret == 1


def test_bad_baseline_is_a_usage_error(pytester):
    pytester.makepyfile(test_clean=CLEAN)
    (pytester.path / "bad.json").write_text("nope", encoding="utf-8")
    result = run(pytester, "--lockorder", "--lockorder-baseline", "bad.json")
    assert result.ret == 4
    result.stderr.fnmatch_lines(["*not valid JSON*"])


def test_html_and_sarif_outputs(pytester):
    pytester.makepyfile(test_buggy=BUGGY)
    run(pytester, "--lockorder", "--lockorder-html", "r.html", "--lockorder-sarif", "r.sarif")
    assert (pytester.path / "r.html").read_text(encoding="utf-8").startswith("<!doctype html>")
    assert json.loads((pytester.path / "r.sarif").read_text(encoding="utf-8"))["version"] == "2.1.0"
