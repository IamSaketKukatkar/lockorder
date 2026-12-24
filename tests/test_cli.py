"""End-to-end tests of the command line. The program under test runs in a
child process (with a timeout), because ``lockorder run`` patches threading."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from lockorder import cli

ABBA = """
import sys, threading
a = threading.Lock()
b = threading.Lock()
def one():
    with a:
        with b: pass
def two():
    with b:
        with a: pass
for fn in (one, two):
    t = threading.Thread(target=fn); t.start(); t.join()
print("program output", sys.argv[1:])
"""

CLEAN = """
import threading
a = threading.Lock()
b = threading.Lock()
def one():
    with a:
        with b: pass
ts = [threading.Thread(target=one) for _ in range(3)]
[t.start() for t in ts]
print("clean done")
"""

REAL_DEADLOCK = """
import threading
a = threading.Lock()
b = threading.Lock()
both = threading.Barrier(2)
def worker(first, second):
    with first:
        both.wait()
        with second: pass
ts = [threading.Thread(target=worker, args=(a, b)), threading.Thread(target=worker, args=(b, a))]
[t.start() for t in ts]
[t.join() for t in ts]
"""


def lockorder(*args, cwd=None, timeout=90):
    return subprocess.run(
        [sys.executable, "-m", "lockorder", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        cwd=cwd,
        check=False,
    )


def script(tmp_path, source, name="prog.py"):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return str(path)


def test_version_and_help():
    r = lockorder("--version")
    assert r.returncode == 0 and r.stdout.startswith("lockorder 0.1.0")
    r = lockorder("run", "--help")
    assert r.returncode == 0 and "--per-instance" in r.stdout
    r = lockorder()
    assert r.returncode == 2 and "usage" in r.stderr


def test_run_flags_inversion_and_writes_every_format(tmp_path):
    prog = script(tmp_path, ABBA)
    out = {k: str(tmp_path / f"r.{k}") for k in ("json", "sarif", "html")}
    r = lockorder(
        "run",
        "--json",
        out["json"],
        "--sarif",
        out["sarif"],
        "--html",
        out["html"],
        prog,
        "-q",
        "--x=1",
    )
    assert r.returncode == 1
    assert "program output ['-q', '--x=1']" in r.stdout  # its own args, untouched
    assert "Potential deadlock" in r.stderr and "FAILED" in r.stderr
    assert "Traceback" not in r.stderr
    doc = json.loads(open(out["json"], encoding="utf-8").read())
    assert doc["findings"][0]["kind"] == "potential-deadlock"
    assert doc["command"][0] == "run" and doc["watchdog"] is None
    assert json.loads(open(out["sarif"], encoding="utf-8").read())["version"] == "2.1.0"
    assert open(out["html"], encoding="utf-8").read().startswith("<!doctype html>")


def test_run_clean_program_exits_zero(tmp_path):
    r = lockorder("run", script(tmp_path, CLEAN))
    assert r.returncode == 0, r.stderr
    assert "clean done" in r.stdout and "No lock-order problems" in r.stderr


def test_quiet_and_json_to_stdout(tmp_path):
    prog = script(tmp_path, ABBA.replace('print("program output", sys.argv[1:])', ""))
    r = lockorder("run", "--quiet", "--json", "-", prog)
    assert r.returncode == 1 and r.stderr == ""
    assert json.loads(r.stdout)["tool"] == "lockorder"


def test_fail_on_and_baseline(tmp_path):
    prog = script(tmp_path, ABBA)
    base = str(tmp_path / "baseline.json")
    assert lockorder("run", "-q", "--fail-on", "never", prog).returncode == 0
    assert lockorder("run", "-q", "--update-baseline", base, prog).returncode == 1
    r = lockorder("run", "--baseline", base, prog)
    assert r.returncode == 0 and "in baseline" in r.stderr


def test_real_deadlock_is_stopped_with_exit_3(tmp_path):
    prog = script(tmp_path, REAL_DEADLOCK)
    out = str(tmp_path / "dead.json")
    r = lockorder("run", "--watchdog-interval", "0.1", "--json", out, prog)
    assert r.returncode == 3
    assert "DEADLOCK" in r.stderr and "wait-for cycle" in r.stderr
    assert "Potential deadlock" in r.stderr  # the order graph saw it coming too
    doc = json.loads(open(out, encoding="utf-8").read())
    assert doc["watchdog"]["kind"] == "deadlock" and len(doc["watchdog"]["cycle"]) == 2


def test_program_exit_code_and_exception_pass_through(tmp_path):
    assert lockorder("run", "-q", script(tmp_path, "import sys; sys.exit(7)")).returncode == 7
    assert lockorder("run", "-q", script(tmp_path, "import sys; sys.exit(0)")).returncode == 0
    r = lockorder("run", "-q", script(tmp_path, "raise RuntimeError('app bug')"))
    assert r.returncode == 1 and "RuntimeError: app bug" in r.stderr
    r = lockorder("run", "-q", script(tmp_path, "import sys; sys.exit('bye')"))
    assert r.returncode == 1 and "bye" in r.stderr
    r = lockorder("run", "-q", script(tmp_path, "raise KeyboardInterrupt"))
    assert r.returncode == 130


def test_run_module(tmp_path):
    (tmp_path / "mymod.py").write_text(ABBA, encoding="utf-8")
    r = lockorder("run", "-m", "mymod", "--flag", cwd=str(tmp_path))
    assert r.returncode == 1 and "program output ['--flag']" in r.stdout


def test_per_instance_and_strict_timeouts_flags(tmp_path):
    prog = script(
        tmp_path,
        "import threading\n"
        "a = threading.Lock(); b = threading.Lock()\n"
        "def f(x, y):\n"
        "    with x:\n"
        "        assert y.acquire(timeout=5); y.release()\n"
        "for args in ((a, b), (b, a)):\n"
        "    t = threading.Thread(target=f, args=args); t.start(); t.join()\n",
    )
    assert lockorder("run", "-q", "--per-instance", prog).returncode == 0
    assert lockorder("run", "-q", "--strict-timeouts", prog).returncode == 1


def test_unicode_script_path_and_names(tmp_path):
    folder = tmp_path / "prøject \U0001f512"
    folder.mkdir()
    prog = script(folder, ABBA, name="démo.py")
    out = str(tmp_path / "u.json")
    r = lockorder("run", "--json", out, prog)
    assert r.returncode == 1
    doc = json.loads(open(out, encoding="utf-8").read())
    assert "démo.py" in doc["nodes"][0]["name"]


@pytest.mark.parametrize(
    "args",
    [
        ["run"],
        ["run", "no_such_file.py"],
        ["run", "--stack-depth", "0", "x.py"],
        ["run", "--stack-depth", "abc", "x.py"],
        ["run", "--stack-depth", "1000", "x.py"],
        ["run", "--watchdog-interval", "0", "x.py"],
        ["run", "--watchdog-interval", "-1", "x.py"],
        ["run", "--watchdog-interval", "nan", "x.py"],
        ["run", "--stall-timeout", "0", "x.py"],
        ["run", "--stall-timeout", "inf", "x.py"],
        ["run", "--fail-on", "sometimes", "x.py"],
        ["run", "--no-such-flag", "x.py"],
        ["run", "--json"],
        ["report"],
        ["report", "run.json", "--format", "pdf"],
        ["static"],
        ["static", "no_such_dir"],
        ["bogus"],
    ],
)
def test_usage_errors_are_one_line_and_exit_2(args, capsys):
    assert cli.main(args) == 2
    err = capsys.readouterr().err
    assert err.startswith("lockorder: error:") and len(err.strip().splitlines()) == 1


def test_run_rejects_folder_and_two_stdout_outputs(tmp_path, capsys):
    assert cli.main(["run", str(tmp_path)]) == 2
    assert "is a folder" in capsys.readouterr().err
    prog = script(tmp_path, "pass")
    assert cli.main(["run", "--json", "-", "--sarif", "-", prog]) == 2
    assert "only one of" in capsys.readouterr().err
    assert cli.main(["run", "--baseline", str(tmp_path / "none.json"), prog]) == 2
    assert "file not found" in capsys.readouterr().err


def test_split_run_args():
    run_parser = cli.build_parser()._subparsers._group_actions[0].choices["run"]
    split = lambda *a: cli.split_run_args(run_parser, list(a))  # noqa: E731
    assert split("--json", "o.json", "prog.py", "--json", "x") == (
        ["--json", "o.json"],
        ["prog.py", "--json", "x"],
    )
    assert split("-q", "-m", "pytest", "-q", "tests") == (["-q", "-m", "pytest"], ["-q", "tests"])
    assert split("--fail-on=error", "--", "-weird.py") == (["--fail-on=error"], ["-weird.py"])
    assert split() == ([], [])


def test_report_command_rerenders_saved_json(tmp_path, capsys):
    prog = script(tmp_path, ABBA)
    saved = str(tmp_path / "run.json")
    assert lockorder("run", "-q", "--json", saved, prog).returncode == 1
    assert cli.main(["report", saved]) == 1
    assert "Potential deadlock" in capsys.readouterr().out
    assert cli.main(["report", saved, "--fail-on", "never", "--format", "sarif"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == "2.1.0"
    html = str(tmp_path / "again.html")
    assert cli.main(["report", saved, "--format", "html", "--out", html]) == 1
    assert "<svg" in open(html, encoding="utf-8").read()
    assert cli.main(["report", saved, "--format", "json", "--out", str(tmp_path / "no" / "x")]) == 2
    assert "folder does not exist" in capsys.readouterr().err
    base = str(tmp_path / "b.json")
    assert cli.main(["report", saved, "--update-baseline", base, "--out", html]) == 1
    assert cli.main(["report", saved, "--baseline", base, "--out", html]) == 0


def test_report_command_on_bad_input(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert cli.main(["report", str(bad)]) == 2
    assert "not valid JSON" in capsys.readouterr().err
    assert cli.main(["report", str(tmp_path / "missing.json")]) == 2
    assert cli.main(["report", str(tmp_path)]) == 2


def test_static_command(tmp_path, capsys):
    (tmp_path / "m.py").write_text(
        "def f(a_lock, b_lock):\n    with a_lock:\n        with b_lock: pass\n"
        "def g(a_lock, b_lock):\n    with b_lock:\n        with a_lock: pass\n",
        encoding="utf-8",
    )
    (tmp_path / "broken.py").write_text("def (:\n", encoding="utf-8")
    out = str(tmp_path / "s.json")
    assert cli.main(["static", str(tmp_path), "--json", out]) == 1
    err = capsys.readouterr().err
    assert "APPROXIMATE" in err and "skipped" in err and "broken.py" in err
    assert json.loads(open(out, encoding="utf-8").read())["static"] is True
    assert cli.main(["static", str(tmp_path), "-q", "--fail-on", "error"]) == 0


def test_lockorder_does_not_import_threaded_stdlib_before_install():
    """Modules that create locks at import time must load after install()."""
    code = (
        "import sys, lockorder.cli, lockorder.runner\n"
        "bad = [m for m in ('logging', 'queue', 'concurrent.futures', 'asyncio', 'subprocess')"
        " if m in sys.modules]\n"
        "print(bad)\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert r.stdout.strip() == "[]", r.stdout + r.stderr
