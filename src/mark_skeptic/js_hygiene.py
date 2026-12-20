"""Recognize direct JS/TS source assertions without running or importing candidate code."""
from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator

# Keep the contents of comments and quoted strings out of the expression patterns.
_TOKENS = re.compile(
    r"""//[^\n]*|/\*.*?\*/|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`(?:[^`\\]|\\.)*`""", re.DOTALL
)
_NAME = r"[a-zA-Z_$][\w$]*"
_QUOTE = "\x01"
_LITERAL = rf"{_QUOTE}\d+{_QUOTE}"
_STRINGIFY = rf"(?:\.toString\(\s*(?:{_LITERAL})?\s*\))?"
_READ = re.compile(
    rf"(?<![\w$.])(?:await\s+)?(?:{_NAME}\.){{0,2}}readFile(?:Sync)?\s*\(\s*"
    rf"(?P<path>{_LITERAL}|new\s+URL\(\s*{_LITERAL}\s*,\s*import\.meta\.url\s*\)"
    rf"|(?:path\.)?(?:join|resolve)\(\s*__dirname(?:\s*,\s*{_LITERAL})+\s*\))"
    rf"(?:\s*,\s*{_LITERAL})?\s*"
    rf"(?:\)|,\s*(?:function\s*)?\(\s*{_NAME}\s*,\s*(?P<data>{_NAME})\s*\)\s*(?:=>\s*)?\{{)"
)
_SOURCE = "\x00"
# The only possible source values are a recognized read or a name bound to one.
_EVENTS = re.compile(
    r"(?P<brace>[{}])|(?<![\w$.])(?:"
    rf"(?P<name>{_NAME})(?:\s*:\s*string)?\s*=(?![=>])\s*"
    rf"(?P<read>{_SOURCE}{_STRINGIFY}(?=[ \t]*(?:[;,\n}}]|$)))?"
    rf"|(?:assert(?:\.(?:ok|equal|strictEqual|match|doesNotMatch))?|expect)\s*\(\s*!?\s*"
    rf"(?P<value>{_NAME}|{_SOURCE}){_STRINGIFY}\s*"
    rf"(?:,\s*/|(?:\.(?:includes|indexOf|match|search)\(\s*|\)\s*\.(?:not\.)?to(?:Contain|Match)\(\s*)"
    rf"(?:{_LITERAL}|/)))"
)


def assertion_lines(text: str, test: str, production: set[str]) -> Iterator[int]:
    """Follow simple assignments and readFile callback arguments within lexical blocks."""
    strings: list[str] = []

    def mask(match: re.Match[str]) -> str:
        token = match.group()
        marker = " "
        if not token.startswith("/"):
            strings.append(token[1:-1])
            marker = f"{_QUOTE}{len(strings) - 1}{_QUOTE}"
        return marker + "\n" * token.count("\n")

    def mark_read(match: re.Match[str]) -> str:
        path = match["path"]
        parts = [strings[int(i)] for i in re.findall(r"\d+", path)]
        target = posixpath.join(*parts)
        relative = posixpath.normpath(posixpath.join(posixpath.dirname(test), target))
        if relative not in production and not (path.startswith(_QUOTE) and posixpath.normpath(target) in production):
            return match.group()
        # A callback introduces its data binding in a fresh block.
        binding = f"{{ {match['data']} = {_SOURCE};" if match["data"] else _SOURCE
        return binding + "\n" * match.group().count("\n")

    masked = _TOKENS.sub(mask, text.replace(_SOURCE, " ").replace(_QUOTE, " "))
    code = _READ.sub(mark_read, masked)
    scopes: list[dict[str, bool]] = [{}]
    line = 1
    previous = 0
    for event in _EVENTS.finditer(code):
        line += code.count("\n", previous, event.start())
        previous = event.start()
        if event["brace"] == "{":
            scopes.append({})
        elif event["brace"] == "}":
            if len(scopes) > 1:
                scopes.pop()
        elif name := event["name"]:
            scopes[-1][name] = bool(event["read"])
        else:
            value = event["value"]
            if value == _SOURCE or next((s[value] for s in reversed(scopes) if value in s), False):
                yield line
