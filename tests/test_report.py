from __future__ import annotations

import json
import os
import sys

import pytest

from lockorder import report
from lockorder.detector import Detector
from lockorder.html_report import CSP, render_html
from lockorder.report import ReportError
from lockorder.wrappers import make_primitives

from .conftest import nest, run_seq


@pytest.fixture
def doc():
    p = make_primitives(Detector())
    a = p.Lock()
    b = p.Lock()
    gate = p.Lock()
    c = p.Lock()
    d = p.Lock()
    run_seq(nest(a, b), nest(b, a), nest(gate, c, d), nest(gate, d, c))
    return report.build_document(p.detector, ["run", "demo.py"])


def evil_doc(doc):
    """A document with hostile strings everywhere a string can appear."""
    bad = "<script>alert(1)</script>\"'&<img src=x onerror=alert(1)> \U0001f512 naïve 日本語"
    doc = json.loads(json.dumps(doc))
    for n in doc["nodes"]:
        n["name"] = bad
        n["kind"] = bad
    for f in doc["findings"]:
        f["title"] = f["detail"] = bad
        f["gates"] = [bad]
        f["tests"] = [bad]
        f["fingerprint"] = bad
        f["locks"] = [bad]
        for e in f["edges"]:
            e["thread"] = e["to"] = e["from"] = bad
            e["holding"] = [bad]
            e["stack"] = [[bad, 1, bad]]
    doc["command"] = [bad]
    doc["python"] = doc["generated"] = doc["version"] = bad
    doc["watchdog"] = {"kind": "deadlock", "text": bad}
    return doc, bad


def test_document_shape(doc):
    assert doc["tool"] == "lockorder" and doc["schema"] == 1 and doc["static"] is False
    assert doc["stats"]["locks_created"] == 5
    assert [f["severity"] for f in doc["findings"]] == ["error", "note"]
    json.dumps(doc)  # everything is plain JSON


def test_text_report(doc):
    text = report.render_text(doc)
    assert "5 locks created in 5 lock classes" in text
    assert "[ERROR] Potential deadlock" in text and "[NOTE] Cycle guarded by a gate lock" in text
    assert "gate lock:" in text and "step 1:" in text and "step 2:" in text
    assert "with locks[0]:" in text  # the source line of the acquisition
    assert "FAILED: 1 finding(s)" in text
    assert "FAILED" not in report.render_text(doc, fail_on="never")


def test_text_report_when_clean():
    doc = report.build_document(Detector())
    text = report.render_text(doc)
    assert "No lock-order problems found" in text and text.rstrip().endswith("OK")


def test_gate_levels(doc):
    assert len(report.failing(doc, "error")) == 1
    assert len(report.failing(doc, "warning")) == 1
    assert len(report.failing(doc, "note")) == 2
    assert report.failing(doc, "never") == []


def test_baseline_roundtrip(doc, tmp_path):
    path = tmp_path / "baseline.json"
    report.write_text(str(path), report.make_baseline(doc))
    known = report.load_baseline(str(path))
    assert len(known) == 2
    report.apply_baseline(doc, known)
    assert report.failing(doc, "note") == []
    assert "in baseline" in report.render_text(doc)
    assert "OK: nothing at severity" in report.render_text(doc)
    # A new finding that is not in the baseline still fails.
    doc["findings"].append({**doc["findings"][0], "fingerprint": "new", "baselined": False})
    report.apply_baseline(doc, known)
    assert len(report.failing(doc, "error")) == 1


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        '{"findings": "x"}',
        '{"findings": [{}]}',
        '{"findings": [{"fingerprint": 5}]}',
    ],
)
def test_malformed_baseline(tmp_path, content):
    path = tmp_path / "b.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ReportError):
        report.load_baseline(str(path))


def test_json_roundtrip_through_load_document(doc, tmp_path):
    path = tmp_path / "run.json"
    report.write_text(str(path), report.render_json(doc))
    again = report.load_document(str(path))
    assert again == json.loads(report.render_json(doc))
    assert report.render_text(again) == report.render_text(doc)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        "[1, 2]",
        '{"tool": "other"}',
        '{"tool": "lockorder", "schema": 99}',
        '{"tool": "lockorder", "schema": 1, "nodes": [], "edges": [], "findings": []}',
        '{"tool": "lockorder", "schema": 1, "nodes": [], "edges": [], "findings": [{"severity": "fatal"}], "stats": {}}',
        '{"tool": "lockorder", "schema": 1, "nodes": [], "edges": [], "findings": [{"severity": "error", "edges": 3}], "stats": {}}',
        "[" * 100000,
    ],
)
def test_malformed_document(tmp_path, content):
    path = tmp_path / "run.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ReportError):
        report.load_document(str(path))


def test_missing_file_folder_and_binary(tmp_path):
    with pytest.raises(ReportError, match="not found"):
        report.load_document(str(tmp_path / "nope.json"))
    with pytest.raises(ReportError, match="folder"):
        report.load_document(str(tmp_path))
    binary = tmp_path / "bin.json"
    binary.write_bytes(b"\xff\xfe\x00\x80not utf8")
    with pytest.raises(ReportError, match="UTF-8"):
        report.load_document(str(binary))


def test_document_with_bom_and_crlf_loads(doc, tmp_path):
    path = tmp_path / "run.json"
    text = report.render_json(doc).replace("\n", "\r\n")
    path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    assert report.load_document(str(path))["stats"] == doc["stats"]


def test_size_cap(tmp_path):
    path = tmp_path / "big.json"
    path.write_bytes(b" " * 2048)
    with pytest.raises(ReportError, match="larger than"):
        report.read_text_capped(str(path), 1024)


@pytest.mark.skipif(sys.platform == "win32", reason="chmod does not block reads on Windows")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_permission_errors(tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text("{}", encoding="utf-8")
    secret.chmod(0)
    try:
        with pytest.raises(ReportError, match="permission denied"):
            report.load_document(str(secret))
    finally:
        secret.chmod(0o600)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        with pytest.raises(ReportError, match="permission denied"):
            report.write_text(str(locked / "out.json"), "x")
    finally:
        locked.chmod(0o700)


def test_write_text_errors_and_stdout(tmp_path, capsys):
    with pytest.raises(ReportError, match="folder does not exist"):
        report.write_text(str(tmp_path / "missing" / "out.txt"), "x")
    with pytest.raises(ReportError, match="is a folder"):
        report.write_text(str(tmp_path), "x")
    report.write_text("-", "hello")
    assert capsys.readouterr().out == "hello\n"
    target = tmp_path / "out.txt"
    report.write_text(str(target), "one")
    report.write_text(str(target), "two \U0001f512")  # overwrite, atomically
    assert target.read_text(encoding="utf-8") == "two \U0001f512"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".lockorder-")] == []


def test_sarif_structure(doc):
    sarif = json.loads(report.render_sarif(doc))
    assert sarif["version"] == "2.1.0" and "sarif-2.1.0" in sarif["$schema"]
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["name"] == "lockorder"
    rule_ids = {r["id"] for r in run["tool"]["driver"]["rules"]}
    assert rule_ids == {"potential-deadlock", "gated-cycle"}
    first = run["results"][0]
    assert first["ruleId"] == "potential-deadlock" and first["level"] == "error"
    assert first["partialFingerprints"]["lockorder/v1"]
    loc = first["locations"][0]["physicalLocation"]
    assert loc["region"]["startLine"] >= 1
    assert loc["artifactLocation"]["uri"] == "tests/conftest.py"  # relative, forward slashes
    flows = first["codeFlows"][0]["threadFlows"]
    assert len(flows) == 2 and flows[0]["locations"][0]["location"]["physicalLocation"]
    assert {r["level"] for r in run["results"]} <= {"error", "warning", "note"}


def test_sarif_marks_baselined_results(doc):
    report.apply_baseline(doc, {doc["findings"][0]["fingerprint"]})
    results = json.loads(report.render_sarif(doc))["runs"][0]["results"]
    assert results[0]["suppressions"][0]["kind"] == "external"
    assert "suppressions" not in results[1]


def test_path_to_uri_for_every_platform():
    assert report.path_to_uri(r"C:\Users\me\proj\a b.py") == "file:///C:/Users/me/proj/a%20b.py"
    assert report.path_to_uri("/opt/x y/é.py") == "file:///opt/x%20y/%C3%A9.py"
    assert report.path_to_uri(os.path.join(os.getcwd(), "pkg", "m.py")) == "pkg/m.py"
    assert report.path_to_uri("<frozen importlib>") == "%3Cfrozen%20importlib%3E"


def test_html_is_escaped_and_has_strict_csp(doc):
    evil, bad = evil_doc(doc)
    page = render_html(evil)
    assert "<script" not in page.lower()
    assert "onerror=alert" not in page.replace("onerror=alert(1)&gt;", "")
    assert "<img" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "\U0001f512 naïve 日本語" in page  # unicode survives
    assert f'content="{CSP.replace(chr(39), "&#x27;")}"' in page
    assert "default-src 'none'" in CSP and "script-src" not in CSP
    assert "http://" not in page.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in page
    assert "javascript:" not in page and "<a " not in page


def test_html_has_graph_table_wrapper_and_findings(doc):
    page = render_html(doc)
    assert page.startswith("<!doctype html>")
    assert "<svg " in page and page.count("<circle") >= 5
    assert 'class="ge error"' in page and 'class="ge note"' in page
    assert '<div class="tw"><table>' in page and ".tw{overflow-x:auto}" in page
    assert "overflow-wrap:anywhere" in page
    assert "Potential deadlock" in page and "Gate lock:" in page


def test_html_for_an_empty_run_and_for_a_huge_graph():
    assert "the graph is empty" in render_html(report.build_document(Detector()))
    p = make_primitives(Detector(per_instance=True))
    locks = [p.Lock() for _ in range(300)]
    run_seq(nest(*locks))
    doc = report.build_document(p.detector)
    assert doc["stats"]["edges"] == 300 * 299 // 2
    page = render_html(doc)
    assert "Showing 48 of 300 nodes" in page
    assert len(page) < 400_000


def test_text_report_survives_unreadable_source_paths(doc):
    for f in doc["findings"]:
        for e in f["edges"]:
            e["stack"] = [
                ["Z:\\gone\\file.py", 10, "f"],
                ["/nope/\u2603.py", 2, "g"],
                "junk",
                [1, 2],
            ]
    text = report.render_text(doc)
    assert "gone/file.py:10 in f" in text and "\u2603.py:2 in g" in text
    assert json.loads(report.render_sarif(doc))["runs"][0]["results"]
