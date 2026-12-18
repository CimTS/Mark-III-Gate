"""Node.js test runner observer: 'node --test' with the TAP v13 reporter, parsed strictly.

Only a well-formed TAP v13 stream whose summary counters agree with the test points and whose
exit status agrees with the failures is credited. Leaf tests (not suites) form the case set.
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
        self.children = 0


def parse_tap(text: str):
    """Return (points, summary) for a strict TAP v13 stream, or None when malformed."""
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if start is None or lines[start].strip() != "TAP version 13":
        return None
    points: list[_Point] = []
    summary: dict[str, int] = {}
    plans: dict[int, int] = {}
    counters: dict[int, int] = {}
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
            if indent in plans:
                return None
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
        counters[point.indent] = counters.get(point.indent, 0) + 1
        if counters[point.indent] != point.num:
            return None
        points.append(point)
        j = i
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and lines[j].strip() == "---":
            if len(lines[j]) - len(lines[j].lstrip(" ")) <= point.indent:
                return None
            j += 1
            key = None
            while j < len(lines) and lines[j].strip() != "...":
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
    if 0 not in plans or not points:
        return None
    if len([p for p in points if p.indent == 0]) != plans[0]:
        return None
    if any(k not in summary for k in ("tests", "pass", "fail", "cancelled", "skipped", "todo")):
        return None
    return points, summary


def _leaves(points):
    stack: list[_Point] = []
    for p in points:
        while stack and stack[-1].indent >= p.indent:
            stack.pop()
        for parent in stack:
            parent.children += 1
        stack.append(p)
    return [p for p in points if not (p.fields.get("type") == "suite" or p.children > 0)]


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
    cases: set[str] = set()
    occurrences: dict[str, int] = {}
    for p in _leaves(points):
        # Passing tests carry no location, so identify a case by its name only.
        base = p.desc
        occurrences[base] = occurrences.get(base, 0) + 1
        cases.add(hashlib.sha256(f"{base}#{occurrences[base]}".encode()).hexdigest())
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
    try:
        args = shlex.split(test_cmd)
    except ValueError:
        return None
    if not args or Path(args[0]).name not in ("node", "nodejs"):
        return None
    return args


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
