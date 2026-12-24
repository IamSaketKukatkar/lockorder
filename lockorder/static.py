"""Static mode: a small, approximate check that needs no run.

It parses Python files with ``ast`` and looks for nested ``with`` statements
on lock-like expressions::

    with self._a_lock:
        with self._b_lock:   # order: A then B
            ...

Every nesting gives an edge "outer -> inner" between *names*. If the code base
nests the same two names in both orders, that is flagged.

This is deliberately labelled approximate everywhere it is shown:

* It only sees ``with`` statements nested inside one function. Locks taken in
  a function that is *called* under a lock are missed (the runtime detector
  sees those).
* It goes by names. ``self.lock`` in class ``A`` becomes ``module.A.lock``;
  ``other.lock`` becomes ``*.lock`` because the type of ``other`` is unknown.
* A name counts as a lock when it was assigned from ``Lock()``, ``RLock()``,
  ``Condition()`` or a semaphore in the same file, or when it looks like one
  (contains ``lock``, ``mutex``, ``cond`` or ``sem``).
"""

from __future__ import annotations

import ast
import datetime as _dt
import os
import platform
import re

from . import __version__
from .detector import _fingerprint
from .graph import OrderGraph
from .report import SCHEMA

MAX_FILE_BYTES = 2 * 1024 * 1024
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
}
_LOCK_WORDS = {"lock", "rlock", "mutex", "mtx", "cond", "condition", "cv", "sem", "semaphore"}
_NOT_LOCKS = {"block", "clock", "unlock", "deadlock", "flock"}
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_FACTORIES = {"Lock", "RLock", "Condition", "Semaphore", "BoundedSemaphore"}


def _dotted(node: ast.AST) -> str | None:
    """``a.b.c`` or ``a.b[...]`` as text; None for anything more complex."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    if isinstance(node, ast.Subscript):
        base = _dotted(node.value)
        return f"{base}[]" if base else None
    return None


def looks_like_lock(name: str) -> bool:
    """True for ``_state_lock``, ``writeLock``, ``mutex``; false for ``block``."""
    words = [w for w in _CAMEL.sub("_", name).lower().split("_") if w]
    for w in words:
        w = w.rstrip("0123456789[]")
        for form in (w, w.removesuffix("es"), w.removesuffix("s")):  # locks, mutexes
            if form in _LOCK_WORDS or (form.endswith("lock") and form not in _NOT_LOCKS):
                return True
    return False


def _is_factory_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = _dotted(node.func)
    return bool(name) and name.split(".")[-1] in _FACTORIES


class _Visitor(ast.NodeVisitor):
    def __init__(self, module: str, file: str) -> None:
        self.module = module
        self.file = file
        self.classes: list[str] = []
        self.held: list[tuple[str, int]] = []
        self.declared: set[str] = set()
        self.edges: list[tuple[str, str, int, int]] = []  # outer, inner, outer line, inner line
        self.names: set[str] = set()

    # Names -----------------------------------------------------------------

    def _qualify(self, text: str) -> str:
        parts = text.split(".")
        if parts[0] in ("self", "cls") and len(parts) > 1 and self.classes:
            return ".".join([self.module, self.classes[-1], *parts[1:]])
        if len(parts) == 1:
            return f"{self.module}.{text}"
        return "*." + parts[-1]

    def _lock_name(self, expr: ast.AST) -> str | None:
        text = _dotted(expr)
        if text is None:
            return None
        qualified = self._qualify(text)
        last = text.split(".")[-1]
        if qualified in self.declared or looks_like_lock(last):
            return qualified
        return None

    def collect_declarations(self, tree: ast.AST) -> None:
        """First pass: remember names assigned from ``threading.Lock()`` etc."""
        classes: list[str] = []

        def walk(node: ast.AST) -> None:
            is_class = isinstance(node, ast.ClassDef)
            if is_class:
                classes.append(node.name)
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign) and _is_factory_call(node.value):
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign) and node.value and _is_factory_call(node.value):
                targets = [node.target]
            for t in targets:
                text = _dotted(t)
                if text:
                    saved, self.classes = self.classes, list(classes)
                    self.declared.add(self._qualify(text))
                    self.classes = saved
            for child in ast.iter_child_nodes(node):
                walk(child)
            if is_class:
                classes.pop()

        walk(tree)

    # Scopes ----------------------------------------------------------------

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.classes.append(node.name)
        saved, self.held = self.held, []
        self.generic_visit(node)
        self.held = saved
        self.classes.pop()

    def _function(self, node: ast.AST) -> None:
        # A nested function body does not run under the enclosing with.
        saved, self.held = self.held, []
        self.generic_visit(node)
        self.held = saved

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function
    visit_Lambda = _function

    # With ------------------------------------------------------------------

    def _with(self, node: ast.With | ast.AsyncWith) -> None:
        pushed = 0
        for item in node.items:
            self.visit(item.context_expr)
            name = self._lock_name(item.context_expr)
            if name is None:
                continue
            line = getattr(item.context_expr, "lineno", node.lineno)
            self.names.add(name)
            for outer, outer_line in self.held:
                self.edges.append((outer, name, outer_line, line))
            self.held.append((name, line))
            pushed += 1
        for stmt in node.body:
            self.visit(stmt)
        if pushed:
            del self.held[-pushed:]

    visit_With = _with
    visit_AsyncWith = _with


def _module_name(path: str, root: str) -> str:
    rel = os.path.relpath(path, root) if root else os.path.basename(path)
    rel = rel.replace("\\", "/")
    if rel.endswith(".py"):
        rel = rel[:-3]
    if rel.endswith("/__init__"):
        rel = rel[: -len("/__init__")]
    return rel.replace("/", ".") or "module"


def iter_python_files(paths: list[str]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return ``(files, problems)``; each file comes with the root it was found under."""
    files: list[tuple[str, str]] = []
    problems: list[tuple[str, str]] = []
    for p in paths:
        if os.path.isdir(p):
            for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d))
                )
                for name in sorted(filenames):
                    full = os.path.join(dirpath, name)
                    if name.endswith(".py") and not os.path.islink(full):
                        files.append((full, p))
        elif os.path.isfile(p):
            files.append((p, os.path.dirname(p)))
        else:
            problems.append((p, "not found"))
    return files, problems


def scan_source(source: bytes | str, file: str, module: str) -> _Visitor:
    """Scan one file's source. Raises SyntaxError/ValueError on bad input."""
    tree = ast.parse(source, filename=file)
    visitor = _Visitor(module, file)
    visitor.collect_declarations(tree)
    visitor.visit(tree)
    return visitor


def scan(paths: list[str], max_len: int = 6, max_cycles: int = 100) -> dict:
    """Scan files and folders and return a run document (see ``report.py``)."""
    files, problems = iter_python_files(paths)
    graph = OrderGraph()
    where: dict[tuple[str, str], list[tuple[str, int, int]]] = {}
    self_nest: dict[str, tuple[str, int, int]] = {}
    names: set[str] = set()
    scanned = 0
    for file, root in files:
        try:
            if os.path.getsize(file) > MAX_FILE_BYTES:
                problems.append((file, "larger than 2 MB, skipped"))
                continue
            with open(file, "rb") as fh:
                source = fh.read(MAX_FILE_BYTES + 1)
        except PermissionError:
            problems.append((file, "permission denied"))
            continue
        except OSError as exc:
            problems.append((file, exc.strerror or str(exc)))
            continue
        try:
            visitor = scan_source(source, file, _module_name(file, root))
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            problems.append((file, f"cannot parse: {type(exc).__name__}"))
            continue
        scanned += 1
        names |= visitor.names
        for outer, inner, outer_line, inner_line in visitor.edges:
            if outer == inner:
                self_nest.setdefault(outer, (file, outer_line, inner_line))
                continue
            graph.add_edge(outer, inner)
            where.setdefault((outer, inner), []).append((file, outer_line, inner_line))

    ids = {name: i + 1 for i, name in enumerate(sorted(names))}
    findings = []
    cycles, truncated = graph.cycles(max_len, max_cycles)
    for cyc in cycles:
        n = len(cyc)
        pairs = [(cyc[i], cyc[(i + 1) % n]) for i in range(n)]
        edges = []
        for a, b in pairs:
            file, outer_line, inner_line = where[(a, b)][0]
            edges.append(
                {
                    "from": a,
                    "to": b,
                    "thread": "(static)",
                    "all_threads": [],
                    "holding": [a],
                    "stack": [
                        [file, inner_line, f"with {b.split('.')[-1]}"],
                        [file, outer_line, f"with {a.split('.')[-1]}"],
                    ],
                }
            )
        i = cyc.index(min(cyc))
        canon = cyc[i:] + cyc[:i]
        findings.append(
            {
                "kind": "static-inversion",
                "severity": "warning",
                "title": (
                    f"Nested with-statements take {n} lock names in conflicting orders "
                    "(approximate)"
                ),
                "detail": (
                    "Static scan, by name only. Check whether these names can refer to the "
                    "same locks at run time. Cycle: " + " -> ".join([*cyc, cyc[0]])
                ),
                "locks": list(cyc),
                "lock_ids": [ids[c] for c in cyc],
                "edges": edges,
                "gates": [],
                "fingerprint": _fingerprint("static-inversion", canon),
                "tests": [],
            }
        )
    for name, (file, outer_line, inner_line) in sorted(self_nest.items()):
        findings.append(
            {
                "kind": "static-same-name-nesting",
                "severity": "note",
                "title": f"The same lock expression is nested inside itself: {name} (approximate)",
                "detail": (
                    "Static scan, by name only. If both with-statements use the same plain "
                    "Lock this blocks forever; if they are two different objects with the "
                    "same attribute name, the two must always be ordered the same way."
                ),
                "locks": [name],
                "lock_ids": [ids[name]],
                "edges": [
                    {
                        "from": name,
                        "to": name,
                        "thread": "(static)",
                        "all_threads": [],
                        "holding": [name],
                        "stack": [
                            [file, inner_line, "inner with"],
                            [file, outer_line, "outer with"],
                        ],
                    }
                ],
                "gates": [],
                "fingerprint": _fingerprint("static-same-name-nesting", [name]),
                "tests": [],
            }
        )
    findings.sort(key=lambda f: (f["severity"] != "warning", f["fingerprint"]))
    return {
        "tool": "lockorder",
        "version": __version__,
        "schema": SCHEMA,
        "static": True,
        "generated": _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "command": ["static", *paths],
        "watchdog": None,
        "stats": {
            "files": scanned,
            "files_skipped": len(problems),
            "lock_names": len(names),
            "edges": graph.edge_count,
            "cycles": len(cycles),
            "cycle_search_truncated": truncated,
        },
        "nodes": [
            {
                "id": i,
                "name": name,
                "kind": "name",
                "file": "",
                "line": 0,
                "func": "",
                "instances": "",
            }
            for name, i in sorted(ids.items(), key=lambda kv: kv[1])
        ],
        "edges": [
            {
                "from": ids[a],
                "to": ids[b],
                "threads": [],
                "locksets": 0,
                "first_thread": "",
                "first_stack": [],
            }
            for a, b in graph.edges()
        ],
        "findings": findings,
        "problems": [{"file": f, "reason": r} for f, r in problems],
    }
