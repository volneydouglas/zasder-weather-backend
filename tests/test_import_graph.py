"""Nothing imports app.main, and the leaves stay leaves (2.9).

At 2.8.1 main.py was the hub of a nine-module import ring: alerts,
map_beacon and mcp reached `effective_wu_key`, `_pd_effective`,
`ensure_server_id` and `require_token` through function-body
`from .main import ...` lines, and the modules main imports at its top
(config_backup, crawlspace_watch, nws_watch, rule_overlap,
station_display) closed the loop through alerts. Every cycle was held
open by a late import; with top-level imports only there were none
(2.9 architecture review, backend A4). The fix was four small leaf
modules — auth, macs, server_identity, readings — plus a home for the
two resolvers (integrations.effective_wu_key,
public_dashboard.effective_config).

This test reads app/ as source (no import side effects) and pins three
things: no module in the package imports `main`, at the top or inside a
function (a route module that needs something from main has found a
seam to cut, not a reason for a late import); the leaves import nothing
from the modules that used to reach into main; and Tarjan over the
intra-package graph, function-body imports INCLUDED, finds no strongly
connected component that contains main. Mutation-checked: a late
`from . import main` added to app/macs.py fails the first and third.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

# The leaves: each may import db and config (and each other) and nothing
# that reaches back into the route layer.
LEAVES = ("auth", "macs", "server_identity", "readings")
NOT_FROM_A_LEAF = ("main", "alerts", "mcp", "map_beacon")


def _modules() -> dict[str, Path]:
    """dotted name relative to the package ('main', 'private.relay',
    'routers.public') -> path, for every module under app/."""
    out: dict[str, Path] = {}
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
            if not parts:
                continue                      # app/__init__.py itself
        out[".".join(parts)] = path
    return out


def _resolve(importer: str, is_package: bool, level: int,
             module: str | None, names: list[str], known: set[str]) -> set[str]:
    """The package-relative module names one `from`-import reaches.
    `from . import x` names a sibling module; `from .x import y` names x;
    `from ..x import y` climbs. An absolute `app.x` counts too."""
    out: set[str] = set()
    if level == 0:
        # `from app.x import y`: x, and y when x is a package and y its
        # module. `from app import main`: main itself (CodeRabbit, PR #152:
        # the bare-package spelling named nothing, so the one import this
        # file exists to forbid passed it).
        if module == "app":
            out |= {n for n in names if n in known}
        elif module and module.startswith("app."):
            cand = module.removeprefix("app.")
            if cand in known:
                out.add(cand)
            out |= {f"{cand}.{n}" for n in names if f"{cand}.{n}" in known}
        return out
    base = importer.split(".")
    if not is_package:
        base = base[:-1]
    base = base[:len(base) - (level - 1)] if level > 1 else base
    if module:
        cand = ".".join(base + module.split("."))
        # from ..x import y: x may be a module (cand) or a package whose
        # members are the names.
        if cand in known:
            out.add(cand)
        for n in names:
            sub = f"{cand}.{n}"
            if sub in known:
                out.add(sub)
    else:
        for n in names:
            cand = ".".join(base + [n])
            if cand in known:
                out.add(cand)
    return out


def _graph() -> dict[str, set[str]]:
    mods = _modules()
    known = set(mods)
    graph: dict[str, set[str]] = {}
    for name, path in mods.items():
        tree = ast.parse(path.read_text(), filename=str(path))
        is_package = path.name == "__init__.py"
        edges: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                edges |= _resolve(name, is_package, node.level, node.module,
                                  [a.name for a in node.names], known)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.startswith("app."):
                        cand = a.name.removeprefix("app.")
                        if cand in known:
                            edges.add(cand)
        edges.discard(name)
        graph[name] = edges
    return graph


def _sccs(graph: dict[str, set[str]]) -> list[set[str]]:
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on: set[str] = set()
    out: list[set[str]] = []
    counter = 0
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 10_000))

    def strong(v: str) -> None:
        nonlocal counter
        index[v] = low[v] = counter
        counter += 1
        stack.append(v)
        on.add(v)
        for w in graph.get(v, ()):
            if w not in index:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp: set[str] = set()
            while True:
                w = stack.pop()
                on.discard(w)
                comp.add(w)
                if w == v:
                    break
            out.append(comp)

    for v in sorted(graph):
        if v not in index:
            strong(v)
    return out


def test_nothing_imports_main() -> None:
    graph = _graph()
    assert "main" in graph, "app/main.py not found"
    offenders = sorted(m for m, edges in graph.items() if "main" in edges)
    assert not offenders, (
        f"{offenders} import app.main (top-level or inside a function). "
        "main is the route layer and imports everything; a module that "
        "needs something from it has found a seam — move that thing to a "
        "leaf module (auth, macs, server_identity, readings, integrations, "
        "public_dashboard) and import it from there.")


def test_the_leaves_import_nothing_from_the_route_layer() -> None:
    graph = _graph()
    for leaf in LEAVES:
        assert leaf in graph, f"app/{leaf}.py not found"
        bad = sorted(graph[leaf] & set(NOT_FROM_A_LEAF))
        assert not bad, f"app/{leaf}.py imports {bad}; a leaf stays a leaf"


def test_no_import_cycle_runs_through_main() -> None:
    """Counting function-body imports. The db/ingest ring (held open by
    the pollers' and insights' late imports) is a separate, older
    structure and is not pinned here; the ring THROUGH main is the one
    that made every route split inherit a cycle."""
    graph = _graph()
    ring = next(c for c in _sccs(graph) if "main" in c)
    assert ring == {"main"}, (
        f"an import cycle runs through main: {sorted(ring)}")


def test_the_graph_sees_every_import_shape(tmp_path: Path) -> None:
    """The resolver must read each shape it claims to, or the three tests
    above pass vacuously on a module that imports main some other way."""
    known = {"main", "auth", "routers.public", "private.relay", "db"}
    cases = [
        # importer, is_package, level, module, names, expected
        ("mcp", False, 1, None, ["main"], {"main"}),
        ("mcp", False, 1, "main", ["require_token"], {"main"}),
        ("mcp", False, 0, "app.main", ["app"], {"main"}),
        ("mcp", False, 0, "app.main", ["require_token"], {"main"}),
        # The bare-package spellings (CodeRabbit, PR #152).
        ("mcp", False, 0, "app", ["main"], {"main"}),
        ("mcp", False, 0, "app", ["db", "nothing_here"], {"db"}),
        ("mcp", False, 0, "app.routers", ["public"], {"routers.public"}),
        ("mcp", False, 0, "apple", ["main"], set()),
        ("mcp", False, 0, "os", ["main"], set()),
        ("routers.public", False, 2, None, ["db", "main"], {"db", "main"}),
        ("routers.public", False, 2, "auth", ["require_token"], {"auth"}),
        ("routers.public", False, 1, "public", ["router"], {"routers.public"}),
        ("private.relay", False, 2, "db", ["connect"], {"db"}),
        ("private", True, 1, "relay", ["router"], {"private.relay"}),
        ("private", True, 2, None, ["main"], {"main"}),
    ]
    for importer, is_pkg, level, module, names, expected in cases:
        got = _resolve(importer, is_pkg, level, module, names, known)
        assert got == expected, (importer, level, module, names, got)
