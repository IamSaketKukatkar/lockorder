"""Turning a run into something a person or a CI system can read.

Everything is rendered from one plain dictionary, the *run document*
(``build_document``). ``lockorder run --json`` saves that document and
``lockorder report`` can load it again, so reports can be re-made later
without re-running the program.
"""

from __future__ import annotations

import datetime as _dt
import json
import linecache
import os
import platform
import re
import sys
import tempfile
from urllib.parse import quote

from . import __version__
from .detector import SEVERITY_RANK, Detector, short_path

SCHEMA = 1
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
INFO_URI = "https://github.com/IamSaketKukatkar/lockorder"

RULES = {
    "potential-deadlock": (
        "Lock-order inversion",
        "Threads took the same locks in conflicting orders with no common outer lock.",
    ),
    "single-thread-cycle": (
        "Lock-order inversion seen on too few threads",
        "Conflicting lock orders were seen, but not on enough different threads to deadlock "
        "in this run.",
    ),
    "gated-cycle": (
        "Cycle guarded by a gate lock",
        "Conflicting lock orders that are always protected by a common outer lock.",
    ),
    "same-class-nesting": (
        "Two locks of the same class nested",
        "Two instances of one lock class were nested; only safe with a fixed order.",
    ),
    "self-deadlock": (
        "Non-reentrant lock re-acquired by its holder",
        "A thread made a blocking acquire on a plain Lock it already holds.",
    ),
    "nested-monitor": (
        "Condition.wait() while holding a lock the notifier needs",
        "A waiter sleeps while holding a lock that every notifier takes first.",
    ),
    "static-inversion": (
        "Inconsistent nested with-statement order (static, approximate)",
        "Nested with-statements take lock-like names in conflicting orders.",
    ),
    "static-same-name-nesting": (
        "Same lock expression nested (static, approximate)",
        "Two with-statements on the same lock-like expression are nested.",
    ),
}


class ReportError(Exception):
    """A problem the user can fix; shown as one line, never as a traceback."""


# ------------------------------------------------------------------ document


def build_document(
    det: Detector,
    command: list[str] | None = None,
    watchdog: dict | None = None,
    tests: dict[str, list[str]] | None = None,
) -> dict:
    data = det.to_dict()
    if tests:
        for f in data["findings"]:
            f["tests"] = tests.get(f["fingerprint"], [])
    return {
        "tool": "lockorder",
        "version": __version__,
        "schema": SCHEMA,
        "static": False,
        "generated": _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "command": list(command or []),
        "watchdog": watchdog,
        **data,
    }


def load_document(path: str) -> dict:
    """Read a saved run document, with the checks a hand-edited file needs."""
    text = read_text_capped(path, MAX_DOCUMENT_BYTES)
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ReportError(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(doc, dict) or doc.get("tool") != "lockorder":
        raise ReportError(f"{path} is not a lockorder report")
    if doc.get("schema") != SCHEMA:
        raise ReportError(f"{path} has schema {doc.get('schema')!r}; this version reads {SCHEMA}")
    for key in ("nodes", "edges", "findings"):
        if not isinstance(doc.get(key), list):
            raise ReportError(f"{path} is missing the list {key!r}")
    if not isinstance(doc.get("stats"), dict):
        raise ReportError(f"{path} is missing 'stats'")
    for f in doc["findings"]:
        if not isinstance(f, dict) or f.get("severity") not in SEVERITY_RANK:
            raise ReportError(f"{path} has a finding with an unknown severity")
        if not isinstance(f.get("edges", []), list) or not isinstance(f.get("locks", []), list):
            raise ReportError(f"{path} has a malformed finding")
    return doc


def read_text_capped(path: str, cap: int) -> str:
    if os.path.isdir(path):
        raise ReportError(f"{path} is a folder, not a file")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(cap + 1)
    except FileNotFoundError:
        raise ReportError(f"file not found: {path}") from None
    except PermissionError:
        raise ReportError(f"permission denied: {path}") from None
    except OSError as exc:
        raise ReportError(f"cannot read {path}: {exc.strerror or exc}") from None
    if len(raw) > cap:
        raise ReportError(f"{path} is larger than {cap // (1024 * 1024)} MB; refusing to read it")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ReportError(f"{path} is not UTF-8 text") from None


def write_text(path: str, text: str) -> None:
    """Atomic write (temp file + rename). ``-`` means standard output."""
    if path == "-":
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        sys.stdout.flush()
        return
    folder = os.path.dirname(os.path.abspath(path))
    if os.path.isdir(path):
        raise ReportError(f"{path} is a folder; give a file name")
    if not os.path.isdir(folder):
        raise ReportError(f"folder does not exist: {folder}")
    try:
        fd, tmp = tempfile.mkstemp(prefix=".lockorder-", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            if os.name == "posix":
                # mkstemp makes the file private (0600); a report is meant to
                # be read by other tools, so use the usual file mode.
                os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except PermissionError:
        raise ReportError(f"permission denied: {path}") from None
    except OSError as exc:
        raise ReportError(f"cannot write {path}: {exc.strerror or exc}") from None


# ------------------------------------------------------------------ baseline


def load_baseline(path: str) -> set[str]:
    text = read_text_capped(path, MAX_DOCUMENT_BYTES)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ReportError(f"baseline {path} is not valid JSON: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ReportError(f"baseline {path} is not a lockorder baseline file")
    out = set()
    for item in data["findings"]:
        if not isinstance(item, dict) or not isinstance(item.get("fingerprint"), str):
            raise ReportError(f"baseline {path} has an entry without a fingerprint")
        out.add(item["fingerprint"])
    return out


def make_baseline(doc: dict) -> str:
    items = [
        {"fingerprint": f["fingerprint"], "kind": f["kind"], "title": f["title"]}
        for f in doc["findings"]
    ]
    items.sort(key=lambda d: d["fingerprint"])
    return json.dumps({"tool": "lockorder", "baseline": 1, "findings": items}, indent=2) + "\n"


def apply_baseline(doc: dict, known: set[str]) -> None:
    for f in doc["findings"]:
        f["baselined"] = f.get("fingerprint") in known


def failing(doc: dict, fail_on: str) -> list[dict]:
    """Findings that should fail the run: severe enough and not baselined."""
    if fail_on == "never":
        return []
    threshold = SEVERITY_RANK[fail_on]
    return [
        f
        for f in doc["findings"]
        if SEVERITY_RANK.get(f.get("severity"), 0) >= threshold and not f.get("baselined")
    ]


# ---------------------------------------------------------------------- text


def _source_line(file: str, line: int) -> str:
    try:
        return linecache.getline(file, line).strip()
    except Exception:  # noqa: BLE001 - a broken source file must not break the report
        return ""


def render_text(doc: dict, fail_on: str = "warning", max_frames: int = 6) -> str:
    out: list[str] = []
    stats = doc.get("stats", {})
    if doc.get("static"):
        out.append(
            "lockorder static scan (APPROXIMATE: based on names in nested with-statements, "
            "not on what the program does)"
        )
        out.append(
            f"  {stats.get('files', 0)} files, {stats.get('lock_names', 0)} lock-like names, "
            f"{stats.get('edges', 0)} nesting orders"
        )
    else:
        out.append(
            f"lockorder: {stats.get('locks_created', 0)} locks created in "
            f"{stats.get('lock_classes', 0)} lock classes, "
            f"{stats.get('edges', 0)} order edges, "
            f"{stats.get('same_class_edges', 0)} same-class nestings, "
            f"{stats.get('threads_seen', 0)} threads"
        )
    wd = doc.get("watchdog")
    if wd:
        out.append("")
        out.append(str(wd.get("text", "")).rstrip())
    findings = doc.get("findings", [])
    counts = {"error": 0, "warning": 0, "note": 0}
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    if not findings and doc.get("static"):
        out.append("No conflicting with-statement orders found.")
    elif not findings:
        out.append("No lock-order problems found in the code paths that ran.")
    else:
        out.append(
            f"Findings: {counts['error']} error, {counts['warning']} warning, {counts['note']} note"
        )
    for n, f in enumerate(findings, 1):
        out.append("")
        tag = f["severity"].upper()
        if f.get("baselined"):
            tag += ", in baseline"
        out.append(f"{n}. [{tag}] {f['title']}")
        out.append(f"   id {f['fingerprint']}  kind {f['kind']}")
        for line in _wrap(f["detail"], 76):
            out.append(f"   {line}")
        if f.get("gates"):
            out.append("   gate lock: " + ", ".join(f["gates"]))
        if f.get("tests"):
            out.append("   first seen in: " + ", ".join(f["tests"][:3]))
        for i, e in enumerate(f.get("edges", []), 1):
            out.append(f"   step {i}: thread {e.get('thread', '?')!r} took")
            out.append(f"           {e.get('to')}")
            holding = e.get("holding") or [e.get("from")]
            out.append("           while holding " + "; ".join(str(h) for h in holding))
            for fr in (e.get("stack") or [])[:max_frames]:
                if not (isinstance(fr, list) and len(fr) == 3):
                    continue
                out.append(f"             at {short_path(str(fr[0]))}:{fr[1]} in {fr[2]}")
                src = _source_line(str(fr[0]), int(fr[1])) if isinstance(fr[1], int) else ""
                if src:
                    out.append(f"                {src}")
    bad = failing(doc, fail_on) if fail_on != "never" else []
    out.append("")
    if bad:
        out.append(f"FAILED: {len(bad)} finding(s) at severity {fail_on!r} or above.")
    elif findings and fail_on == "never":
        out.append("OK: --fail-on never, findings are reported but do not fail the run.")
    elif findings:
        out.append(f"OK: nothing at severity {fail_on!r} or above outside the baseline.")
    else:
        out.append("OK")
    return "\n".join(out) + "\n"


def _wrap(text: str, width: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}" if cur else w
    if cur:
        lines.append(cur)
    return lines


# --------------------------------------------------------------------- sarif

_WIN_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def path_to_uri(path: str) -> str:
    """A SARIF artifact URI: relative for files under the current folder."""
    p = path.replace("\\", "/")
    try:
        cwd = os.getcwd().replace("\\", "/").rstrip("/") + "/"
    except OSError:
        cwd = ""
    if cwd and p.startswith(cwd):
        return quote(p[len(cwd) :])
    if _WIN_DRIVE.match(path):
        return "file:///" + quote(p, safe="/:")
    if p.startswith("/"):
        return "file://" + quote(p)
    return quote(p)


def render_sarif(doc: dict) -> str:
    used = sorted({f["kind"] for f in doc.get("findings", [])})
    rules = []
    for kind in used:
        name, desc = RULES.get(kind, (kind, kind))
        rules.append(
            {
                "id": kind,
                "name": "".join(part.capitalize() for part in kind.split("-")),
                "shortDescription": {"text": name},
                "fullDescription": {"text": desc},
                "helpUri": INFO_URI,
            }
        )
    results = []
    for f in doc.get("findings", []):
        flows = []
        locations = []
        for e in f.get("edges", []):
            steps = []
            for fr in e.get("stack") or []:
                if not (isinstance(fr, list) and len(fr) == 3 and isinstance(fr[1], int)):
                    continue
                steps.append(
                    {
                        "location": {
                            "physicalLocation": {
                                "artifactLocation": {"uri": path_to_uri(str(fr[0]))},
                                "region": {"startLine": max(1, fr[1])},
                            },
                            "message": {"text": f"in {fr[2]}"},
                        }
                    }
                )
            if steps:
                if not locations:
                    locations.append({"physicalLocation": steps[0]["location"]["physicalLocation"]})
                flows.append(
                    {
                        "id": str(e.get("thread", "")),
                        "message": {"text": f"took {e.get('to')} while holding {e.get('from')}"},
                        "locations": steps,
                    }
                )
        result = {
            "ruleId": f["kind"],
            "level": f["severity"],
            "message": {"text": f"{f['title']}. {f['detail']}"},
            "locations": locations,
            "partialFingerprints": {"lockorder/v1": f["fingerprint"]},
        }
        if flows:
            result["codeFlows"] = [{"threadFlows": flows}]
        if f.get("baselined"):
            result["suppressions"] = [{"kind": "external", "justification": "in baseline file"}]
        results.append(result)
    sarif = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "lockorder",
                        "version": doc.get("version", __version__),
                        "informationUri": INFO_URI,
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }
    return json.dumps(sarif, indent=2) + "\n"


def render_json(doc: dict) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
