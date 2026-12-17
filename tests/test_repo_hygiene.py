"""Repository hygiene: no internal hostnames, personal paths, usernames or origin-project references.

Forbidden tokens are assembled from fragments so this file never contains them verbatim.
"""
from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _j(*parts: str) -> str:
    return "".join(parts)


# Case-insensitive substrings.
FORBIDDEN_SUBSTRINGS = [
    _j("hw", "s1"), _j("str", "onk"), _j("white", "-cor", "sair"), _j("lw", "s1"), _j("aur", "ora"),
    _j("local-", "autonomous"), _j("factory", "-work"), _j("gate", "_suite"), _j("orches", "trator"),
    _j("cim", "ts"), _j("cim", "arron"), _j("range", "line"), _j("kids", "minecraft"), _j("pi-", "kids"),
    _j("/ho", "me/"), _j("/Us", "ers/"), _j("C:\\", "Users"), _j("qw", "en3"), _j("ske", "ptic_run"),
    _j("mark-", "verdict-", "8"), _j("Local ", "Skeptic"), _j("ne", "on@"),
]
# Case-sensitive whole words.
FORBIDDEN_WORDS = [_j("L", "AF"), _j("jo", "hn"), _j("Jo", "hn")]


def repo_files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT,
                             capture_output=True, check=True).stdout.decode()
        names = [n for n in out.split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        names = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]
    return [ROOT / n for n in names if (ROOT / n).is_file()]


# The public repository slug is allowed verbatim; any other mention of its owner is still caught.
PUBLIC_REPO_SLUG = "CimTS/Mark-III-Gate"


def scan(text: str) -> list[str]:
    text = text.replace(PUBLIC_REPO_SLUG, "")
    low = text.lower()
    hits = [t for t in FORBIDDEN_SUBSTRINGS if t.lower() in low]
    hits += [w for w in FORBIDDEN_WORDS if re.search(rf"\b{re.escape(w)}\b", text)]
    return hits


def test_scanner_catches_planted_tokens():
    for token in FORBIDDEN_SUBSTRINGS:
        assert scan(f"x {token.upper()} y"), token
    for word in FORBIDDEN_WORDS:
        assert scan(f"by {word}."), word
    assert not scan("the laughing fafnir uses a launcher on " + _j("jo", "hnson") + " street")
    assert not scan("git clone https://github.com/" + PUBLIC_REPO_SLUG + ".git")
    for variant in (PUBLIC_REPO_SLUG.lower(), PUBLIC_REPO_SLUG.upper(), _j("cim", "ts"),
                    PUBLIC_REPO_SLUG + "/" + _j("cim", "ts"), PUBLIC_REPO_SLUG + " " + _j("cim", "ts")):
        assert scan("see " + variant), variant


def test_no_internal_names_paths_or_usernames_anywhere():
    files = repo_files()
    assert any(f.name == "README.md" for f in files)
    leaks = {}
    for f in files:
        try:
            text = f.read_text()
        except UnicodeDecodeError:
            continue
        hits = scan(text) + scan(str(f.relative_to(ROOT)))
        if hits:
            leaks[str(f.relative_to(ROOT))] = sorted(set(hits))
    assert leaks == {}


def test_package_has_no_foreign_imports():
    allowed_third_party = {"pytest", "_pytest"}
    import ast
    import sys
    for f in (ROOT / "src" / "mark_skeptic").glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for n in names:
                top = n.split(".")[0]
                assert top in sys.stdlib_module_names or top == "mark_skeptic" or top in allowed_third_party, (f, n)


def test_pyproject_metadata():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    proj = data["project"]
    assert proj["name"] == "mark-skeptic"
    assert proj["requires-python"] == ">=3.11"
    assert proj["license"] == "Apache-2.0"
    assert proj["scripts"] == {"mark-skeptic": "mark_skeptic.cli:main"}
    assert [d.split(">")[0].split("=")[0].strip() for d in proj["dependencies"]] == ["pytest"]
    assert "Apache License" in (ROOT / "LICENSE").read_text()
    assert "Version 2.0" in (ROOT / "LICENSE").read_text()


def test_skill_frontmatter():
    text = (ROOT / "skills" / "mark-skeptic" / "SKILL.md").read_text()
    m = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert m, "missing YAML frontmatter"
    fields = dict(line.split(": ", 1) for line in m.group(1).splitlines())
    assert fields["name"] == "mark-skeptic"
    assert len(fields["description"]) > 40
    assert "Mark III" in text and "mark-skeptic --base" in text


def test_branding():
    assert "Mark III" in (ROOT / "README.md").read_text()
    from mark_skeptic import DISPLAY_NAME
    assert DISPLAY_NAME == "Mark III"
