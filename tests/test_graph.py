import random

import pytest

from lockorder.graph import OrderGraph


def brute_path(edges, src, dst):
    seen, stack = {src}, [src]
    while stack:
        n = stack.pop()
        if n == dst:
            return True
        for a, b in edges:
            if a == n and b not in seen:
                seen.add(b)
                stack.append(b)
    return False


def test_empty_graph():
    g = OrderGraph()
    assert g.nodes == [] and g.edges() == []
    assert not g.has_cycle
    assert g.cycles() == ([], False)
    assert g.sccs() == []


def test_consistent_edges_never_search():
    g = OrderGraph()
    for i in range(50):
        assert g.add_edge(i, i + 1) is None
    assert g.searches == 0 and g.fast_inserts == 50
    assert not g.has_cycle


def test_duplicate_edge_is_ignored():
    g = OrderGraph()
    g.add_edge("a", "b")
    assert g.add_edge("a", "b") is None
    assert g.edge_count == 1


def test_self_edge_rejected():
    with pytest.raises(ValueError):
        OrderGraph().add_edge("a", "a")


def test_two_cycle_reports_path():
    g = OrderGraph()
    assert g.add_edge("a", "b") is None
    assert g.add_edge("b", "a") == ["a", "b"]
    assert g.has_cycle
    assert g.cycles() == ([["a", "b"]], False)


def test_three_cycle_path_and_enumeration():
    g = OrderGraph()
    g.add_edge("a", "b")
    g.add_edge("b", "c")
    assert g.add_edge("c", "a") == ["a", "b", "c"]
    cycles, truncated = g.cycles()
    assert cycles == [["a", "b", "c"]] and not truncated


def test_backward_edge_without_cycle_reorders():
    g = OrderGraph()
    g.add_edge("a", "b")
    g.add_edge("c", "d")
    # d is ordered after a, so this edge goes "backwards" but closes no cycle.
    assert g.add_edge("d", "a") is None
    assert g.searches == 1
    order = g.topological_order()
    for x, y in g.edges():
        assert order.index(x) < order.index(y)


def test_cycle_that_needs_two_back_edges_is_found():
    # a->b, then b->a (back edge). c->b and a->c are both fine for the DAG on
    # their own, but a->c->b->a is a cycle that uses the earlier back edge.
    g = OrderGraph()
    g.add_edge("a", "b")
    assert g.add_edge("b", "a") is not None
    assert g.add_edge("c", "b") is None
    assert g.add_edge("a", "c") is not None
    found = {tuple(c) for c in g.cycles()[0]}
    assert ("a", "b") in found and ("a", "c", "b") in found


def test_dag_order_stays_valid_after_a_cycle():
    g = OrderGraph()
    g.add_edge(1, 2)
    g.add_edge(2, 1)
    g.add_edge(3, 4)
    g.add_edge(4, 5)
    g.add_edge(5, 3)
    order = g.topological_order()
    for a, b in g.edges():
        if (a, b) not in g.back:
            assert order.index(a) < order.index(b)


@pytest.mark.parametrize("seed", range(25))
def test_incremental_detection_matches_brute_force(seed):
    """Differential test: every insertion is checked against a plain search."""
    rng = random.Random(seed)
    n = rng.randint(3, 14)
    g = OrderGraph()
    edges: list[tuple[int, int]] = []
    for _ in range(rng.randint(5, 60)):
        a, b = rng.randrange(n), rng.randrange(n)
        if a == b or (a, b) in edges:
            continue
        closes = brute_path(edges, b, a)
        path = g.add_edge(a, b)
        assert (path is not None) == closes
        if path is not None:
            assert path[0] == b and path[-1] == a
            for x, y in zip(path, path[1:], strict=False):
                assert (x, y) in edges
        edges.append((a, b))
        # The order must stay topological for everything outside ``back``.
        order = {node: i for i, node in enumerate(g.topological_order())}
        for x, y in edges:
            if (x, y) not in g.back:
                assert order[x] < order[y]
    cyclic = any(brute_path(edges, b, a) for a, b in edges)
    assert g.has_cycle == cyclic


@pytest.mark.parametrize("seed", range(10))
def test_enumerated_cycles_are_real_and_unique(seed):
    rng = random.Random(1000 + seed)
    g = OrderGraph()
    edges = set()
    for _ in range(30):
        a, b = rng.randrange(7), rng.randrange(7)
        if a != b:
            g.add_edge(a, b)
            edges.add((a, b))
    cycles, _ = g.cycles(max_len=7, max_cycles=10000)
    seen = set()
    for c in cycles:
        assert len(set(c)) == len(c)
        for i, x in enumerate(c):
            assert (x, c[(i + 1) % len(c)]) in edges
        key = frozenset((x, c[(i + 1) % len(c)]) for i, x in enumerate(c))
        assert key not in seen
        seen.add(key)
    assert bool(cycles) == g.has_cycle


def test_cycle_caps_report_truncation():
    g = OrderGraph()
    nodes = list(range(8))
    for a in nodes:
        for b in nodes:
            if a != b:
                g.add_edge(a, b)
    cycles, truncated = g.cycles(max_len=8, max_cycles=25)
    assert len(cycles) == 25 and truncated
    short, truncated = g.cycles(max_len=2, max_cycles=100000)
    assert truncated and all(len(c) <= 2 for c in short)
    assert len(short) == 28  # one 2-cycle per unordered pair of 8 nodes


def test_large_chain_is_fast_and_acyclic():
    g = OrderGraph()
    for i in range(20000):
        g.add_edge(i, i + 1)
    assert not g.has_cycle and g.searches == 0
    assert g.add_edge(20000, 0) is not None


def test_sccs_only_nontrivial():
    g = OrderGraph()
    g.add_edge("a", "b")
    g.add_edge("b", "a")
    g.add_edge("b", "c")
    comps = [sorted(c) for c in g.sccs()]
    assert comps == [["a", "b"]]
