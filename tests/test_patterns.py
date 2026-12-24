"""Ground truth: every program in examples/patterns must be classified
correctly. Each one runs in a child process with a timeout; the watchdog
turns a real hang into exit code 3, so these tests cannot hang."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

PATTERNS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "patterns"
)

with open(os.path.join(PATTERNS, "manifest.json"), encoding="utf-8") as _fh:
    MANIFEST = json.load(_fh)["patterns"]


def run_pattern(name, tmp_path):
    out = tmp_path / "out.json"
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "lockorder",
            "run",
            "--quiet",
            "--watchdog-interval",
            "0.2",
            "--stall-timeout",
            "5",
            "--json",
            str(out),
            os.path.join(PATTERNS, name),
        ],  # fmt: skip
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    return r, json.loads(out.read_text(encoding="utf-8"))


def test_manifest_covers_every_pattern_file():
    files = sorted(f for f in os.listdir(PATTERNS) if f.endswith(".py"))
    assert files == sorted(item["file"] for item in MANIFEST)
    assert sum(item["expect"] == "flag" for item in MANIFEST) >= 5
    assert sum(item["expect"] == "clean" for item in MANIFEST) >= 4


@pytest.mark.parametrize(
    "item", [i for i in MANIFEST if i["expect"] == "flag"], ids=lambda i: i["file"]
)
def test_deadlock_pattern_is_flagged(item, tmp_path):
    r, doc = run_pattern(item["file"], tmp_path)
    serious = [f for f in doc["findings"] if f["severity"] in ("error", "warning")]
    really_hung = doc["watchdog"] is not None
    assert serious or really_hung, r.stderr
    # 1: finished and flagged. 3: it really deadlocked and the watchdog stopped it.
    assert r.returncode == (3 if really_hung else 1)


@pytest.mark.parametrize(
    "item", [i for i in MANIFEST if i["expect"] == "clean"], ids=lambda i: i["file"]
)
def test_safe_pattern_is_not_flagged(item, tmp_path):
    r, doc = run_pattern(item["file"], tmp_path)
    assert [f for f in doc["findings"] if f["severity"] != "note"] == []
    assert doc["watchdog"] is None
    assert r.returncode == 0, r.stderr
    assert "done" in r.stdout


def test_gate_pattern_is_reported_as_a_note_not_hidden(tmp_path):
    _, doc = run_pattern("s_gate_lock.py", tmp_path)
    assert [f["kind"] for f in doc["findings"]] == ["gated-cycle"]
    assert doc["findings"][0]["gates"]
