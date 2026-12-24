"""Run the pattern suite and print the confusion matrix.

Usage:
    python scripts/groundtruth.py                  # one detector run per pattern
    python scripts/groundtruth.py --plain-runs 200 --detector-runs 200 --out result.json

For every program in examples/patterns/ (ground truth in manifest.json):

* It is run once under ``lockorder run``. "Flagged" means the report has a
  finding of severity warning or above, or the watchdog stopped a real hang.
* With ``--plain-runs N`` each deadlock pattern is also run N times with plain
  Python and no detector. A run that does not finish within the timeout is
  counted as a real deadlock. This measures how often the bug shows up on its
  own, to compare with how often the detector reports it.
* With ``--stress-runs N`` the plain program is run N more times with the
  thread switch interval set to 1 microsecond. This shows that the bugs are
  real: the same code does deadlock once the threads interleave more.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import platform
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PATTERNS = os.path.join(os.path.dirname(HERE), "examples", "patterns")


STRESS = (
    "import runpy, sys; sys.setswitchinterval(1e-6); "
    "runpy.run_path(sys.argv[1], run_name='__main__')"
)


def run_plain(path: str, timeout: float, stress: bool = False) -> str:
    """'ok', 'deadlock' (timed out) or 'error'.

    With ``stress`` the same program is run with the interpreter's thread
    switch interval cut from 5 ms to 1 microsecond, so threads are preempted
    far more often and rare interleavings become likely.
    """
    argv = [sys.executable, "-c", STRESS, path] if stress else [sys.executable, path]
    try:
        r = subprocess.run(  # noqa: S603 - fixed argv, our own example file
            argv, capture_output=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        return "deadlock"
    return "ok" if r.returncode == 0 else "error"


def run_detector(path: str, timeout: float) -> dict:
    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        cmd = [
            sys.executable, "-m", "lockorder", "run", "--quiet",
            "--watchdog-interval", "0.2", "--stall-timeout", "3", "--json", out, path,
        ]  # fmt: skip
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)  # noqa: S603
        except subprocess.TimeoutExpired:
            return {"exit": None, "flagged": False, "hung": True, "kinds": [], "stats": {}}
        with open(out, encoding="utf-8") as fh:
            doc = json.load(fh)
    finally:
        os.unlink(out)
    kinds = sorted({f["kind"] for f in doc["findings"] if f["severity"] in ("error", "warning")})
    hung = doc.get("watchdog") is not None
    return {
        "exit": r.returncode,
        "flagged": bool(kinds) or hung,
        "by_finding": bool(kinds),
        "hung": hung,
        "kinds": kinds,
        "notes": sorted({f["kind"] for f in doc["findings"] if f["severity"] == "note"}),
        "stats": doc["stats"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--plain-runs", type=int, default=0)
    ap.add_argument(
        "--stress-runs",
        type=int,
        default=0,
        help="also run each deadlock pattern N times with a 1 microsecond thread switch interval",
    )
    ap.add_argument("--detector-runs", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--out", help="write the full result as JSON")
    ns = ap.parse_args()
    if (
        ns.plain_runs < 0
        or ns.stress_runs < 0
        or ns.detector_runs < 1
        or ns.timeout <= 0
        or ns.jobs < 1
    ):
        ap.error("runs, timeout and jobs must be positive")

    with open(os.path.join(PATTERNS, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)["patterns"]

    rows = []
    tp = fp = tn = fn = 0
    with concurrent.futures.ThreadPoolExecutor(ns.jobs) as pool:
        for item in manifest:
            path = os.path.join(PATTERNS, item["file"])
            t0 = time.perf_counter()
            det = list(pool.map(lambda _i, p=path: run_detector(p, 60.0), range(ns.detector_runs)))
            first = det[0]
            row = {
                **item,
                "flagged": first["flagged"],
                "kinds": first["kinds"],
                "notes": first["notes"],
                "stats": first["stats"],
                "detector_runs": ns.detector_runs,
                "detector_flagged": sum(d["flagged"] for d in det),
                "detector_flagged_by_finding": sum(d.get("by_finding", False) for d in det),
                "detector_runs_that_really_hung": sum(d["hung"] for d in det),
            }
            if ns.plain_runs and item["expect"] == "flag":
                res = list(
                    pool.map(lambda _i, p=path: run_plain(p, ns.timeout), range(ns.plain_runs))
                )
                row["plain_runs"] = ns.plain_runs
                row["plain_deadlocks"] = res.count("deadlock")
                row["plain_errors"] = res.count("error")
            if ns.stress_runs and item["expect"] == "flag":
                res = list(
                    pool.map(
                        lambda _i, p=path: run_plain(p, ns.timeout, True), range(ns.stress_runs)
                    )
                )
                row["stress_runs"] = ns.stress_runs
                row["stress_deadlocks"] = res.count("deadlock")
                row["stress_errors"] = res.count("error")
            row["seconds"] = round(time.perf_counter() - t0, 1)
            rows.append(row)
            want = item["expect"] == "flag"
            got = (
                row["detector_flagged"] == ns.detector_runs if want else row["detector_flagged"] > 0
            )
            tp += want and got
            fn += want and not got
            fp += (not want) and got
            tn += (not want) and not got
            plain = ""
            if "plain_runs" in row:
                plain = f"  plain deadlocked {row['plain_deadlocks']}/{row['plain_runs']}"
            if "stress_runs" in row:
                plain += f"  stress deadlocked {row['stress_deadlocks']}/{row['stress_runs']}"
            print(
                f"{item['file']:26} expect={item['expect']:5} "
                f"flagged {row['detector_flagged']}/{ns.detector_runs} "
                f"(hung {row['detector_runs_that_really_hung']}){plain}  {','.join(row['kinds'])}",
                flush=True,
            )

    print()
    print("Confusion matrix (rows: truth, columns: detector)")
    print("                 flagged   not flagged")
    print(f"  deadlock bug   {tp:7}   {fn:11}")
    print(f"  safe           {fp:7}   {tn:11}")
    result = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "confusion": {"tp": tp, "fn": fn, "fp": fp, "tn": tn},
        "patterns": rows,
    }
    if ns.out:
        with open(ns.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)
            fh.write("\n")
    return 0 if fn == 0 and fp == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
