"""Deterministic assertion-falsification mutants for additive --test-only patches.

When a test-only patch modifies an already-passing test file or adds a brand-new test file
on a green base, restoring base still passes. Rather than blindly rubber-stamping the patch,
Mark III extracts strong, non-tautological assertions from the added lines of the diff,
falsifies them one at a time, and requires the test runner to report a verified behavioral
failure. Bare literals (assert True, 1 == 1), self-comparisons (x == x), trivial size checks
(len(x) >= 0), weak negative inequalities (x != "0000"), and unexecuted assertions all fail
closed as WEAK.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from mark_skeptic.proc import git
from mark_skeptic.scope import is_test_file

MAX_ADDITIVE_CANDIDATES = 4

_NON_EXECUTABLE_EXTS = frozenset({
    ".uid", ".meta", ".json", ".yaml", ".yml", ".toml", ".txt", ".md",
    ".cfg", ".ini", ".xml", ".csv", ".lock", ".snap",
})

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

_ASSERTION_LINE_RE = re.compile(
    r"(?:^|[;{:]\s*)(?:"
    r"assert(?:\s+(?!=)|\s*\()"
    r"|assert_(?:eq|ne|true|false|gt|ge|lt|le|that|in|not_in|is_none|is_not_none|equal|not_equal)\s*!?\("
    r"|assert\.[A-Za-z_]\w*\s*\("
    r"|self\.assert[A-Z]\w*\s*\("
    r"|assert[A-Z]\w*\s*\("
    r"|Assert\.[A-Z]\w*\s*\("
    r"|expect\s*\("
    r"|(?:EXPECT|ASSERT)_[A-Z0-9_]+\s*\("
    r"|(?:CHECK|REQUIRE)\s*\("
    r"|check\s*\("
    r")"
)

_DECL_PREFIX_RE = re.compile(r"^(?:def|async\s+def|func|function|class|const|let|var)\b")

_LITERAL_KEYWORDS = frozenset({
    "true", "false", "none", "null", "nil", "undefined",
})
_NUM_RE = re.compile(r"^(?:0[xXbBoO][0-9a-fA-F_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)$")
_SIZE_EXPR_RE = re.compile(r"(?:\blen\s*\(|\.(?:size|length|count)\b)", re.IGNORECASE)

_STRONG_CMP_FLIPS = (
    ("===", "!=="),
    ("==", "!="),
    ("<=", ">"),
    (">=", "<"),
    ("<", ">="),
    (">", "<="),
)
_WEAK_CMP_TOKENS = ("!==", "!=")

_TWO_ARG_HELPERS = (
    ("assert.deepStrictEqual", "assert.notDeepStrictEqual"),
    ("assert.strictEqual", "assert.notStrictEqual"),
    ("assert.deepEqual", "assert.notDeepEqual"),
    ("assert.equal", "assert.notEqual"),
    ("Assert.AreEqual", "Assert.AreNotEqual"),
    ("Assert.Equal", "Assert.NotEqual"),
    ("assertEqual", "assertNotEqual"),
    ("assert_equal", "assert_not_equal"),
    ("assert_eq", "assert_ne"),
    ("EXPECT_EQ", "EXPECT_NE"),
    ("ASSERT_EQ", "ASSERT_NE"),
    ("assertIn", "assertNotIn"),
)

_ONE_ARG_HELPERS = (
    ("assertIsNone", "assertIsNotNone"),
)

_BOOL_HELPERS = (
    ("Assert.IsTrue", "Assert.IsFalse"),
    ("Assert.IsFalse", "Assert.IsTrue"),
    ("Assert.True", "Assert.False"),
    ("Assert.False", "Assert.True"),
    ("assertTrue", "assertFalse"),
    ("assertFalse", "assertTrue"),
    ("assert_true", "assert_false"),
    ("assert_false", "assert_true"),
)

_EXPECT_CHAIN_RE = re.compile(r"\bexpect\s*\(")
_EXPECT_MATCHER_RE = re.compile(r"^\s*\.\s*(toBe|toEqual|toStrictEqual)\s*\(")
_QUOTES = ("'", '"', chr(96))


@dataclass(frozen=True)
class AdditiveMutant:
    path: str
    line_no: int
    old_line: str
    new_line: str
    kind: str


def _is_executable_test_path(path: str, *, test_globs: tuple[str, ...] = ()) -> bool:
    if Path(path).suffix.lower() in _NON_EXECUTABLE_EXTS:
        return False
    return is_test_file(path, multilang=True, test_globs=test_globs)


def _code_mask(line: str) -> list[bool]:
    """Return a per-character mask that is True for code outside strings and inline comments."""
    n = len(line)
    mask = [True] * n
    i = 0
    quote: str | None = None
    while i < n:
        ch = line[i]
        if quote is not None:
            mask[i] = False
            if ch == "\\" and i + 1 < n:
                mask[i + 1] = False
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in _QUOTES:
            quote = ch
            mask[i] = False
            i += 1
            continue
        if ch == "#" or (ch == "/" and i + 1 < n and line[i + 1] == "/"):
            for j in range(i, n):
                mask[j] = False
            break
        i += 1
    return mask


def _strip_comment(line: str) -> str:
    end = len(line)
    i = 0
    quote: str | None = None
    while i < len(line):
        ch = line[i]
        if quote is not None:
            if ch == "\\" and i + 1 < len(line):
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in _QUOTES:
            quote = ch
            i += 1
            continue
        if ch == "#" or (ch == "/" and i + 1 < len(line) and line[i + 1] == "/"):
            end = i
            break
        i += 1
    return line[:end].rstrip()


def _is_assertion_line(line: str) -> bool:
    stripped = _strip_comment(line).lstrip()
    if not stripped or _DECL_PREFIX_RE.match(stripped):
        return False
    m = _ASSERTION_LINE_RE.search(stripped)
    if not m:
        return False
    mask = _code_mask(stripped)
    return mask[m.end() - 1]


def _strip_outer_parens(expr: str) -> str:
    s = expr.strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        quote: str | None = None
        balanced = True
        idx = 0
        while idx < len(s):
            ch = s[idx]
            if quote is not None:
                if ch == "\\" and idx + 1 < len(s):
                    idx += 2
                    continue
                if ch == quote:
                    quote = None
                idx += 1
                continue
            if ch in _QUOTES:
                quote = ch
                idx += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    balanced = False
                    break
            idx += 1
        if not balanced or depth != 0:
            break
        s = s[1:-1].strip()
    return s


def _is_single_string_literal(s: str) -> bool:
    body = s
    if len(body) >= 3 and body[0] in "rRbBuU" and body[1] in ("'", '"'):
        body = body[1:]
    if len(body) < 2 or body[0] not in _QUOTES or body[-1] != body[0]:
        return False
    q = body[0]
    i = 1
    while i < len(body) - 1:
        if body[i] == "\\":
            i += 2
            continue
        if body[i] == q:
            return False
        i += 1
    return i == len(body) - 1


def _is_literal_expr(expr: str) -> bool:
    s = _strip_outer_parens(expr)
    if not s:
        return True
    while True:
        if s.startswith(("not ", "not(")):
            s = _strip_outer_parens(s[3:])
            continue
        if s and s[0] in ("!", "+", "-", "~"):
            s = _strip_outer_parens(s[1:])
            continue
        break
    if not s:
        return True
    if s.lower() in _LITERAL_KEYWORDS:
        return True
    if _NUM_RE.match(s):
        return True
    if _is_single_string_literal(s):
        return True
    return s in ("[]", "{}", "()")


def _norm_expr(expr: str) -> str:
    return "".join(_strip_outer_parens(expr).split())


def _is_trivial_nonneg_size(lhs: str, op: str, rhs: str) -> bool:
    l_norm = _norm_expr(lhs)
    r_norm = _norm_expr(rhs)
    if ((op == ">=" and r_norm == "0") or (op == ">" and r_norm == "-1")) and _SIZE_EXPR_RE.search(lhs):
        return True
    return bool(((op == "<=" and l_norm == "0") or (op == "<" and l_norm == "-1")) and _SIZE_EXPR_RE.search(rhs))


def _has_any_comparison(code: str, mask: list[bool]) -> bool:
    n = len(code)
    i = 0
    while i < n:
        if not mask[i]:
            i += 1
            continue
        two = code[i:i + 2]
        three = code[i:i + 3]
        if three in ("===", "!=="):
            return True
        if two in ("==", "!=", "<=", ">="):
            return True
        if code[i] in ("<", ">"):
            prev_ch = code[i - 1] if i > 0 else ""
            next_ch = code[i + 1] if i + 1 < n else ""
            if prev_ch not in ("-", "=", "<", ">") and next_ch not in ("=", "<", ">"):
                return True
        i += 1
    for m in re.finditer(r"\b(?:is\s+not|is|not\s+in|in)\b", code):
        if all(mask[k] for k in range(m.start(), m.end())):
            return True
    return False


def _extract_operand_left(code: str, mask: list[bool], pos: int) -> str:
    depth = 0
    i = pos - 1
    while i >= 0:
        if not mask[i]:
            i -= 1
            continue
        ch = code[i]
        if ch in (")", "]", "}"):
            depth += 1
        elif ch in ("(", "[", "{"):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0:
            if ch in (",", ";", ":"):
                break
            if i >= 1 and code[i - 1:i + 1] in ("&&", "||") and mask[i - 1]:
                break
        i -= 1
    chunk = code[i + 1:pos].strip()
    chunk = re.sub(r"^(?:assert\s+|.*\b(?:and|or)\s+)", "", chunk)
    return chunk.strip()


def _extract_operand_right(code: str, mask: list[bool], pos: int) -> str:
    depth = 0
    n = len(code)
    i = pos
    while i < n:
        if not mask[i]:
            i += 1
            continue
        ch = code[i]
        if ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0:
            if ch in (",", ";", ":"):
                break
            if i + 1 < n and code[i:i + 2] in ("&&", "||") and mask[i + 1]:
                break
            if code[i:i + 5] == " and " or code[i:i + 4] == " or ":
                break
        i += 1
    return code[pos:i].strip()


def _mutate_comparison(path: str, line_no: int, line: str) -> AdditiveMutant | None:
    code = _strip_comment(line)
    mask = _code_mask(code)
    n = len(code)
    i = 0
    while i < n:
        if not mask[i]:
            i += 1
            continue
        if code[i:i + 3] in _WEAK_CMP_TOKENS:
            i += 3
            continue
        if code[i:i + 2] in ("!=", "=>", "->", "<<", ">>"):
            i += 2
            continue
        matched_op = None
        flipped_op = None
        for op, flip in _STRONG_CMP_FLIPS:
            if code.startswith(op, i) and all(mask[k] for k in range(i, i + len(op))):
                matched_op = op
                flipped_op = flip
                break
        if matched_op is not None and flipped_op is not None:
            lhs = _extract_operand_left(code, mask, i)
            rhs = _extract_operand_right(code, mask, i + len(matched_op))
            if (lhs and rhs
                    and not (_is_literal_expr(lhs) and _is_literal_expr(rhs))
                    and _norm_expr(lhs) != _norm_expr(rhs)
                    and not _is_trivial_nonneg_size(lhs, matched_op, rhs)):
                new_line = line[:i] + flipped_op + line[i + len(matched_op):]
                return AdditiveMutant(path, line_no, line, new_line, f"cmp:{matched_op}->{flipped_op}")
            i += len(matched_op)
            continue
        i += 1

    for kw, flip in (("is", "is not"), ("in", "not in")):
        for m in re.finditer(rf"\b{kw}\b", code):
            if not all(mask[k] for k in range(m.start(), m.end())):
                continue
            before = code[:m.start()]
            after = code[m.end():]
            if kw == "is" and re.match(r"^\s+not\b", after):
                continue
            if kw == "in" and re.search(r"\bnot\s+$", before):
                continue
            lhs = _extract_operand_left(code, mask, m.start())
            rhs = _extract_operand_right(code, mask, m.end())
            if (lhs and rhs
                    and not (_is_literal_expr(lhs) and _is_literal_expr(rhs))
                    and _norm_expr(lhs) != _norm_expr(rhs)):
                new_line = line[:m.start()] + flip + line[m.end():]
                return AdditiveMutant(path, line_no, line, new_line, f"kw:{kw}->{flip}")
    return None


def _split_call_args(code: str, open_paren: int) -> tuple[list[str], int] | None:
    """Return (top-level args, close_paren_index) for the call starting at open_paren."""
    if open_paren >= len(code) or code[open_paren] != "(":
        return None
    depth = 0
    quote: str | None = None
    args: list[str] = []
    start = open_paren + 1
    i = open_paren
    while i < len(code):
        ch = code[i]
        if quote is not None:
            if ch == "\\" and i + 1 < len(code):
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in _QUOTES:
            quote = ch
            i += 1
            continue
        if ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            depth -= 1
            if depth == 0:
                tail = code[start:i].strip()
                if tail or args:
                    args.append(tail)
                return args, i
        elif ch == "," and depth == 1:
            args.append(code[start:i].strip())
            start = i + 1
        i += 1
    return None


def _mutate_helper_call(path: str, line_no: int, line: str) -> AdditiveMutant | None:
    code = _strip_comment(line)
    mask = _code_mask(code)
    for name, flipped in _TWO_ARG_HELPERS:
        lb = r"(?<![\w.])" if "." in name else r"(?<!\w)"
        pat = re.compile(rf"{lb}{re.escape(name)}\s*\(")
        m = pat.search(code)
        if not m or not mask[m.start()]:
            continue
        parsed = _split_call_args(code, m.end() - 1)
        if not parsed or len(parsed[0]) < 2:
            continue
        a0, a1 = parsed[0][0], parsed[0][1]
        if (_is_literal_expr(a0) and _is_literal_expr(a1)) or _norm_expr(a0) == _norm_expr(a1):
            continue
        new_line = line[:m.start()] + flipped + line[m.start() + len(name):]
        return AdditiveMutant(path, line_no, line, new_line, f"helper:{name}->{flipped}")

    for name, flipped in _ONE_ARG_HELPERS:
        lb = r"(?<![\w.])" if "." in name else r"(?<!\w)"
        pat = re.compile(rf"{lb}{re.escape(name)}\s*\(")
        m = pat.search(code)
        if not m or not mask[m.start()]:
            continue
        parsed = _split_call_args(code, m.end() - 1)
        if not parsed or not parsed[0]:
            continue
        if _is_literal_expr(parsed[0][0]):
            continue
        new_line = line[:m.start()] + flipped + line[m.start() + len(name):]
        return AdditiveMutant(path, line_no, line, new_line, f"helper:{name}->{flipped}")

    em = _EXPECT_CHAIN_RE.search(code)
    if em and mask[em.start()]:
        actual_parsed = _split_call_args(code, em.end() - 1)
        if actual_parsed and actual_parsed[0]:
            actual_expr = actual_parsed[0][0]
            after_idx = actual_parsed[1] + 1
            mm = _EXPECT_MATCHER_RE.match(code[after_idx:])
            if mm:
                exp_open = after_idx + mm.end() - 1
                exp_parsed = _split_call_args(code, exp_open)
                if exp_parsed and exp_parsed[0]:
                    exp_expr = exp_parsed[0][0]
                    if (not (_is_literal_expr(actual_expr) and _is_literal_expr(exp_expr))
                            and _norm_expr(actual_expr) != _norm_expr(exp_expr)):
                        dot_pos = after_idx + code[after_idx:].index(".")
                        new_line = line[:dot_pos] + ".not" + line[dot_pos:]
                        return AdditiveMutant(path, line_no, line, new_line, f"expect:{mm.group(1)}")
    return None


def _mutate_predicate(path: str, line_no: int, line: str) -> AdditiveMutant | None:
    code = _strip_comment(line)
    mask = _code_mask(code)
    if _has_any_comparison(code, mask):
        return None

    for name, flipped in _BOOL_HELPERS:
        lb = r"(?<![\w.])" if "." in name else r"(?<!\w)"
        pat = re.compile(rf"{lb}{re.escape(name)}\s*\(")
        m = pat.search(code)
        if not m or not mask[m.start()]:
            continue
        parsed = _split_call_args(code, m.end() - 1)
        if not parsed or not parsed[0] or _is_literal_expr(parsed[0][0]):
            continue
        new_line = line[:m.start()] + flipped + line[m.start() + len(name):]
        return AdditiveMutant(path, line_no, line, new_line, f"bool:{name}->{flipped}")

    ok_m = re.search(r"(?<![\w.])assert\.ok\s*\(", code)
    if ok_m and mask[ok_m.start()]:
        parsed = _split_call_args(code, ok_m.end() - 1)
        if parsed and parsed[0] and not _is_literal_expr(parsed[0][0]):
            expr = parsed[0][0]
            idx = code.find(expr, ok_m.end())
            if idx != -1:
                new_line = line[:idx] + f"!({expr})" + line[idx + len(expr):]
                return AdditiveMutant(path, line_no, line, new_line, "bool:assert.ok")

    chk_m = re.search(r"(?<![\w.])check\s*\(", code)
    if chk_m and mask[chk_m.start()]:
        parsed = _split_call_args(code, chk_m.end() - 1)
        if parsed and parsed[0] and not _is_literal_expr(parsed[0][0]):
            expr = parsed[0][0]
            idx = code.find(expr, chk_m.end())
            if idx != -1:
                neg = expr[4:] if expr.startswith("not ") else f"not ({expr})"
                new_line = line[:idx] + neg + line[idx + len(expr):]
                return AdditiveMutant(path, line_no, line, new_line, "bool:check")

    py_m = re.match(r"^(\s*assert\s+)(.+)$", code)
    if py_m and not py_m.group(2).lstrip().startswith("("):
        rest = py_m.group(2).strip()
        depth = 0
        quote: str | None = None
        split_at = len(rest)
        idx = 0
        while idx < len(rest):
            ch = rest[idx]
            if quote is not None:
                if ch == "\\" and idx + 1 < len(rest):
                    idx += 2
                    continue
                if ch == quote:
                    quote = None
                idx += 1
                continue
            if ch in ("'", '"'):
                quote = ch
                idx += 1
                continue
            if ch in ("(", "[", "{"):
                depth += 1
            elif ch in (")", "]", "}"):
                depth -= 1
            elif ch == "," and depth == 0:
                split_at = idx
                break
            idx += 1
        expr = rest[:split_at].strip()
        if expr and not _is_literal_expr(expr):
            expr_start = code.find(expr, len(py_m.group(1)))
            if expr_start != -1:
                neg = expr[4:] if expr.startswith("not ") else f"not ({expr})"
                new_line = line[:expr_start] + neg + line[expr_start + len(expr):]
                return AdditiveMutant(path, line_no, line, new_line, "bool:assert")
    return None


def extract_added_lines(
    work: Path,
    base: str,
    changed: Sequence[str],
    *,
    test_globs: tuple[str, ...] = (),
) -> list[tuple[str, int, str]]:
    """Return (rel_path, 1-based head line_no, line_text) for added lines in executable test files."""
    added: list[tuple[str, int, str]] = []
    for rel in changed:
        if not _is_executable_test_path(rel, test_globs=test_globs):
            continue
        if not (work / rel).is_file():
            continue
        res = git(work, "diff", "-U0", "--no-renames", base, "HEAD", "--", f":(literal){rel}")
        if not res.ok or not res.out:
            continue
        cur_line = 0
        for raw in res.out.splitlines():
            hm = _HUNK_RE.match(raw)
            if hm:
                cur_line = int(hm.group(1))
                continue
            if raw.startswith(("+++", "---")):
                continue
            if raw.startswith("+") and cur_line > 0:
                added.append((rel, cur_line, raw[1:]))
                cur_line += 1
    return added


def extract_additive_mutants(
    work: Path,
    base: str,
    changed: Sequence[str],
    *,
    test_globs: tuple[str, ...] = (),
    limit: int = MAX_ADDITIVE_CANDIDATES,
) -> tuple[AdditiveMutant, ...]:
    """Extract up to limit strong, non-tautological assertion mutants from added test lines."""
    tier_a: list[AdditiveMutant] = []
    tier_b: list[AdditiveMutant] = []
    tier_c: list[AdditiveMutant] = []
    for rel, line_no, line in extract_added_lines(work, base, changed, test_globs=test_globs):
        if not _is_assertion_line(line):
            continue
        m = _mutate_comparison(rel, line_no, line)
        if m is not None:
            tier_a.append(m)
            continue
        m = _mutate_helper_call(rel, line_no, line)
        if m is not None:
            tier_b.append(m)
            continue
        m = _mutate_predicate(rel, line_no, line)
        if m is not None:
            tier_c.append(m)
    ordered = tier_a + tier_b + tier_c
    return tuple(ordered[:max(1, int(limit))])


def apply_mutant(work: Path, mutant: AdditiveMutant) -> bool:
    """Apply a single-line assertion mutant in-place in work. Returns True on exact match."""
    target = work / mutant.path
    if not target.is_file():
        return False
    raw = target.read_text(encoding="utf-8", errors="surrogateescape")
    lines = raw.splitlines(keepends=True)
    idx = mutant.line_no - 1
    if idx < 0 or idx >= len(lines):
        return False
    existing = lines[idx]
    ending = ""
    if existing.endswith("\r\n"):
        ending = "\r\n"
        body = existing[:-2]
    elif existing.endswith("\n"):
        ending = "\n"
        body = existing[:-1]
    else:
        body = existing
    if body != mutant.old_line:
        return False
    lines[idx] = mutant.new_line + ending
    target.write_text("".join(lines), encoding="utf-8", errors="surrogateescape")
    return True
