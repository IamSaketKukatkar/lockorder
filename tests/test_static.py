from __future__ import annotations

import os
import sys

import pytest

from lockorder import static
from lockorder.static import looks_like_lock

INVERSION = """
import threading

class Store:
    def __init__(self):
        self._index_lock = threading.Lock()
        self._data_lock = threading.Lock()
        self.plain = threading.RLock()   # no "lock" in the name, but declared

    def put(self):
        with self._index_lock:
            with self._data_lock:
                pass

    def compact(self):
        with self._data_lock, self._index_lock:
            pass

    def other(self):
        with self.plain:
            with open("f") as fh:        # not a lock
                pass
"""


def write(tmp_path, name, text, newline="\n"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\n", newline).encode("utf-8"))
    return path


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("lock", True),
        ("_state_lock", True),
        ("writeLock", True),
        ("rlock", True),
        ("mutex", True),
        ("queue_mutex2", True),
        ("not_empty_cond", True),
        ("sem", True),
        ("locks[]", True),
        ("mutexes", True),
        ("blocks", False),
        ("block", False),
        ("clock", False),
        ("seconds", False),
        ("unlock", False),
        ("conn", False),
        ("", False),
    ],
)
def test_looks_like_lock(name, expected):
    assert looks_like_lock(name) is expected


def test_inconsistent_order_is_flagged(tmp_path):
    write(tmp_path, "store.py", INVERSION)
    doc = static.scan([str(tmp_path)])
    assert doc["static"] is True
    assert doc["stats"]["files"] == 1 and doc["stats"]["edges"] == 2
    (f,) = doc["findings"]
    assert f["kind"] == "static-inversion" and f["severity"] == "warning"
    assert "approximate" in f["title"]
    assert sorted(f["locks"]) == ["store.Store._data_lock", "store.Store._index_lock"]
    lines = sorted(e["stack"][0][1] for e in f["edges"])
    assert lines == [12, 16]
    names = {n["name"] for n in doc["nodes"]}
    assert "store.Store.plain" in names  # found through its assignment


def test_crlf_and_unicode_source(tmp_path):
    text = INVERSION.replace("pass", "pass  # héllo \U0001f512")
    write(tmp_path, "store.py", text, newline="\r\n")
    doc = static.scan([str(tmp_path / "store.py")])
    assert len(doc["findings"]) == 1
    assert doc["findings"][0]["edges"][0]["stack"][0][1] in (12, 16)


def test_consistent_order_is_clean(tmp_path):
    write(
        tmp_path,
        "ok.py",
        "def f(a_lock, b_lock):\n    with a_lock:\n        with b_lock: pass\n"
        "def g(a_lock, b_lock):\n    with a_lock, b_lock: pass\n",
    )
    doc = static.scan([str(tmp_path)])
    assert doc["findings"] == [] and doc["stats"]["edges"] == 1


def test_nested_function_does_not_inherit_the_outer_with(tmp_path):
    write(
        tmp_path,
        "cb.py",
        "def f(a_lock, b_lock):\n"
        "    with a_lock:\n"
        "        def later():\n"
        "            with b_lock: pass\n"
        "        cb = lambda: None\n"
        "def g(a_lock, b_lock):\n"
        "    with b_lock:\n"
        "        with a_lock: pass\n",
    )
    doc = static.scan([str(tmp_path)])
    assert doc["findings"] == []  # later() runs after the with has ended


def test_same_attribute_on_two_objects_is_a_note(tmp_path):
    write(
        tmp_path,
        "bank.py",
        "def transfer(src, dst):\n    with src.lock:\n        with dst.lock:\n            pass\n",
    )
    doc = static.scan([str(tmp_path)])
    (f,) = doc["findings"]
    assert f["kind"] == "static-same-name-nesting" and f["severity"] == "note"
    assert f["locks"] == ["*.lock"]


def test_async_with_and_subscripts(tmp_path):
    write(
        tmp_path,
        "aio.py",
        "async def f(self):\n"
        "    async with self.locks[0]:\n"
        "        async with self.db_lock: pass\n"
        "async def g(self):\n"
        "    async with self.db_lock:\n"
        "        async with self.locks[1]: pass\n",
    )
    doc = static.scan([str(tmp_path)])
    assert [f["kind"] for f in doc["findings"]] == ["static-inversion"]


def test_bad_files_are_skipped_not_fatal(tmp_path):
    write(
        tmp_path, "good.py", "def f(a_lock, b_lock):\n    with a_lock:\n        with b_lock: pass\n"
    )
    write(tmp_path, "broken.py", "def f(:\n")
    write(tmp_path, "empty.py", "")
    (tmp_path / "nul.py").write_bytes(b"x = 1\x00\n")
    (tmp_path / "latin.py").write_bytes(b"# -*- coding: utf-8 -*-\nx = '\xff\xfe'\n")
    (tmp_path / "notes.txt").write_text("with a_lock:", encoding="utf-8")
    write(tmp_path, ".venv/lib/skip.py", "def f(:\n")
    doc = static.scan([str(tmp_path)])
    assert doc["stats"]["files"] == 2  # good.py and empty.py
    skipped = {os.path.basename(p["file"]) for p in doc["problems"]}
    assert skipped == {"broken.py", "nul.py", "latin.py"}


def test_oversized_file_is_skipped(tmp_path, monkeypatch):
    write(tmp_path, "big.py", "x = 1\n" * 100)
    monkeypatch.setattr(static, "MAX_FILE_BYTES", 50)
    doc = static.scan([str(tmp_path)])
    assert doc["stats"]["files"] == 0 and "larger than" in doc["problems"][0]["reason"]


def test_missing_path_is_reported(tmp_path):
    doc = static.scan([str(tmp_path / "nope")])
    assert doc["problems"] == [{"file": str(tmp_path / "nope"), "reason": "not found"}]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin rights on Windows")
def test_symlinks_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    write(outside, "secret.py", INVERSION)
    project = tmp_path / "project"
    project.mkdir()
    os.symlink(outside, project / "linked_dir")
    os.symlink(outside / "secret.py", project / "linked.py")
    doc = static.scan([str(project)])
    assert doc["stats"]["files"] == 0 and doc["findings"] == []


def test_deeply_nested_source_does_not_crash(tmp_path):
    deep = "x = " + "(" * 5000 + "1" + ")" * 5000 + "\n"
    write(tmp_path, "deep.py", deep)
    doc = static.scan([str(tmp_path)])
    assert doc["stats"]["files"] + doc["stats"]["files_skipped"] == 1


def test_scanning_this_project_finds_no_inversion():
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lockorder")
    doc = static.scan([root])
    assert doc["stats"]["files"] >= 10
    assert [f for f in doc["findings"] if f["severity"] != "note"] == []
