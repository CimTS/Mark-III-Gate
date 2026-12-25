"""Tests for red-first restored-run failure diagnostics and skipped-test details."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from mark_skeptic import evidence, red_first


def _init_repo(path: Path, base_files: dict[str, str], head_files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    for rel, content in base_files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=path, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
    for rel, content in head_files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "head"], cwd=path, check=True)
    return base


def test_restored_assertion_failure_reports_test_and_message(tmp_path: Path) -> None:
    repo = tmp_path / "repo_restored_assert"
    base = _init_repo(
        repo,
        {"cfg.py": "EXCLUDES = ['docs/*']\n"},
        {
            "cfg.py": "EXCLUDES = ['docs/*', 'tests/*']\n",
            "tests/test_cfg.py": (
                "import cfg\n\n"
                "def test_excludes_tests():\n"
                "    assert 'tests/*' in cfg.EXCLUDES\n\n"
                "def test_pack_clean():\n"
                "    assert False, 'exported pack contains excluded path'\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("cfg.py", "tests/test_cfg.py"),
        f"{sys.executable} -m pytest -q tests/test_cfg.py",
    )
    assert res.applicable is True
    assert res.red is True
    assert res.green is False
    assert "targeted tests did not complete cleanly on the patched tree; cause:" in res.detail
    assert "AssertionError: exported pack contains excluded path" in res.detail
    assert "test_pack_clean" in res.detail


def test_restored_plain_assert_failure_reports_location_and_node(tmp_path: Path) -> None:
    repo = tmp_path / "repo_plain_assert"
    base = _init_repo(
        repo,
        {"cfg.py": "FLAG = False\n"},
        {
            "cfg.py": "FLAG = True\n",
            "tests/test_cfg.py": (
                "import cfg\n\n"
                "def test_flag():\n"
                "    assert cfg.FLAG is True\n\n"
                "def test_pack_bytes():\n"
                "    blob = b'header addons/demo tail'\n"
                "    assert b'addons/demo' not in blob\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("cfg.py", "tests/test_cfg.py"),
        f"{sys.executable} -m pytest -q tests/test_cfg.py",
    )
    assert res.green is False
    assert "targeted tests did not complete cleanly on the patched tree; cause:" in res.detail
    assert "AssertionError" in res.detail
    assert "tests/test_cfg.py::test_pack_bytes" in res.detail


def test_restored_exception_failure_reports_cause(tmp_path: Path) -> None:
    repo = tmp_path / "repo_restored_exc"
    base = _init_repo(
        repo,
        {"cfg.py": "FLAG = False\n"},
        {
            "cfg.py": "FLAG = True\n",
            "tests/test_cfg.py": (
                "import cfg\n\n"
                "def test_flag():\n"
                "    assert cfg.FLAG is True\n\n"
                "def test_export_step():\n"
                "    raise RuntimeError('export tool missing')\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("cfg.py", "tests/test_cfg.py"),
        f"{sys.executable} -m pytest -q tests/test_cfg.py",
    )
    assert res.green is False
    assert "targeted tests did not complete cleanly on the patched tree; cause:" in res.detail
    assert "RuntimeError: export tool missing" in res.detail
    assert "test_export_step" in res.detail


def test_restored_skipped_test_reports_skipped_reason(tmp_path: Path) -> None:
    repo = tmp_path / "repo_restored_skip"
    base = _init_repo(
        repo,
        {"cfg.py": "FLAG = False\n"},
        {
            "cfg.py": "FLAG = True\n",
            "tests/test_cfg.py": (
                "import pytest\n"
                "import cfg\n\n"
                "def test_flag():\n"
                "    assert cfg.FLAG is True\n\n"
                "def test_optional():\n"
                "    pytest.skip('templates not installed')\n"
            ),
        },
    )
    obs = evidence.observe(
        repo,
        f"{sys.executable} -m pytest -q tests/test_cfg.py",
        timeout=60,
        allow_skipped=False,
    )
    assert obs.outcome == "incomplete"
    assert "skipped" in obs.detail.lower()

    res = red_first.check(
        repo,
        base,
        ("cfg.py", "tests/test_cfg.py"),
        f"{sys.executable} -m pytest -q tests/test_cfg.py",
    )
    assert res.green is False
    assert "skipped" in res.detail.lower()


def test_restored_assertion_scrubs_host_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo_scrub"
    base = _init_repo(
        repo,
        {"cfg.py": "FLAG = False\n"},
        {
            "cfg.py": "FLAG = True\n",
            "tests/test_cfg.py": (
                "import cfg\n\n"
                "def test_flag():\n"
                "    assert cfg.FLAG is True\n\n"
                "def test_path_scrub():\n"
                "    assert False, '/tmp/private-dir/game.pck contains bad entry'\n"
            ),
        },
    )
    res = red_first.check(
        repo,
        base,
        ("cfg.py", "tests/test_cfg.py"),
        f"{sys.executable} -m pytest -q tests/test_cfg.py",
    )
    assert res.green is False
    assert "/tmp/private-dir" not in res.detail
    assert "<path>" in res.detail


def test_check_test_only_restored_assertion_reports_cause(tmp_path: Path) -> None:
    repo = tmp_path / "repo_test_only"
    base = _init_repo(
        repo,
        {"app.py": "VAL = 1\n"},
        {
            "tests/test_app.py": (
                "import app\n\n"
                "def test_val_wrong():\n"
                "    assert app.VAL == 2, 'expected 2 from app.VAL'\n"
            ),
        },
    )
    res = red_first.check_test_only(
        repo,
        base,
        ("tests/test_app.py",),
        f"{sys.executable} -m pytest -q tests/test_app.py",
    )
    assert res.green is False
    assert "targeted tests did not complete cleanly on the patched tree; cause:" in res.detail
    assert "AssertionError: expected 2 from app.VAL" in res.detail
    assert "test_val_wrong" in res.detail
