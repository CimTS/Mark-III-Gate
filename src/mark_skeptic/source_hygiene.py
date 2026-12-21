"""Look for assertions on changed source text before running any candidate code."""
from __future__ import annotations

import ast
import posixpath
from enum import Enum, auto
from pathlib import Path, PurePosixPath

from mark_skeptic import cpp_hygiene, js_hygiene, scope

_JS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
_CPP = (".cpp", ".cc", ".cxx", ".c", ".h", ".hpp")
_CPP_PROD = (*_CPP, ".inl")
_STATIC = {"setup.py", "sw.js", "service-worker.js"}
_AUDITS = {"static_audit", "repo_hygiene", "packaging", "manifest", "schema", "service_worker"}


def _regular(work: Path, path: str) -> bool:
    rel = PurePosixPath(path)
    if rel.is_absolute() or ".." in rel.parts:
        return False
    current = work
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False
    return current.is_file()


def check(work: Path, changed: tuple[str, ...], *, test_globs: tuple[str, ...] = ()) -> tuple[str, ...]:
    tests, production = [], set()
    for path in changed:
        if not path.endswith((".py", *_JS, *_CPP_PROD)) or not _regular(work, path):
            continue
        if scope.is_test_file(path, multilang=True, test_globs=test_globs):
            tests.append(path)
        else:
            rel = PurePosixPath(path)
            if rel.name not in _STATIC and not {"fixtures", "__fixtures__"}.intersection(rel.parts[:-1]):
                production.add(path)
    if not production:
        return ()

    javascript = {p for p in production if p.endswith(_JS)}
    cpp_prod = {p for p in production if p.endswith(_CPP_PROD)}
    findings = []
    for test in sorted(tests):
        stem = PurePosixPath(test).stem.removeprefix("test_").removesuffix("_test")
        audit = stem.removesuffix(".test").removesuffix(".spec").replace("-", "_") in _AUDITS
        if test.endswith(".py"):
            lines = _python_lines((work / test).read_bytes(), test, production, audit)
        elif test.endswith(_JS) and javascript and not audit:
            text = (work / test).read_text(encoding="utf-8", errors="replace")
            lines = js_hygiene.assertion_lines(text, test, javascript)
        elif test.endswith(_CPP) and cpp_prod and not audit:
            text = (work / test).read_text(encoding="utf-8", errors="replace")
            lines = cpp_hygiene.source_read_lines(text, test, cpp_prod)
        else:
            continue
        findings.extend(f"test hygiene: source-inspection assertion in {test}:{n}" for n in sorted(set(lines)))
    return tuple(findings)


class _Origin(Enum):
    MODULE_FILE = auto()
    SOURCE = auto()
    MATCH = auto()


def _literal(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))


class _Assertions(ast.NodeVisitor):
    """Resolve simple bindings in source order, without following calls into candidate code."""

    def __init__(self, test: str, production: set[str], audit: bool):
        self.paths = set() if audit else production
        self.modules: set[str] = set()
        self.packages: set[str] = set()
        self.module_paths = {}
        for path in production:
            if path.endswith(".py"):
                module = path[:-3].removesuffix("/__init__").replace("/", ".")
                self.module_paths[path] = module
                # A package initializer changing doesn't mean every submodule changed.
                names = self.packages if path.endswith("/__init__.py") else self.modules
                names.update((module, module.removeprefix("src.")))
        self.bindings: dict[str, str | PurePosixPath | _Origin | None] = {"__file__": PurePosixPath(test)}
        self.lines: set[int] = set()

    def visit_Import(self, node):
        for item in node.names:
            first = item.name.partition(".")[0]
            self.bindings[item.asname or first] = item.name if item.asname else first

    def visit_ImportFrom(self, node):
        for item in node.names:
            self.bindings[item.asname or item.name] = f"{node.module}.{item.name}" if node.module else item.name

    def visit_Assign(self, node):
        value = self._value(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.bindings[target.id] = value

    def visit_AnnAssign(self, node):
        if isinstance(node.target, ast.Name) and node.value:
            self.bindings[node.target.id] = self._value(node.value)

    def visit_withitem(self, node):
        if isinstance(node.optional_vars, ast.Name):
            self.bindings[node.optional_vars.id] = self._value(node.context_expr)

    def visit_ClassDef(self, node):
        outer = self.bindings
        self.bindings = outer.copy()
        for statement in node.body:
            self.visit(statement)
        self.bindings = outer

    def visit_FunctionDef(self, node):
        outer = self.bindings
        self.bindings = outer.copy()
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            self.bindings[arg.arg] = None
        for statement in node.body:
            self.visit(statement)
        self.bindings = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def _module(self, value) -> bool:
        if not isinstance(value, str):
            return False
        if value in self.packages:
            return True
        return any(value == m or value.startswith(m + ".") for m in self.modules)

    def _target(self, value) -> bool:
        return value is _Origin.MODULE_FILE or (
            isinstance(value, PurePosixPath) and posixpath.normpath(value) in self.paths
        )

    def _value(self, node):
        if isinstance(node, ast.Name):
            return self.bindings.get(node.id, node.id)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return PurePosixPath(node.value)
        if isinstance(node, ast.Attribute):
            obj = self._value(node.value)
            if node.attr == "__file__" and self._module(obj):
                return _Origin.MODULE_FILE
            if node.attr == "parent" and isinstance(obj, PurePosixPath):
                return obj.parent
            if isinstance(obj, str):
                return f"{obj}.{node.attr}"
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            obj = self._value(node.value.value)
            index = node.slice
            if (isinstance(obj, PurePosixPath) and isinstance(index, ast.Constant)
                    and isinstance(index.value, int) and 0 <= index.value < len(obj.parents)):
                return obj.parents[index.value]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = self._value(node.left), self._value(node.right)
            if isinstance(left, PurePosixPath) and isinstance(right, PurePosixPath):
                return left / right
        if isinstance(node, ast.Call):
            return self._call(node)
        return None

    def _call(self, node):
        if isinstance(node.func, ast.Attribute):
            obj = self._value(node.func.value)
            method = node.func.attr
            if method == "resolve":
                return obj
            if method in ("read_text", "open") and self._target(obj):
                return _Origin.SOURCE
            if method == "read" and obj is _Origin.SOURCE:
                return _Origin.SOURCE
            name = f"{obj}.{method}" if isinstance(obj, str) else None
        else:
            name = self._value(node.func)
        args = node.args
        first = self._value(args[0]) if args else None
        if name in ("Path", "pathlib.Path") and len(args) == 1:
            return first
        if name == "importlib.import_module" and args and _literal(args[0]):
            return args[0].value
        if name == "importlib.util.spec_from_file_location" and len(args) >= 2:
            path = self._value(args[1])
            if isinstance(path, PurePosixPath):
                return self.module_paths.get(posixpath.normpath(path))
        if name == "importlib.util.module_from_spec":
            return first
        if name == "inspect.getsource" and self._module(first):
            return _Origin.SOURCE
        if name == "inspect.getsourcefile" and self._module(first):
            return _Origin.MODULE_FILE
        if name in ("open", "builtins.open") and self._target(first):
            return _Origin.SOURCE
        if (name in ("re.search", "re.match", "re.fullmatch") and len(args) >= 2
                and _literal(args[0]) and self._value(args[1]) is _Origin.SOURCE):
            return _Origin.MATCH
        return None

    def visit_Assert(self, node):
        for expr in ast.walk(node.test):
            if (isinstance(expr, ast.Compare) and _literal(expr.left) and isinstance(expr.ops[0], (ast.In, ast.NotIn))
                    and self._value(expr.comparators[0]) is _Origin.SOURCE):
                self.lines.add(node.lineno)
            if isinstance(expr, (ast.Call, ast.Name)) and self._value(expr) is _Origin.MATCH:
                self.lines.add(node.lineno)

    def visit_Expr(self, node):
        call = node.value
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or len(call.args) < 2:
            return
        left, right = call.args[:2]
        if call.func.attr in ("assertIn", "assertNotIn") and _literal(left) and self._value(right) is _Origin.SOURCE:
            self.lines.add(node.lineno)
        if call.func.attr in ("assertRegex", "assertNotRegex") and _literal(right) and self._value(left) is _Origin.SOURCE:
            self.lines.add(node.lineno)


def _python_lines(data: bytes, test: str, production: set[str], audit: bool) -> set[int]:
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError):
        # Unparseable tests are handled by the test runner, not evidence of source assertions.
        return set()
    visitor = _Assertions(test, production, audit)
    visitor.visit(tree)
    return visitor.lines
