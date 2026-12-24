"""Self-contained HTML report with the lock graph drawn as inline SVG.

Safety rules for this file:

* Every string that comes from the run (lock names, file names, thread names,
  function names) goes through ``html.escape`` before it is written.
* A strict Content-Security-Policy allows no scripts and no external loads.
  The only thing allowed is the inline stylesheet.
* The page contains no links built from run data.
"""

from __future__ import annotations

import math
from html import escape

from .detector import short_path

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "base-uri 'none'; form-action 'none'"
)

MAX_GRAPH_NODES = 48

_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1b1f24;--mut:#59636e;--line:#d0d7de;--card:#f6f8fa;
--err:#b42318;--warn:#b54708;--note:#175cd3;--ok:#067647}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--mut:#9198a1;--line:#30363d;
--card:#161b22;--err:#ff7b72;--warn:#e3b341;--note:#79c0ff;--ok:#56d364}}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1000px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px}h2{font-size:18px;margin:28px 0 8px}
h3{font-size:15px;margin:0 0 6px}
p{margin:6px 0}.mut{color:var(--mut)}
.cards{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 12px;
min-width:110px}
.card b{display:block;font-size:20px}
.f{border:1px solid var(--line);border-left-width:5px;border-radius:8px;padding:10px 12px;
margin:10px 0;background:var(--card)}
.f.error{border-left-color:var(--err)}.f.warning{border-left-color:var(--warn)}
.f.note{border-left-color:var(--note)}
.tag{display:inline-block;font-size:12px;font-weight:600;padding:1px 7px;border-radius:10px;
border:1px solid currentColor;margin-right:6px}
.tag.error{color:var(--err)}.tag.warning{color:var(--warn)}.tag.note{color:var(--note)}
.tag.ok{color:var(--ok)}
code,pre{font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
pre{margin:6px 0;padding:8px;background:var(--bg);border:1px solid var(--line);border-radius:6px;
overflow-x:auto;white-space:pre-wrap;overflow-wrap:anywhere}
.tw{overflow-x:auto}
table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top;
overflow-wrap:anywhere}
th{font-size:13px;color:var(--mut)}
svg{max-width:100%;height:auto;display:block;margin:0 auto}
.gn{fill:var(--card);stroke:var(--fg);stroke-width:1.5}
.gn.hot{stroke:var(--err);stroke-width:3}
.gt{fill:var(--fg);font:600 13px system-ui,sans-serif;text-anchor:middle;dominant-baseline:central}
.ge{stroke:var(--mut);stroke-width:1.3;fill:none}
.ge.error{stroke:var(--err);stroke-width:2.6}.ge.warning{stroke:var(--warn);stroke-width:2.6}
.ge.note{stroke:var(--note);stroke-width:2;stroke-dasharray:5 4}
.ah{fill:var(--mut)}.ah.error{fill:var(--err)}.ah.warning{fill:var(--warn)}.ah.note{fill:var(--note)}
"""


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def _graph_svg(doc: dict) -> tuple[str, list[dict]]:
    """Return the SVG markup and the nodes that were drawn (for the legend)."""
    nodes = {n["id"]: n for n in doc.get("nodes", []) if isinstance(n, dict) and "id" in n}
    edges = [e for e in doc.get("edges", []) if e.get("from") in nodes and e.get("to") in nodes]
    # Colour of each edge: the most severe finding whose cycle uses it.
    rank = {"note": 0, "warning": 1, "error": 2}
    hot_edges: dict[tuple, str] = {}
    hot_nodes: dict[object, str] = {}
    self_loops: dict[object, str] = {}
    for f in doc.get("findings", []):
        ids = [i for i in f.get("lock_ids", []) if i in nodes]
        sev = f.get("severity", "note")
        if f.get("baselined"):
            sev = "note"
        for i in ids:
            if rank.get(sev, 0) >= rank.get(hot_nodes.get(i, "note"), 0):
                hot_nodes[i] = sev
        if len(ids) == 1:
            if rank.get(sev, 0) >= rank.get(self_loops.get(ids[0], "note"), 0):
                self_loops[ids[0]] = sev
            continue
        for k in range(len(ids)):
            pair = (ids[k], ids[(k + 1) % len(ids)])
            if rank.get(sev, 0) >= rank.get(hot_edges.get(pair, "note"), 0):
                hot_edges[pair] = sev

    degree: dict[object, int] = {}
    for e in edges:
        degree[e["from"]] = degree.get(e["from"], 0) + 1
        degree[e["to"]] = degree.get(e["to"], 0) + 1
    chosen = list(hot_nodes)
    for nid in sorted(degree, key=lambda i: (-degree[i], str(i))):
        if len(chosen) >= MAX_GRAPH_NODES:
            break
        if nid not in hot_nodes:
            chosen.append(nid)
    chosen = chosen[: max(MAX_GRAPH_NODES, len(hot_nodes))]
    if not chosen:
        return "", []
    shown = set(chosen)

    count = len(chosen)
    radius = max(90.0, 26.0 * count / math.pi)
    size = 2 * radius + 120
    cx = cy = size / 2
    pos = {}
    for i, nid in enumerate(chosen):
        ang = 2 * math.pi * i / count - math.pi / 2
        pos[nid] = (cx + radius * math.cos(ang), cy + radius * math.sin(ang))
    number = {nid: i + 1 for i, nid in enumerate(chosen)}
    r = 17.0

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size:.0f} {size:.0f}" '
        f'width="{min(size, 760):.0f}" role="img" aria-label="Lock-order graph">'
    ]
    for e in edges:
        a, b = e["from"], e["to"]
        if a not in shown or b not in shown:
            continue
        sev = hot_edges.get((a, b), "")
        (x1, y1), (x2, y2) = pos[a], pos[b]
        dx, dy = x2 - x1, y2 - y1
        dist = math.hypot(dx, dy) or 1.0
        ux, uy = dx / dist, dy / dist
        sx, sy = x1 + ux * r, y1 + uy * r
        ex, ey = x2 - ux * (r + 2), y2 - uy * (r + 2)
        # Bend the line a little so that a -> b and b -> a do not overlap.
        mx, my = (sx + ex) / 2 - uy * 14, (sy + ey) / 2 + ux * 14
        parts.append(
            f'<path class="ge {sev}" d="M{sx:.1f},{sy:.1f} Q{mx:.1f},{my:.1f} {ex:.1f},{ey:.1f}"/>'
        )
        # Arrow head, pointing along the end of the curve.
        tx, ty = ex - mx, ey - my
        tl = math.hypot(tx, ty) or 1.0
        tx, ty = tx / tl, ty / tl
        p1 = (ex - tx * 9 - ty * 4.5, ey - ty * 9 + tx * 4.5)
        p2 = (ex - tx * 9 + ty * 4.5, ey - ty * 9 - tx * 4.5)
        parts.append(
            f'<polygon class="ah {sev}" points="{ex:.1f},{ey:.1f} {p1[0]:.1f},{p1[1]:.1f} '
            f'{p2[0]:.1f},{p2[1]:.1f}"/>'
        )
    for nid, sev in self_loops.items():
        if nid not in pos:
            continue
        x, y = pos[nid]
        parts.append(f'<circle class="ge {sev}" cx="{x:.1f}" cy="{y - r - 9:.1f}" r="11"/>')
    for nid in chosen:
        x, y = pos[nid]
        hot = " hot" if hot_nodes.get(nid) in ("error", "warning") else ""
        parts.append(f'<circle class="gn{hot}" cx="{x:.1f}" cy="{y:.1f}" r="{r}"/>')
        parts.append(f'<text class="gt" x="{x:.1f}" y="{y:.1f}">{number[nid]}</text>')
    parts.append("</svg>")
    legend = [{"n": number[nid], **nodes[nid]} for nid in chosen]
    return "".join(parts), legend


def render_html(doc: dict, fail_on: str = "warning") -> str:
    stats = doc.get("stats", {})
    findings = doc.get("findings", [])
    static = bool(doc.get("static"))
    title = "lockorder static scan" if static else "lockorder report"
    out = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{_e(CSP)}">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="referrer" content="no-referrer">',
        f"<title>{_e(title)}</title>",
        f"<style>{_CSS}</style></head><body><main>",
        f"<h1>{_e(title)}</h1>",
    ]
    meta = " · ".join(
        [
            f"lockorder {doc.get('version', '')}",
            str(doc.get("generated", "")),
            f"Python {doc.get('python', '')}",
        ]
    )
    out.append(f'<p class="mut">{_e(meta)}</p>')
    if doc.get("command"):
        out.append(
            f'<p class="mut">Command: <code>{_e(" ".join(map(str, doc["command"])))}</code></p>'
        )
    if static:
        out.append(
            '<p><span class="tag warning">approximate</span>This is the static scan. It only looks '
            "at names in nested <code>with</code> statements; it does not know which objects those "
            "names refer to.</p>"
        )
        cards = [
            ("Files", stats.get("files", 0)),
            ("Lock-like names", stats.get("lock_names", 0)),
            ("Nesting orders", stats.get("edges", 0)),
        ]
    else:
        cards = [
            ("Locks created", stats.get("locks_created", 0)),
            ("Lock classes", stats.get("lock_classes", 0)),
            ("Order edges", stats.get("edges", 0)),
            ("Same-class nestings", stats.get("same_class_edges", 0)),
            ("Threads", stats.get("threads_seen", 0)),
            ("Cycles", stats.get("cycles", 0)),
        ]
    for sev in ("error", "warning", "note"):
        cards.append((sev.capitalize() + "s", sum(1 for f in findings if f.get("severity") == sev)))
    out.append('<div class="cards">')
    for label, value in cards:
        out.append(f'<div class="card"><b>{_e(value)}</b>{_e(label)}</div>')
    out.append("</div>")

    wd = doc.get("watchdog")
    if wd:
        out.append("<h2>Watchdog: the program was stuck</h2>")
        out.append(f"<pre>{_e(wd.get('text', ''))}</pre>")

    out.append("<h2>Findings</h2>")
    if not findings:
        out.append(
            '<p><span class="tag ok">ok</span>No lock-order problems found in the code paths '
            "that ran.</p>"
        )
    for n, f in enumerate(findings, 1):
        sev = f.get("severity", "note")
        sev = sev if sev in ("error", "warning", "note") else "note"
        out.append(f'<div class="f {sev}">')
        base = ' <span class="tag ok">in baseline</span>' if f.get("baselined") else ""
        out.append(
            f'<h3><span class="tag {sev}">{_e(sev)}</span>{base}{n}. {_e(f.get("title", ""))}</h3>'
        )
        out.append(f"<p>{_e(f.get('detail', ''))}</p>")
        if f.get("gates"):
            out.append(f"<p>Gate lock: <code>{_e(', '.join(map(str, f['gates'])))}</code></p>")
        if f.get("tests"):
            out.append(
                f"<p>First seen in: <code>{_e(', '.join(map(str, f['tests'][:5])))}</code></p>"
            )
        for i, e in enumerate(f.get("edges", []), 1):
            holding = e.get("holding") or [e.get("from")]
            out.append(
                f"<p><b>Step {i}.</b> Thread <code>{_e(e.get('thread', '?'))}</code> took "
                f"<code>{_e(e.get('to', ''))}</code> while holding "
                f"<code>{_e('; '.join(map(str, holding)))}</code></p>"
            )
            lines = []
            for fr in (e.get("stack") or [])[:12]:
                if isinstance(fr, list) and len(fr) == 3:
                    lines.append(f"{short_path(str(fr[0]))}:{fr[1]} in {fr[2]}")
            if lines:
                out.append(f"<pre>{_e(chr(10).join(lines))}</pre>")
        out.append(
            f'<p class="mut">id <code>{_e(f.get("fingerprint", ""))}</code> · '
            f"{_e(f.get('kind', ''))}</p>"
        )
        out.append("</div>")

    svg, legend = _graph_svg(doc)
    out.append("<h2>Lock-order graph</h2>")
    if svg:
        total = len(doc.get("nodes", []))
        note = "" if len(legend) >= total else f" Showing {len(legend)} of {total} nodes."
        out.append(
            '<p class="mut">An arrow A → B means some thread took B while holding A. Red and '
            "orange arrows are part of a cycle; a dashed blue arrow is a cycle guarded by a gate "
            f"lock; a small loop on a node is two locks of that class nested.{_e(note)}</p>"
        )
        out.append(svg)
        out.append('<div class="tw"><table><thead><tr><th>#</th><th>Lock</th><th>Kind</th>')
        out.append("<th>Instances</th></tr></thead><tbody>")
        for item in legend:
            out.append(
                f"<tr><td>{_e(item['n'])}</td><td><code>{_e(item.get('name', ''))}</code></td>"
                f"<td>{_e(item.get('kind', ''))}</td><td>{_e(item.get('instances', ''))}</td></tr>"
            )
        out.append("</tbody></table></div>")
    else:
        out.append(
            '<p class="mut">No lock was taken while holding another, so the graph is empty.</p>'
        )

    out.append(
        '<p class="mut">Gate: findings at severity '
        f"<code>{_e(fail_on)}</code> or above fail the run. Only locks created after the detector "
        "was installed, and only code paths that actually ran, are in this report.</p>"
    )
    out.append("</main></body></html>")
    return "\n".join(out) + "\n"
