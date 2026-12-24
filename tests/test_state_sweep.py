"""Every process-global in app/ is reset by its own module's `_reset_for_tests()`.

The suite runs `asyncio.run()` per test against a fresh database, so any
module-level cache, lock, job table or counter that survives a test leaks
into the next one. For years conftest.py reset them by hand, module by
module, attribute by attribute: the block grew from 158 to 190 lines in the
3.5 weeks between 2.6.1 and 2.8.1, and every entry was added AFTER a test
leaked (2.9 architecture review, tests A4). `tests/test_env_sweep.py` had
already killed the same hand-list pattern for env vars; this is its twin
for module state.

The rule, enforced here by reading the source (no import side effects):
a module-level name is STATE when it is bound to an empty container
(`{}`, `[]`, `set()`, `dict()`, `defaultdict(...)`, `deque()` ...), when
it is annotated as a loop-bound object (`asyncio.Lock | None`, `Task`,
`Event`, `Semaphore`), or when any function in the module declares it
`global` (a rebound scalar is a counter or a flag). A module with state
must define `_reset_for_tests()` and that function must name every state
variable (assign it, or call `.clear()` on it). conftest's `temp_env`
fixture then calls every imported module's `_reset_for_tests()` in one
loop, so a new cache is isolated the moment it exists.

`tests/state_sweep_allowlist.txt` holds the reasoned exceptions, one
`module:name  # reason` per line: a container that is filled once at
import and only read, a registry that must survive, a per-process guard
that is correct to keep. An entry is a decision, not a convenience.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
ALLOWLIST = Path(__file__).with_name("state_sweep_allowlist.txt")

RESET_NAME = "_reset_for_tests"
_EMPTY_CALLS = {"set", "dict", "list", "deque", "defaultdict", "OrderedDict",
                "Counter", "WeakValueDictionary", "WeakKeyDictionary"}
_LOOP_BOUND = ("Lock", "Task", "Event", "Semaphore", "Condition", "Queue",
               "Future")


def _is_empty_container(node: ast.expr) -> bool:
    if isinstance(node, ast.Dict) and not node.keys:
        return True
    if isinstance(node, (ast.List, ast.Set)) and not node.elts:
        return True
    if isinstance(node, ast.Call):
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else (
            fn.attr if isinstance(fn, ast.Attribute) else "")
        # defaultdict(list) is empty state; dict(a=1) is a table.
        return name in _EMPTY_CALLS and not (name == "dict" and node.keywords)
    return False


def _is_loop_bound(annotation: ast.expr | None) -> bool:
    if annotation is None:
        return False
    text = ast.unparse(annotation)
    return any(tok in text for tok in _LOOP_BOUND)


_MUTATORS = {"clear", "update", "pop", "popitem", "setdefault", "append",
             "extend", "insert", "remove", "discard", "add", "appendleft"}


def _mutated_in_place(tree: ast.Module, names: set[str]) -> set[str]:
    """Module-level names a function body mutates in place: `NAME[k] = v`,
    `del NAME[k]`, `NAME.clear()` and the other mutators. A NON-empty
    literal (`JOB = {"state": "idle"}`) is a table until something writes
    to it; then it is state the same as an empty one (CodeRabbit, PR #149)."""
    hit: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in names:
                        hit.add(t.value.id)
            elif isinstance(node, ast.Delete):
                for t in node.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in names:
                        hit.add(t.value.id)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in _MUTATORS and isinstance(node.func.value, ast.Name)
                  and node.func.value.id in names):
                hit.add(node.func.value.id)
    return hit


def module_state(tree: ast.Module) -> set[str]:
    """Names this module holds as process-global state."""
    state: set[str] = set()
    literals: set[str] = set()
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        annotation: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value, annotation = [node.target], node.value, node.annotation
        else:
            continue
        for t in targets:
            if not isinstance(t, ast.Name):
                continue
            if value is not None and _is_empty_container(value):
                state.add(t.id)
            elif _is_loop_bound(annotation):
                state.add(t.id)
            elif isinstance(value, (ast.Dict, ast.List, ast.Set)):
                literals.add(t.id)
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            state.update(node.names)
    state |= _mutated_in_place(tree, literals)
    return state


def reset_covers(tree: ast.Module) -> set[str] | None:
    """Names the module's `_reset_for_tests` touches, or None if absent.
    An alias (`_reset_for_tests = reset_state`) follows the aliased def."""
    fns = {n.name: n for n in tree.body
           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    target = fns.get(RESET_NAME)
    if target is None:
        for n in tree.body:
            if (isinstance(n, ast.Assign) and len(n.targets) == 1
                    and isinstance(n.targets[0], ast.Name)
                    and n.targets[0].id == RESET_NAME
                    and isinstance(n.value, ast.Name)):
                target = fns.get(n.value.id)
    if target is None:
        return None
    names: set[str] = set()
    for node in ast.walk(target):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Global):
            names.update(node.names)
    # A reset that delegates (`_other_reset()`) counts what the callee touches.
    for node in ast.walk(target):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in fns and node.func.id != target.name):
            for sub in ast.walk(fns[node.func.id]):
                if isinstance(sub, ast.Name):
                    names.add(sub.id)
                elif isinstance(sub, ast.Global):
                    names.update(sub.names)
    return names


def load_allowlist() -> dict[str, set[str]]:
    allowed: dict[str, set[str]] = {}
    if not ALLOWLIST.exists():
        return allowed
    for raw in ALLOWLIST.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        assert ":" in line and "#" in raw, f"allowlist entry needs module:name  # reason: {raw!r}"
        mod, name = line.split(":", 1)
        allowed.setdefault(mod.strip(), set()).add(name.strip())
    return allowed


def _module_files() -> list[Path]:
    """Every module under app/: the flat package, app/private/ (2.9, not
    mirrored) and app/routers/ (2.9). Recursive on purpose, so a new
    package is swept the day it appears; app/static/ holds no Python."""
    return sorted(p for p in APP.rglob("*.py") if p.name != "__init__.py")


def _module_name(path: Path) -> str:
    """'main', 'private.relay', 'routers.public': the allowlist's key and
    the name RELOAD_MODULES uses less its 'app.' prefix."""
    return ".".join(path.relative_to(APP).with_suffix("").parts)


def sweep() -> list[str]:
    allowed = load_allowlist()
    problems: list[str] = []
    seen_allow: dict[str, set[str]] = {}
    for path in _module_files():
        mod = _module_name(path)
        tree = ast.parse(path.read_text(), filename=str(path))
        state = module_state(tree) - allowed.get(mod, set())
        seen_allow[mod] = module_state(tree) & allowed.get(mod, set())
        if not state:
            continue
        covered = reset_covers(tree)
        if covered is None:
            problems.append(f"{mod}: holds state {sorted(state)} and has no {RESET_NAME}()")
            continue
        missing = sorted(state - covered)
        if missing:
            problems.append(f"{mod}: {RESET_NAME}() does not touch {missing}")
    # An allowlist entry that no longer names state is stale: delete it.
    for mod, names in allowed.items():
        stale = names - seen_allow.get(mod, set())
        if stale:
            problems.append(f"allowlist: {mod}:{sorted(stale)} no longer module state")
    return problems


def test_every_process_global_has_a_reset() -> None:
    problems = sweep()
    assert not problems, "\n".join(problems)


def test_the_sweep_sees_each_shape(tmp_path: Path) -> None:
    """The rule must bite on every shape it claims to catch, or it is a
    list of names in a different hat."""
    src = (
        "import asyncio\n"
        "from collections import defaultdict\n"
        "_CACHE: dict[str, int] = {}\n"
        "_SEEN = set()\n"
        "_BY_MAC = defaultdict(list)\n"
        "_LOCK: asyncio.Lock | None = None\n"
        "_SEQ = 0\n"
        "_TABLE = {'a': 1}\n"            # a constant table, not state
        "_NAMES = ('x', 'y')\n"           # a constant, not state
        "JOB = {'state': 'idle'}\n"       # a table until a function writes it
        "def bump():\n"
        "    global _SEQ\n"
        "    _SEQ += 1\n"
        "    JOB['state'] = 'running'\n"
    )
    tree = ast.parse(src)
    assert module_state(tree) == {"_CACHE", "_SEEN", "_BY_MAC", "_LOCK", "_SEQ", "JOB"}
    assert reset_covers(tree) is None
    reset = (
        "def _reset_for_tests():\n"
        "    global _LOCK, _SEQ\n"
        "    _CACHE.clear(); _SEEN.clear()\n"
        "    _LOCK = None; _SEQ = 0\n"
        "    JOB.clear(); JOB['state'] = 'idle'\n"
    )
    tree2 = ast.parse(src + reset)
    assert module_state(tree2) - reset_covers(tree2) == {"_BY_MAC"}
    alias = "def reset_state():\n    _CACHE.clear()\n_reset_for_tests = reset_state\n"
    assert reset_covers(ast.parse(src + alias)) >= {"_CACHE"}


def test_every_module_binding_settings_at_import_is_reloaded() -> None:
    """`from .config import settings` at module top binds the FIRST test's
    Settings object forever unless the `client` fixture reloads the module
    — the stale-object trap conftest records four times (apns, relay,
    maintenance, wu_upload: each found when a test ran against a deleted
    tmpdir or a stale token). A module that reads `config.settings` at call
    time needs no reload and should not be listed."""
    from tests.conftest import RELOAD_MODULES
    binders = {_module_name(p) for p in _module_files()
               if not _module_name(p).startswith("private.")
               and re.search(r"^from \.{1,2}config import .*\bsettings\b",
                             p.read_text(), re.M)}
    # app/private/'s modules are reloaded by discovery (conftest), not by
    # name, so they are not listed and not checked here. A router
    # (app/routers/) is checked: one that bound settings would need a
    # reload too, and a reload would re-register its routes on a new
    # APIRouter, so a router reads config.settings at call time instead.
    reloaded = {m.removeprefix("app.") for m in RELOAD_MODULES}
    missing = sorted(binders - reloaded)
    assert not missing, (
        f"{missing} bind `settings` at import and are not in conftest's "
        "RELOAD_MODULES: either list them (leaves first) or read "
        "`config.settings` at call time instead")


if __name__ == "__main__":
    for p in sweep():
        print(p)
