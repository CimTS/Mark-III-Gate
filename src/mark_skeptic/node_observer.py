"""Node.js test runner observer: 'node --test' with the TAP v13 reporter, parsed strictly.

Only a well-formed TAP v13 stream whose summary counters agree with the test points and whose
exit status agrees with the failures is credited. Case identity includes suite and skip status.
A failing leaf is an "assertion" only when Node reports an assertion failure (AssertionError or
ERR_ASSERTION). A failing leaf whose file could not be loaded or compiled (exitCode recorded),
or that failed with a syntax, module or reference error, is never credited. Any other completed
test failure is "callfail": mutant runs may count it as a kill, red-first never does.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
from pathlib import Path

from mark_skeptic.evidence import CaseRun
from mark_skeptic.proc import run

_LIMIT = 4 * 1024 * 1024
NODE_TEST_SUFFIXES = (".test.mjs", ".test.js", ".test.cjs")
_POINT = re.compile(r"^(?P<indent> *)(?P<ok>not ok|ok) (?P<num>\d+)(?: - ?(?P<desc>.*?))?\s*$")
_DIRECTIVE = re.compile(r"\s+#\s*(?P<dir>SKIP|TODO)\b.*$", re.IGNORECASE)
_PLAN = re.compile(r"^(?P<indent> *)1\.\.(?P<n>\d+)\s*$")
_SUMMARY = re.compile(r"^# (?P<key>tests|suites|pass|fail|cancelled|skipped|todo) (?P<n>\d+)\s*$")
_FIELD = re.compile(r"^(?P<indent> *)(?P<key>[A-Za-z_][A-Za-z0-9_]*): ?(?P<val>.*)$")
_LOAD_ERRORS = re.compile(r"^(SyntaxError|ReferenceError)$|MODULE_NOT_FOUND|Cannot find (module|package)"
                          r"|^ERR_(REQUIRE_ESM|UNKNOWN_FILE_EXTENSION|INVALID_MODULE|UNSUPPORTED_DIR_IMPORT"
                          r"|PACKAGE_PATH_NOT_EXPORTED)")


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


class _Point:
    def __init__(self, indent, ok, num, desc, directive):
        self.indent, self.ok, self.num, self.desc, self.directive = indent, ok, num, desc, directive
        self.fields: dict[str, str] = {}
        self.parent: _Point | None = None


def parse_tap(text: str):
    """Return (points, summary) for a strict TAP v13 stream, or None when malformed."""
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if start is None or lines[start].strip() != "TAP version 13":
        return None
    points: list[_Point] = []
    summary: dict[str, int] = {}
    plans: dict[int, int] = {}
    groups: dict[int, list[_Point]] = {0: []}
    i = start + 1
    while i < len(lines):
        line = lines[i].rstrip("\r")
        i += 1
        if not line.strip():
            continue
        if line.lstrip().startswith("#"):  # nested subtests indent their comments
            m = _SUMMARY.match(line)
            if m:
                if m["key"] in summary:
                    return None
                summary[m["key"]] = int(m["n"])
            continue
        m = _PLAN.match(line)
        if m:
            indent = len(m["indent"])
            if indent in plans or indent < next(reversed(groups)):
                return None
            groups.setdefault(indent, [])
            plans[indent] = int(m["n"])
            continue
        m = _POINT.match(line)
        if not m:
            return None
        desc = m["desc"] or ""
        directive = ""
        d = _DIRECTIVE.search(desc)
        if d:
            directive = d["dir"].upper()
            desc = desc[: d.start()]
        point = _Point(len(m["indent"]), m["ok"] == "ok", int(m["num"]), desc.strip(), directive)
        # Node emits a group's children and plan BEFORE the parent point.
        # Closing that group frees its indentation for the next sibling suite.
        depth = next(reversed(groups))
        if depth > point.indent:
            children = groups.pop(depth)
            if plans.pop(depth, None) != len(children) or point.indent < next(reversed(groups)):
                return None
            for child in children:
                child.parent = point
        siblings = groups.setdefault(point.indent, [])
        if len(siblings) + 1 != point.num:
            return None
        siblings.append(point)
        points.append(point)
        j = i
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and lines[j].strip() == "---":
            yaml_indent = len(lines[j]) - len(lines[j].lstrip(" "))
            if yaml_indent <= point.indent:
                return None
            j += 1
            key = None
            while j < len(lines) and not (
                lines[j].strip() == "..."
                and len(lines[j]) - len(lines[j].lstrip(" ")) == yaml_indent
            ):
                f = _FIELD.match(lines[j])
                if f and len(f["indent"]) > point.indent:
                    key = f["key"]
                    point.fields[key] = _unquote(f["val"])
                elif key is not None:
                    point.fields[key] += "\n" + lines[j].strip()
                j += 1
            if j >= len(lines):
                return None
            i = j + 1
    if not points or len(groups) != 1 or plans.get(0) != len(groups[0]):
        return None
    if any(k not in summary for k in ("tests", "pass", "fail", "cancelled", "skipped", "todo")):
        return None
    return points, summary


def _leaves(points):
    # A test that contains subtests is itself counted by Node, unlike a suite.
    return [p for p in points if p.fields.get("type") != "suite"]


def _case_ids(points: list[_Point]) -> dict[_Point, str]:
    ids: dict[_Point, str] = {}
    occurrences: dict[tuple[str, str], int] = {}
    for p in reversed(points):  # Parents precede children in reverse TAP order.
        parent = ids[p.parent] if p.parent is not None else ""
        key = (parent, p.desc)
        occurrences[key] = occurrences.get(key, 0) + 1
        # SKIP/TODO must not match a test that actually ran on the other tree.
        identity = f"{parent}\0{p.desc}\0{occurrences[key]}\0{p.directive}"
        ids[p] = hashlib.sha256(identity.encode()).hexdigest()
    return ids


def classify_tap(rc: int, text: str) -> CaseRun:
    invalid = CaseRun(rc, text)
    if rc not in (0, 1) or not text or len(text) > _LIMIT:
        return invalid
    parsed = parse_tap(text)
    if parsed is None:
        return invalid
    points, summary = parsed
    passed = failed = skipped = todo = 0
    failures: set[str] = set()
    tests = _leaves(points)
    if summary["tests"] != len(tests) or ("suites" in summary and summary["suites"] != len(points) - len(tests)):
        return invalid
    ids = _case_ids(points)
    cases = {ids[p] for p in tests}
    for p in tests:
        if p.directive == "SKIP":
            skipped += 1
            continue
        if p.directive == "TODO":
            todo += 1
            continue
        if p.ok:
            passed += 1
            continue
        failed += 1
        name = p.fields.get("name", "")
        code = p.fields.get("code", "")
        ftype = p.fields.get("failureType", "")
        if "exitCode" in p.fields or "signal" in p.fields:
            failures.add("load")
        elif name == "AssertionError" or code == "ERR_ASSERTION":
            failures.add("assertion")
        elif _LOAD_ERRORS.search(name) or _LOAD_ERRORS.search(code) or _LOAD_ERRORS.search(p.fields.get("error", "")):
            failures.add("load")
        elif ftype in ("testCodeFailure", "") and (name or code):
            failures.add("callfail")
        else:
            failures.add("load")
    if (passed, failed, skipped, todo) != (summary["pass"], summary["fail"], summary["skipped"], summary["todo"]):
        return invalid
    if summary["cancelled"] or (passed == 0 and failed == 0):
        return invalid  # only skips/todos ran: no credit
    if rc != int(failed > 0):
        return invalid
    if not failures:
        return CaseRun(rc, text, "pass", frozenset(cases))
    if "load" in failures:
        return CaseRun(rc, text, "incomplete", frozenset(cases))
    return CaseRun(rc, text, "assertion" if "assertion" in failures else "callfail", frozenset(cases))


def split_node_cmd(test_cmd: str) -> list[str] | None:
    """argv for one shell-free node invocation, or None when it is not node or uses shell syntax.

    The argv is executed without a shell, so an unquoted shell operator would be passed to node
    as a literal argument (and a file named after it could even run as a test). Such commands
    are rejected here instead.
    """
    chain = split_shell_chain(test_cmd)
    if chain is None or len(chain) != 1:
        return None
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return None
    if not args or Path(args[0]).name not in ("node", "nodejs"):
        return None
    return args


# Characters that separate commands or pipe when unquoted: ';' '&' '|' and newlines.
_SHELL_SEPARATOR_CHARS = frozenset(";&|\n")


def split_shell_chain(cmd: str) -> list[str] | None:
    """Segments of a command joined only by unquoted '&&', or None for any other list or pipe.

    Quoting and backslash escapes are honoured, so an operator inside quotes (for example a
    --test-name-pattern regex) is an ordinary argument. Redirections, parentheses, expansions
    and globs are left alone: without a shell they are ordinary argument characters.
    """
    segments: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            buf.append(ch)
        elif ch == "\\" and i + 1 < n:
            buf.append(cmd[i:i + 2])
            i += 1
        elif quote == '"':
            if ch == '"':
                quote = ""
            buf.append(ch)
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif cmd.startswith("&&", i):
            segments.append("".join(buf))
            buf = []
            i += 1
        elif ch in _SHELL_SEPARATOR_CHARS:
            return None
        else:
            buf.append(ch)
        i += 1
    if quote:
        return None
    segments.append("".join(buf))
    segments = [seg.strip() for seg in segments]
    if not all(segments):
        return None
    return segments


def with_tap(args: list[str]) -> list[str]:
    if any(a == "--test-reporter" or a.startswith("--test-reporter=") for a in args):
        return list(args)
    rest = args[1:]
    if "--test" not in rest:
        rest = ["--test", *rest]
    return [args[0], "--test-reporter=tap", *rest]


def observe(work, test_cmd, timeout, env=None, *, changed=()):
    args = split_node_cmd(test_cmd)
    if args is None:
        return CaseRun(127, "", "unsupported")
    merged = {**(os.environ if env is None else env), "NODE_DISABLE_COLORS": "1"}
    proc = run(with_tap(args), cwd=work, timeout=timeout, env=merged)
    return classify_tap(proc.rc, proc.out)
