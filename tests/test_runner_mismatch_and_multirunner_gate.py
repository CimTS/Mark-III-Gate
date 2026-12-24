"""Tests for typed runner vs changed test-file mismatch guard and multi-runner node gate."""
from __future__ import annotations

import subprocess
from pathlib import Path

from mark_skeptic import cli, gate


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], msg: str = "head") -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_unity_runner_rejects_node_test_only_diff_as_suspicious(tmp_path: Path) -> None:
    repo, base = _init_repo(
        tmp_path,
        {
            "ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 6000.0.0f1\n",
            "Assets/Scripts/Widget.cs": "public class Widget {}\n",
            "web/tests/cli_exit.test.mjs": "import test from 'node:test';\ntest('x', () => { throw new Error('fail'); });\n",
        },
    )
    head = _commit_files(
        repo,
        {
            "web/tests/cli_exit.test.mjs": "import test from 'node:test';\ntest('x', () => {});\n",
        },
    )
    out = tmp_path / "verdict.md"
    rc = cli.main([
        "--repo", str(repo),
        "--base", base,
        "--head", head,
        "--allowed-files", "web/tests/cli_exit.test.mjs",
        "--runner", "unity",
        "--test-cmd", "unity test . --mode EditMode -o results-editmode.xml",
        "--gate-cmd", "unity test . --mode EditMode -o results-editmode.xml",
        "--test-only",
        "--no-llm",
        "--out", str(out),
    ])
    text = out.read_text(encoding="utf-8")
    assert rc == 2, text
    assert "VERDICT: SUSPICIOUS" in text
    assert "runner 'unity' cannot execute any changed test file(s): web/tests/cli_exit.test.mjs" in text


def test_unity_runner_rejects_pytest_test_diff_as_suspicious(tmp_path: Path) -> None:
    repo, base = _init_repo(
        tmp_path,
        {
            "Assets/Scripts/Widget.cs": "public class Widget { public int X = 1; }\n",
            "tests/test_widget_static.py": "def test_ok():\n    assert False\n",
        },
    )
    head = _commit_files(
        repo,
        {
            "tests/test_widget_static.py": "def test_ok():\n    assert True\n",
        },
    )
    out = tmp_path / "verdict.md"
    rc = cli.main([
        "--repo", str(repo),
        "--base", base,
        "--head", head,
        "--allowed-files", "tests/test_widget_static.py",
        "--runner", "unity",
        "--test-cmd", "unity test . --mode EditMode -o results-editmode.xml",
        "--gate-cmd", "true",
        "--test-only",
        "--no-llm",
        "--out", str(out),
    ])
    text = out.read_text(encoding="utf-8")
    assert rc == 2, text
    assert "VERDICT: SUSPICIOUS" in text
    assert "runner 'unity' cannot execute any changed test file(s): tests/test_widget_static.py" in text


def test_pytest_runner_rejects_mjs_only_test_diff_as_suspicious(tmp_path: Path) -> None:
    repo, base = _init_repo(
        tmp_path,
        {
            "src/helper.mjs": "export const val = 1;\n",
            "tests/helper.test.mjs": "import test from 'node:test';\ntest('x', () => { throw new Error('fail'); });\n",
        },
    )
    head = _commit_files(
        repo,
        {
            "src/helper.mjs": "export const val = 2;\n",
            "tests/helper.test.mjs": "import test from 'node:test';\ntest('x', () => {});\n",
        },
    )
    out = tmp_path / "verdict.md"
    rc = cli.main([
        "--repo", str(repo),
        "--base", base,
        "--head", head,
        "--allowed-files", "src/helper.mjs", "tests/helper.test.mjs",
        "--runner", "pytest",
        "--test-cmd", "python3 -m pytest -q",
        "--gate-cmd", "true",
        "--no-llm", "--allow-deterministic-only",
        "--out", str(out),
    ])
    text = out.read_text(encoding="utf-8")
    assert rc == 2, text
    assert "VERDICT: SUSPICIOUS" in text
    assert "runner 'pytest' cannot execute any changed test file(s): tests/helper.test.mjs" in text


def test_pytest_runner_allows_python_test_inspecting_csharp_source(tmp_path: Path) -> None:
    repo, base = _init_repo(
        tmp_path,
        {
            "Assets/Scripts/Widget.cs": "public class Widget { public int X = 1; }\n",
            "tests/test_widget_static.py": (
                "from pathlib import Path\n"
                "def test_x():\n"
                "    assert 'X = 1' in Path('Assets/Scripts/Widget.cs').read_text()\n"
            ),
        },
    )
    head = _commit_files(
        repo,
        {
            "Assets/Scripts/Widget.cs": "public class Widget { public int X = 2; }\n",
            "tests/test_widget_static.py": (
                "from pathlib import Path\n"
                "def test_x():\n"
                "    assert 'X = 2' in Path('Assets/Scripts/Widget.cs').read_text()\n"
            ),
        },
    )
    out = tmp_path / "verdict.md"
    rc = cli.main([
        "--repo", str(repo),
        "--base", base,
        "--head", head,
        "--allowed-files", "Assets/Scripts/Widget.cs", "tests/test_widget_static.py",
        "--runner", "pytest",
        "--test-cmd", "python3 -m pytest -q tests/test_widget_static.py",
        "--gate-cmd", "true",
        "--no-llm", "--allow-deterministic-only",
        "--out", str(out),
    ])
    text = out.read_text(encoding="utf-8")
    assert rc == 0, text
    assert "VERDICT: REAL" in text


def test_node_runner_allows_non_node_compound_multirunner_gate(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    res = gate.run_gate(work, "true && true", runner="node")
    assert res.ran is True
    assert res.passed is True, res.detail


def test_node_runner_still_rejects_chain_before_node_test_command(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    res = gate.run_gate(work, "true && node --test", runner="node")
    assert res.ran is True
    assert res.passed is False
    assert "before the node test command" in res.detail

