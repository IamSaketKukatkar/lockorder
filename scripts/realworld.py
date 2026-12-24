"""Run real test suites with and without the detector and summarise.

    python scripts/realworld.py --python VENV/bin/python --workdir WORK \\
        --targets examples/realworld/targets.json --out examples/realworld

Each target in the JSON file is a module to run (``unittest`` or ``pytest``)
with arguments, a working folder relative to ``--workdir`` and optional
environment variables. For every target the script does:

1. a plain run:      ``python -m MODULE ARGS``
2. a detector run:   ``python -m lockorder run --fail-on never --json ... -m MODULE ARGS``

and records wall time, exit code, the test runner's own summary line, and the
detector's statistics and findings. ``--repeats N`` repeats both runs N times
for the timing (the findings are taken from the first detector run).

The script only runs what the targets file says; setting up the work folder
(cloning projects, creating the virtual environment) is described in
examples/realworld/README.md.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time

SUMMARY = re.compile(
    r"^(Ran \d+ tests? in .*|OK.*|FAILED.*|=* ?\d+ (passed|failed|error|skipped).* in [\d.]+s.*)$"
)


def run(cmd: list[str], cwd: str, env: dict, timeout: float) -> dict:
    t0 = time.perf_counter()
    try:
        r = subprocess.run(  # noqa: S603 - argv built from the targets file given by the user
            cmd, cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=timeout
        )
        code, out = r.returncode, r.stdout + "\n" + r.stderr
    except subprocess.TimeoutExpired as exc:
        code = None
        out = (
            (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else ""
        )
    seconds = time.perf_counter() - t0
    lines = [ln.strip() for ln in out.splitlines() if SUMMARY.match(ln.strip())]
    return {"exit": code, "seconds": round(seconds, 2), "summary": " | ".join(lines[-2:])}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--python", required=True, help="interpreter of the scratch virtual environment"
    )
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--targets", required=True)
    ap.add_argument("--out", required=True, help="folder for the JSON reports and summary.json")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=1800.0)
    ap.add_argument("--only", help="run only targets whose name contains this text")
    ns = ap.parse_args()
    if ns.repeats < 1 or ns.timeout <= 0:
        ap.error("--repeats and --timeout must be positive")
    with open(ns.targets, encoding="utf-8") as fh:
        targets = json.load(fh)["targets"]
    os.makedirs(ns.out, exist_ok=True)
    workdir = os.path.abspath(ns.workdir)

    rows = []
    for t in targets:
        if ns.only and ns.only not in t["name"]:
            continue
        cwd = os.path.join(workdir, t.get("cwd", "."))
        env = dict(os.environ)
        for k, v in t.get("env", {}).items():
            env[k] = os.path.join(workdir, v) if t.get("env_is_path", True) else v
        slug = re.sub(r"[^a-z0-9]+", "-", t["name"].lower()).strip("-")
        report = os.path.abspath(os.path.join(ns.out, f"{slug}.json"))
        plain_cmd = [ns.python, "-m", t["module"], *t["args"]]
        det_cmd = [
            ns.python, "-m", "lockorder", "run", "--quiet", "--fail-on", "never",
            "--json", report, "-m", t["module"], *t["args"],
        ]  # fmt: skip
        plain_runs, det_runs = [], []
        for i in range(ns.repeats):
            plain_runs.append(run(plain_cmd, cwd, env, ns.timeout))
            target_report = report if i == 0 else os.devnull
            det_cmd[det_cmd.index("--json") + 1] = target_report
            det_runs.append(run(det_cmd, cwd, env, ns.timeout))
        stats, findings, watchdog = {}, [], None
        if os.path.exists(report):
            with open(report, encoding="utf-8") as fh:
                doc = json.load(fh)
            stats, watchdog = doc["stats"], doc.get("watchdog")
            findings = [
                {
                    "kind": f["kind"],
                    "severity": f["severity"],
                    "locks": f["locks"],
                    "id": f["fingerprint"],
                }
                for f in doc["findings"]
            ]
        row = {
            "name": t["name"],
            "command": f"python -m {t['module']} {' '.join(t['args'])}",
            "plain": plain_runs[0],
            "detector": det_runs[0],
            "plain_seconds_median": round(statistics.median(r["seconds"] for r in plain_runs), 2),
            "detector_seconds_median": round(statistics.median(r["seconds"] for r in det_runs), 2),
            "plain_seconds_all": [r["seconds"] for r in plain_runs],
            "detector_seconds_all": [r["seconds"] for r in det_runs],
            "stats": stats,
            "findings": findings,
            "watchdog": watchdog["kind"] if watchdog else None,
        }
        rows.append(row)
        kinds = {}
        for f in findings:
            kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
        print(
            f"{t['name']:34} plain {row['plain_seconds_median']:7.2f}s exit {row['plain']['exit']}"
            f" | detector {row['detector_seconds_median']:7.2f}s exit {row['detector']['exit']}"
            f" | locks {stats.get('locks_created', '?')} classes {stats.get('lock_classes', '?')}"
            f" edges {stats.get('edges', '?')} cycles {stats.get('cycles', '?')} {kinds}",
            flush=True,
        )
        print(f"    plain:    {row['plain']['summary']}")
        print(f"    detector: {row['detector']['summary']}", flush=True)

    summary = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "repeats": ns.repeats,
        "targets": rows,
    }
    name = (
        "summary.json"
        if not ns.only
        else f"summary-{re.sub(r'[^a-z0-9]+', '-', ns.only.lower())}.json"
    )
    with open(os.path.join(ns.out, name), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
        fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
