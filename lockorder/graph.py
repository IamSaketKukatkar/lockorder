"""The lock-order graph.

A node is a lock (or a lock class). An edge ``a -> b`` means "some thread took
``b`` while it was already holding ``a``". A cycle in this graph means the
locks were taken in inconsistent orders, which is a potential deadlock.

Two things live here:

* **Incremental cycle detection.** Every new edge is checked as it is added,
  using the Pearce-Kelly dynamic topological order: the graph keeps a
  topological order of its nodes, an edge that agrees with that order costs
  O(1), and only an edge that goes "backwards" triggers a search, limited to
  the nodes between its two ends. An edge that closes a cycle is kept in a
  separate ``back`` set so the remaining graph stays a DAG and the order stays
  valid. ``has_cycle`` is therefore always known without any search.
* **Cycle enumeration.** Only when the graph is cyclic, ``cycles()`` finds the
  strongly connected components (Tarjan) and lists the elementary cycles
  inside each one, with a cap on length and count.

The graph knows nothing about threads or stack traces. Those are attached to
edges by the detector as ``EdgeInfo`` objects.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable

Node = Hashable


class OrderGraph:
    """Directed graph with online cycle detection."""

    def __init__(self) -> None:
        self.succ: dict[Node, set[Node]] = {}
        self.pred: dict[Node, set[Node]] = {}
        # The acyclic part: every edge except the ones in ``back``.
        self._dag_succ: dict[Node, set[Node]] = {}
        self._dag_pred: dict[Node, set[Node]] = {}
        self._ord: dict[Node, int] = {}
        self._by_ord: list[Node] = []
        # Edges that closed a cycle at the moment they were added.
        self.back: set[tuple[Node, Node]] = set()
        self.edge_count = 0
        # Counters used by the tests and the benchmark to show the fast path.
        self.fast_inserts = 0
        self.searches = 0

    # ------------------------------------------------------------------ nodes

    def add_node(self, n: Node) -> None:
        if n in self._ord:
            return
        self._ord[n] = len(self._by_ord)
        self._by_ord.append(n)
        self.succ[n] = set()
        self.pred[n] = set()
        self._dag_succ[n] = set()
        self._dag_pred[n] = set()

    @property
    def nodes(self) -> list[Node]:
        return list(self._by_ord)

    def edges(self) -> list[tuple[Node, Node]]:
        return [(a, b) for a, out in self.succ.items() for b in out]

    def has_edge(self, a: Node, b: Node) -> bool:
        out = self.succ.get(a)
        return out is not None and b in out

    @property
    def has_cycle(self) -> bool:
        return bool(self.back)

    def topological_order(self) -> list[Node]:
        """Order that is valid for every edge not in ``back``."""
        return list(self._by_ord)

    # ------------------------------------------------------------------ edges

    def add_edge(self, a: Node, b: Node) -> list[Node] | None:
        """Add ``a -> b``. Return a cycle if this edge closes one.

        The returned list is a path ``[b, ..., a]``: following it and then the
        new edge ``a -> b`` goes round the cycle. Returns ``None`` when the
        edge already exists or closes no cycle. Self edges are rejected.
        """
        if a == b:
            raise ValueError("self edges are not allowed in the order graph")
        self.add_node(a)
        self.add_node(b)
        if b in self.succ[a]:
            return None
        self.succ[a].add(b)
        self.pred[b].add(a)
        self.edge_count += 1

        if self.back:
            # The graph already has a cycle, so the topological order only
            # covers part of it. Fall back to a plain search over all edges.
            self.searches += 1
            path = self._find_path(b, a)
            if path is not None:
                self.back.add((a, b))
                return path
            # No cycle through this edge at all, so it is safe in the DAG.
            self._dag_insert(a, b)
            return None

        path = self._dag_insert(a, b)
        if path is not None:
            self.back.add((a, b))
        return path

    def _dag_insert(self, a: Node, b: Node) -> list[Node] | None:
        """Pearce-Kelly insertion of ``a -> b`` into the acyclic part."""
        ord_ = self._ord
        lb, ub = ord_[b], ord_[a]
        if lb > ub:
            # ``a`` is already before ``b``: nothing to do.
            self.fast_inserts += 1
            self._dag_succ[a].add(b)
            self._dag_pred[b].add(a)
            return None

        self.searches += 1
        # Forward search from b, only through nodes ordered at or before a.
        parent: dict[Node, Node | None] = {b: None}
        stack = [b]
        while stack:
            n = stack.pop()
            for m in self._dag_succ[n]:
                if m == a:
                    path = [a, n]
                    p = parent[n]
                    while p is not None:
                        path.append(p)
                        p = parent[p]
                    path.reverse()
                    return path
                if m not in parent and ord_[m] < ub:
                    parent[m] = n
                    stack.append(m)
        forward = list(parent)

        # Backward search from a, only through nodes ordered at or after b.
        seen = {a}
        stack = [a]
        while stack:
            n = stack.pop()
            for m in self._dag_pred[n]:
                if m not in seen and ord_[m] > lb:
                    seen.add(m)
                    stack.append(m)
        backward = list(seen)

        # Reorder: everything that must come before b, then b's descendants,
        # reusing exactly the order slots these nodes already occupy.
        backward.sort(key=ord_.__getitem__)
        forward.sort(key=ord_.__getitem__)
        moved = backward + forward
        slots = sorted(ord_[n] for n in moved)
        for n, slot in zip(moved, slots, strict=True):
            ord_[n] = slot
            self._by_ord[slot] = n

        self._dag_succ[a].add(b)
        self._dag_pred[b].add(a)
        return None

    def _find_path(self, src: Node, dst: Node) -> list[Node] | None:
        """Depth-first search over all edges. Returns ``[src, ..., dst]``."""
        if src == dst:
            return [src]
        parent: dict[Node, Node | None] = {src: None}
        stack = [src]
        while stack:
            n = stack.pop()
            for m in self.succ.get(n, ()):
                if m in parent:
                    continue
                parent[m] = n
                if m == dst:
                    path = [m]
                    p: Node | None = n
                    while p is not None:
                        path.append(p)
                        p = parent[p]
                    path.reverse()
                    return path
                stack.append(m)
        return None

    # ----------------------------------------------------------- enumeration

    def sccs(self) -> list[list[Node]]:
        """Strongly connected components with more than one node (Tarjan)."""
        index: dict[Node, int] = {}
        low: dict[Node, int] = {}
        on_stack: set[Node] = set()
        stack: list[Node] = []
        out: list[list[Node]] = []
        counter = 0
        for root in self._by_ord:
            if root in index:
                continue
            work: list[tuple[Node, Iterable[Node]]] = [(root, iter(self.succ[root]))]
            index[root] = low[root] = counter
            counter += 1
            stack.append(root)
            on_stack.add(root)
            while work:
                n, it = work[-1]
                advanced = False
                for m in it:
                    if m not in index:
                        index[m] = low[m] = counter
                        counter += 1
                        stack.append(m)
                        on_stack.add(m)
                        work.append((m, iter(self.succ[m])))
                        advanced = True
                        break
                    if m in on_stack:
                        low[n] = min(low[n], index[m])
                if advanced:
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[n])
                if low[n] == index[n]:
                    comp = []
                    while True:
                        m = stack.pop()
                        on_stack.discard(m)
                        comp.append(m)
                        if m == n:
                            break
                    if len(comp) > 1:
                        out.append(comp)
        return out

    def cycles(self, max_len: int = 8, max_cycles: int = 200) -> tuple[list[list[Node]], bool]:
        """Elementary cycles, shortest first, each as ``[n0, n1, ..., nk]``.

        The cycle is ``n0 -> n1 -> ... -> nk -> n0``. Every cycle is reported
        once, starting at its earliest node. Returns ``(cycles, truncated)``;
        ``truncated`` is true when a cap stopped the search early.
        """
        if not self.back:
            return [], False
        found: list[list[Node]] = []
        position = {n: i for i, n in enumerate(self._by_ord)}
        state = {"truncated": False}

        def walk(n: Node, start: Node, members: set[Node], path: list[Node]) -> bool:
            """Extend ``path``; return False to stop the whole search."""
            for m in sorted(self.succ[n], key=position.__getitem__):
                if m == start:
                    found.append(list(path))
                    if len(found) >= max_cycles:
                        state["truncated"] = True
                        return False
                    continue
                # Only nodes later than ``start``: each cycle is then found
                # exactly once, from its earliest node.
                if m not in members or m in path or position[m] < position[start]:
                    continue
                if len(path) >= max_len:
                    state["truncated"] = True
                    continue
                path.append(m)
                keep_going = walk(m, start, members, path)
                path.pop()
                if not keep_going:
                    return False
            return True

        for comp in self.sccs():
            members = set(comp)
            comp.sort(key=position.__getitem__)
            for start in comp:
                if not walk(start, start, members, [start]):
                    found.sort(key=len)
                    return found, True
        found.sort(key=len)
        return found, state["truncated"]
