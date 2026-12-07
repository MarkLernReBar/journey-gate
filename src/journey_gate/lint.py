"""The verdict lint: a journey must assert on something it read back.

A green journey is evidence only when its assertion could have failed, so this AST
lint rejects, in every journey module:

* ``journey_gate.lint.constant_assert``  an ``assert`` whose test is a constant
  (``assert True``, ``assert 1``, ``assert "ok"``, ``assert (x, y)`` where a non-empty
  tuple is always true) or compares a value with itself;
* ``journey_gate.lint.no_readback_assert``  a journey test (``test_*``) with no
  assertion over a value read back through :func:`journey_gate.poll.eventually` or
  :func:`journey_gate.poll.read_back`, directly, through a module-level helper that
  returns such a value, or by calling a helper that asserts on one;
* ``journey_gate.lint.default_connection``  direct use of ``django.db.connection``
  (the ``default`` alias) in a multi-tenant journey module instead of the tenant
  connection router.

A value counts as read back when it is the result of a read-back call, or is derived
from one by assignment (``row = eventually(...)``, ``status = row["status"]``).

    python -m journey_gate.lint [paths...]     # exits 1 and prints one line per finding
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

READBACK_CALLS = frozenset({"eventually", "read_back"})
DEFAULT_ROOT = Path("tests")

#: Directories under tests/ that are not journey packs (for example verified-fake contracts).
NOT_PACKS = frozenset({"contract"})

#: Default pack groups under tests/ when discovering journey modules automatically.
DEFAULT_GROUPS = frozenset({"journeys", "outbound", "workflows"})


@dataclass(frozen=True)
class Finding:
    code: str
    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.code}: {self.message}"


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    return ""


def _is_constant_truthy(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True  # assert 0 / assert "" are no better than assert True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
        return True  # a literal container's truth does not depend on the product
    if isinstance(node, ast.Compare) and len(node.comparators) == 1:
        left, right = node.left, node.comparators[0]
        if isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
            return True
        if ast.dump(left) == ast.dump(right):
            return True  # assert x == x
    if isinstance(node, ast.BoolOp):
        return all(_is_constant_truthy(value) for value in node.values)
    return False


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _has_readback_call(node: ast.AST, helpers: set[str], readback_calls: frozenset[str]) -> bool:
    for sub in ast.walk(node):
        name = _call_name(sub)
        if name in readback_calls or name in helpers:
            return True
    return False


def _target_names(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _tainted_names(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    producers: set[str],
    readback_calls: frozenset[str],
) -> set[str]:
    """Names in ``func`` bound to a read-back value, directly or by derivation."""
    tainted: set[str] = set()
    # Two forward passes cover straight-line code and names bound inside loops.
    for _ in range(2):
        for node in ast.walk(func):
            value = None
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                value, targets = node.value, list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
                value, targets = node.value, [node.target]
            elif isinstance(node, (ast.For, ast.comprehension)):
                value, targets = node.iter, [node.target]
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                value, targets = node.context_expr, [node.optional_vars]
            if value is None:
                continue
            if _has_readback_call(value, producers, readback_calls) or (_names(value) & tainted):
                for target in targets:
                    tainted |= _target_names(target)
    return tainted


def _returns_readback(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    producers: set[str],
    readback_calls: frozenset[str],
) -> bool:
    """Whether ``func`` returns a read-back value (so a caller's result is a read-back)."""
    tainted = _tainted_names(func, producers, readback_calls)
    return any(
        isinstance(node, ast.Return)
        and node.value is not None
        and (_has_readback_call(node.value, producers, readback_calls) or (_names(node.value) & tainted))
        for node in ast.walk(func)
    )


def _asserts_on_readback(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    readback_helpers: set[str],
    producers: set[str] | frozenset[str] = frozenset(),
    readback_calls: frozenset[str] = READBACK_CALLS,
) -> bool:
    """Whether some assert in ``func`` tests a read-back value (or calls a helper that does)."""
    producer_set = set(producers)
    tainted = _tainted_names(func, producer_set, readback_calls)
    for node in ast.walk(func):
        if isinstance(node, ast.Assert):
            if _is_constant_truthy(node.test):
                continue
            if _has_readback_call(node.test, producer_set, readback_calls) or (_names(node.test) & tainted):
                return True
        if isinstance(node, ast.Call) and _call_name(node) in readback_helpers:
            return True
    return False


def _constant_asserts(tree: ast.AST, path: str) -> list[Finding]:
    return [
        Finding(
            "journey_gate.lint.constant_assert",
            path,
            node.lineno,
            "assertion over a constant cannot fail; assert on a value read back through a door",
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Assert) and _is_constant_truthy(node.test)
    ]


def _default_connection_uses(tree: ast.AST, path: str) -> list[Finding]:
    message = "reads on the default database alias; use connections[tenant_db_alias]"
    found: list[Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "django.db":
            if any(alias.name == "connection" for alias in node.names):
                found.append(Finding("journey_gate.lint.default_connection", path, node.lineno, message))
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "connection"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "db"
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "django"
        ):
            found.append(Finding("journey_gate.lint.default_connection", path, node.lineno, message))
    return found


def lint_source(
    source: str,
    path: str = "<string>",
    *,
    readback_calls: frozenset[str] = READBACK_CALLS,
    check_default_connection: bool = True,
) -> list[Finding]:
    tree = ast.parse(source, filename=path)
    findings = _constant_asserts(tree, path)
    if check_default_connection:
        findings.extend(_default_connection_uses(tree, path))
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = [
        n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    for cls in classes:
        functions.extend(n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    helpers = [f for f in functions if not f.name.startswith("test_")]
    # A helper that returns a read-back value taints its caller; a helper that asserts
    # on one satisfies its caller. Iterate both sets to a fixpoint.
    producers: set[str] = set()
    readback_helpers: set[str] = set()
    changed = True
    while changed:
        changed = False
        for helper in helpers:
            if helper.name not in producers and _returns_readback(helper, producers, readback_calls):
                producers.add(helper.name)
                changed = True
            if helper.name not in readback_helpers and _asserts_on_readback(
                helper, readback_helpers, producers, readback_calls
            ):
                readback_helpers.add(helper.name)
                changed = True
    for func in functions:
        if not func.name.startswith("test_"):
            continue
        if not _asserts_on_readback(func, readback_helpers, producers, readback_calls):
            findings.append(
                Finding(
                    "journey_gate.lint.no_readback_assert",
                    path,
                    func.lineno,
                    f"{func.name} asserts on nothing read back through eventually()/read_back()",
                )
            )
    return findings


def journey_modules(
    root: Path = DEFAULT_ROOT,
    *,
    groups: frozenset[str] | set[str] | None = None,
    not_packs: frozenset[str] = NOT_PACKS,
) -> list[Path]:
    """Journey modules: test files in a pack directory, ``<root>/<group>/<pack>/test_*.py``."""
    allowed_groups = DEFAULT_GROUPS if groups is None else frozenset(groups)
    return sorted(
        p
        for p in Path(root).glob("*/*/test_*.py")
        if p.is_file() and p.parents[1].name in allowed_groups and p.parent.name not in not_packs
    )


def lint_paths(
    paths: Iterable[Path],
    *,
    readback_calls: frozenset[str] = READBACK_CALLS,
    check_default_connection: bool = True,
) -> list[Finding]:
    findings: list[Finding] = []
    for path in paths:
        findings.extend(
            lint_source(
                path.read_text(encoding="utf-8"),
                str(path),
                readback_calls=readback_calls,
                check_default_connection=check_default_connection,
            )
        )
    return findings


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    paths = [Path(a) for a in args] if args else journey_modules()
    findings = lint_paths(paths)
    for finding in findings:
        print(finding)
    print(f"journey_gate.lint: {len(paths)} module(s), {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
