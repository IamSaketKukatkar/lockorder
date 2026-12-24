"""Command line interface.

    lockorder run [options] script.py [args...]
    lockorder run [options] -m module [args...]
    lockorder report run.json [--format text|json|sarif|html]
    lockorder static PATH...

Exit codes: 0 ok, 1 findings (or the program's own failure), 2 usage error,
3 the watchdog stopped a real deadlock or stall, 130 Ctrl-C.
"""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .report import (
    ReportError,
    apply_baseline,
    build_document,
    failing,
    load_baseline,
    load_document,
    make_baseline,
    render_json,
    render_sarif,
    render_text,
    write_text,
)

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2
EXIT_DEADLOCK = 3
EXIT_INTERRUPT = 130

FAIL_LEVELS = ("error", "warning", "note", "never")


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # one plain line, exit code 2
        raise UsageError(message)


def _positive_float(name: str):
    def conv(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{name} must be a number, got {text!r}") from None
        if not (value > 0) or value == float("inf"):
            raise argparse.ArgumentTypeError(f"{name} must be greater than 0, got {text!r}")
        return value

    return conv


def _int_range(name: str, low: int, high: int):
    def conv(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"{name} must be a whole number, got {text!r}"
            ) from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(
                f"{name} must be between {low} and {high}, got {value}"
            )
        return value

    return conv


def _add_output_options(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("output")
    g.add_argument("--json", metavar="FILE", help="write the full report as JSON ('-' for stdout)")
    g.add_argument("--sarif", metavar="FILE", help="write SARIF 2.1.0 ('-' for stdout)")
    g.add_argument("--html", metavar="FILE", help="write a self-contained HTML report")
    g.add_argument("--quiet", "-q", action="store_true", help="do not print the text report")
    g = p.add_argument_group("gate")
    g.add_argument(
        "--fail-on",
        choices=FAIL_LEVELS,
        default="warning",
        help="lowest severity that fails the run (default: warning)",
    )
    g.add_argument("--baseline", metavar="FILE", help="findings listed in this file do not fail")
    g.add_argument(
        "--update-baseline", metavar="FILE", help="write all current findings to this baseline file"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="lockorder",
        description="Find potential deadlocks (lock-order inversions) from one normal run.",
    )
    parser.add_argument("--version", action="version", version=f"lockorder {__version__}")
    sub = parser.add_subparsers(dest="command", parser_class=_Parser)

    run = sub.add_parser(
        "run",
        help="run a script or module with instrumented locks",
        usage="lockorder run [options] (script.py | -m module) [program args...]",
    )
    run.add_argument("-m", dest="module", metavar="MODULE", help="run a module, like python -m")
    run.add_argument("--per-instance", action="store_true", help="one graph node per lock object")
    run.add_argument(
        "--strict-timeouts",
        action="store_true",
        help="treat acquire(timeout=...) as blocking (it can stall, though not forever)",
    )
    run.add_argument(
        "--stack-depth",
        type=_int_range("--stack-depth", 1, 100),
        default=12,
        metavar="N",
        help="frames kept per stack trace (default 12)",
    )
    run.add_argument("--no-watchdog", action="store_true", help="do not watch for real deadlocks")
    run.add_argument(
        "--watchdog-interval",
        type=_positive_float("--watchdog-interval"),
        default=1.0,
        metavar="SECONDS",
        help="how often the watchdog checks (default 1.0)",
    )
    run.add_argument(
        "--stall-timeout",
        type=_positive_float("--stall-timeout"),
        default=None,
        metavar="SECONDS",
        help="also stop when a thread waits this long for one lock (default: off)",
    )
    _add_output_options(run)

    rep = sub.add_parser("report", help="re-render a report saved with --json")
    rep.add_argument("file", help="JSON file written by 'lockorder run --json'")
    rep.add_argument("--format", choices=("text", "json", "sarif", "html"), default="text")
    rep.add_argument("--out", metavar="FILE", default="-", help="output file (default: stdout)")
    rep.add_argument("--fail-on", choices=FAIL_LEVELS, default="warning")
    rep.add_argument("--baseline", metavar="FILE")
    rep.add_argument("--update-baseline", metavar="FILE")

    st = sub.add_parser("static", help="approximate scan of nested with-statements (no run needed)")
    st.add_argument("paths", nargs="+", help="files or folders")
    _add_output_options(st)
    return parser


def split_run_args(parser: argparse.ArgumentParser, argv: list[str]) -> tuple[list[str], list[str]]:
    """Split ``run`` arguments into ours and the program's.

    Everything after the script name, or after ``-m MODULE``, belongs to the
    program and is passed through untouched (so ``-q`` there is pytest's).
    """
    takes_value = set()
    for action in parser._actions:
        if action.option_strings and action.nargs != 0:
            takes_value.update(action.option_strings)
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return argv[:i], argv[i + 1 :]
        if tok == "-m":
            return argv[: i + 2], argv[i + 2 :]
        if tok.startswith("-") and tok != "-":
            if "=" not in tok and tok in takes_value:
                i += 1
            i += 1
            continue
        return argv[:i], argv[i:]
    return argv, []


def _emit(doc: dict, ns: argparse.Namespace) -> int:
    """Apply the baseline, write every requested output, return the exit code."""
    from .html_report import render_html

    if ns.baseline:
        apply_baseline(doc, load_baseline(ns.baseline))
    if ns.update_baseline:
        write_text(ns.update_baseline, make_baseline(doc))
    if getattr(ns, "json", None):
        write_text(ns.json, render_json(doc))
    if getattr(ns, "sarif", None):
        write_text(ns.sarif, render_sarif(doc))
    if getattr(ns, "html", None):
        write_text(ns.html, render_html(doc, ns.fail_on))
    if not getattr(ns, "quiet", False):
        sys.stderr.write(render_text(doc, ns.fail_on))
        sys.stderr.flush()
    return EXIT_FINDINGS if failing(doc, ns.fail_on) else EXIT_OK


def _cmd_run(
    parser: argparse.ArgumentParser, run_parser: argparse.ArgumentParser, argv: list[str]
) -> int:
    ours, theirs = split_run_args(run_parser, argv)
    ns = run_parser.parse_args(ours)
    script = None
    if ns.module is None:
        if not theirs:
            raise UsageError("give a script to run, or -m MODULE")
        script, theirs = theirs[0], theirs[1:]
        if os.path.isdir(script):
            raise UsageError(f"{script} is a folder, not a Python script")
        if not os.path.isfile(script):
            raise UsageError(f"script not found: {script}")
    stdout_users = [x for x in (ns.json, ns.sarif, ns.html) if x == "-"]
    if len(stdout_users) > 1:
        raise UsageError("only one of --json/--sarif/--html can write to stdout ('-')")
    # Fail early on bad output paths rather than after a long run.
    if ns.baseline:
        load_baseline(ns.baseline)

    from . import runner

    command = ["run", *ours, *([script] if script else []), *theirs]

    def on_deadlock(det, rep) -> None:
        # Called on the watchdog thread while the program is stuck: report
        # everything we know, then end the process instead of hanging.
        try:
            doc = build_document(det, command, {**rep.to_dict(), "text": rep.format()})
            ns.quiet = False
            _emit(doc, ns)
        finally:
            sys.stderr.flush()
            sys.stdout.flush()
            os._exit(EXIT_DEADLOCK)

    wd_opts = None
    if not ns.no_watchdog:
        wd_opts = {"interval": ns.watchdog_interval, "stall_timeout": ns.stall_timeout}
    det, prog_code = runner.run_target(
        script,
        ns.module,
        theirs,
        {
            "per_instance": ns.per_instance,
            "strict_timeouts": ns.strict_timeouts,
            "stack_depth": ns.stack_depth,
        },
        wd_opts,
        on_deadlock,
    )
    doc = build_document(det, command)
    gate = _emit(doc, ns)
    if prog_code != 0:
        return prog_code
    return gate


def _cmd_report(ns: argparse.Namespace) -> int:
    from .html_report import render_html

    doc = load_document(ns.file)
    if ns.baseline:
        apply_baseline(doc, load_baseline(ns.baseline))
    if ns.update_baseline:
        write_text(ns.update_baseline, make_baseline(doc))
    if ns.format == "text":
        text = render_text(doc, ns.fail_on)
    elif ns.format == "json":
        text = render_json(doc)
    elif ns.format == "sarif":
        text = render_sarif(doc)
    else:
        text = render_html(doc, ns.fail_on)
    write_text(ns.out, text)
    return EXIT_FINDINGS if failing(doc, ns.fail_on) else EXIT_OK


def _cmd_static(ns: argparse.Namespace) -> int:
    from . import static

    for p in ns.paths:
        if not os.path.exists(p):
            raise UsageError(f"path not found: {p}")
    doc = static.scan(ns.paths)
    for prob in doc.get("problems", []):
        print(f"lockorder: skipped {prob['file']}: {prob['reason']}", file=sys.stderr)
    return _emit(doc, ns)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        # Never die on a console that cannot show a character (Windows cp1252).
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    try:
        if argv and argv[0] == "run":
            run_parser = parser._subparsers._group_actions[0].choices["run"]  # type: ignore[union-attr]
            if any(a in ("-h", "--help") for a in split_run_args(run_parser, argv[1:])[0]):
                run_parser.print_help()
                return EXIT_OK
            return _cmd_run(parser, run_parser, argv[1:])
        ns = parser.parse_args(argv)
        if ns.command == "report":
            return _cmd_report(ns)
        if ns.command == "static":
            return _cmd_static(ns)
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    except UsageError as exc:
        print(f"lockorder: error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ReportError as exc:
        print(f"lockorder: error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("lockorder: interrupted", file=sys.stderr)
        return EXIT_INTERRUPT
    except BrokenPipeError:
        return EXIT_FINDINGS
