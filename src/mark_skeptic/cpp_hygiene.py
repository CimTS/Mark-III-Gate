"""Recognize direct C/C++ test reads of changed production source files."""
from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator

_TOKENS = re.compile(
    r'//[^\n]*|/\*.*?\*/|R"([^\s()\\]{0,16})\(.*?\)\1"|"(?:[^"\\]|\\.)*"',
    re.DOTALL,
)
_QUOTE = "\x01"
_LITERAL = rf"{_QUOTE}(\d+){_QUOTE}"
_OPEN_RE = re.compile(
    rf"(?:"
    rf"(?:\bstd::)?i?fstream\s+(?:[A-Za-z_]\w*\s*)?[({{]\s*{_LITERAL}"
    rf"|(?:\bstd::)?fopen\s*\(\s*{_LITERAL}"
    rf"|(?<![\w.>])open\s*\(\s*{_LITERAL}"
    rf"|\.\s*open\s*\(\s*{_LITERAL}"
    rf")"
)


def _targets_production(raw: str, test: str, production: set[str]) -> bool:
    target = raw.replace("\\", "/")
    while target.startswith("./"):
        target = target[2:]
    norm = posixpath.normpath(target)
    rel = posixpath.normpath(posixpath.join(posixpath.dirname(test), target))
    stripped = norm.lstrip("/")
    return (
        norm in production
        or rel in production
        or stripped in production
        or any(stripped.endswith("/" + prod) for prod in production)
    )


def source_read_lines(text: str, test: str, production: set[str]) -> Iterator[int]:
    """Yield 1-based line numbers where C/C++ test code opens a changed production source file."""
    strings: list[str] = []

    def mask(match: re.Match[str]) -> str:
        token = match.group()
        marker = " "
        if token.startswith('"'):
            strings.append(token[1:-1])
            marker = f"{_QUOTE}{len(strings) - 1}{_QUOTE}"
        elif token.startswith('R"'):
            delim = match.group(1) or ""
            inner = token[len(delim) + 3 : -(len(delim) + 2)]
            strings.append(inner)
            marker = f"{_QUOTE}{len(strings) - 1}{_QUOTE}"
        return marker + "\n" * token.count("\n")

    masked = _TOKENS.sub(mask, text.replace(_QUOTE, " "))
    line = 1
    previous = 0
    for match in _OPEN_RE.finditer(masked):
        line += masked.count("\n", previous, match.start())
        previous = match.start()
        idx_str = next(g for g in match.groups() if g is not None)
        if _targets_production(strings[int(idx_str)], test, production):
            yield line
