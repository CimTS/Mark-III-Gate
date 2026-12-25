"""Tests for delete-only production diffs and mutant snippet disambiguation retries."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mark_skeptic import cli, llm, mutants


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    return repo


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_mutant_prompt_mentions_disambiguating_repeated_lines():
    prompt = llm.mutant_prompt(4)
    assert "repeat" in prompt.lower() or "more than once" in prompt.lower()
    assert "surrounding" in prompt.lower() or "adjacent" in prompt.lower()


def test_production_diff_excludes_deleted_files_when_surviving_file_exists(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "old_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "live_mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    base = _commit(repo, "base")

    (repo / "old_mod.py").unlink()
    (repo / "live_mod.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _commit(repo, "delete old and fix live")

    diff = mutants.production_diff(repo, base, ("old_mod.py", "live_mod.py"), "pytest")
    assert diff is not None
    assert "live_mod.py" in diff
    assert "old_mod.py" not in diff


def test_production_diff_empty_when_all_production_files_deleted(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "unused.py").write_text("STUB = True\n", encoding="utf-8")
    base = _commit(repo, "base")

    (repo / "unused.py").unlink()
    _commit(repo, "delete unused")

    diff = mutants.production_diff(repo, base, ("unused.py",), "pytest")
    assert diff == ""


def test_delete_only_production_diff_accepts_real_without_llm_calls(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "stub.py").write_text("STUB = True\n", encoding="utf-8")
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    base = _commit(repo, "base")

    (repo / "stub.py").unlink()
    (tests_dir / "test_no_stub.py").write_text(
        "from pathlib import Path\n"
        "def test_stub_removed():\n"
        "    assert not Path('stub.py').exists()\n",
        encoding="utf-8",
    )
    head = _commit(repo, "remove stub")

    calls: list[str] = []

    def fail_if_called(*args, **kwargs):
        calls.append("called")
        raise AssertionError("LLM should not be called for delete-only production diffs")

    monkeypatch.setattr(llm, "propose_mutants", fail_if_called)
    out_dir = tmp_path / "out"
    monkeypatch.chdir(repo)
    rc = cli.main([
        "--base", base,
        "--head", head,
        "--allowed-globs", "stub.py", "tests/test_no_stub.py",
        "--llm-url", "http://127.0.0.1:11434",
        "--llm-model", "dummy-model",
        "--out-dir", str(out_dir),
    ])
    report = (next(out_dir.glob("mark-verdict-*.md"))).read_text(encoding="utf-8")
    assert rc == 0, report
    assert "VERDICT: REAL" in report
    assert "delete-only production diff" in report
    assert calls == []


def test_delete_only_production_diff_still_weak_when_red_first_fails(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "stub.py").write_text("STUB = True\n", encoding="utf-8")
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    base = _commit(repo, "base")

    (repo / "stub.py").unlink()
    # Tautological test: passes even if stub.py is restored.
    (tests_dir / "test_no_stub.py").write_text("def test_tautology():\n    assert 1 == 1\n", encoding="utf-8")
    head = _commit(repo, "remove stub with weak test")

    monkeypatch.setattr(llm, "propose_mutants", lambda *a, **kw: pytest.fail("LLM must not run"))
    out_dir = tmp_path / "out"
    monkeypatch.chdir(repo)
    rc = cli.main([
        "--base", base,
        "--head", head,
        "--allowed-globs", "stub.py", "tests/test_no_stub.py",
        "--llm-url", "http://127.0.0.1:11434",
        "--llm-model", "dummy-model",
        "--out-dir", str(out_dir),
    ])
    report = (next(out_dir.glob("mark-verdict-*.md"))).read_text(encoding="utf-8")
    assert rc == 1
    assert "VERDICT: WEAK" in report


def _make_repeated_cfg_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = _init_repo(tmp_path)
    cfg = repo / "settings.cfg"
    cfg.write_text(
        "[preset.0]\n"
        'name="Linux"\n'
        'exclude_filter="tools/*"\n'
        "\n"
        "[preset.1]\n"
        'name="Windows"\n'
        'exclude_filter="tools/*"\n',
        encoding="utf-8",
    )
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_base.py").write_text("def test_base():\n    assert True\n", encoding="utf-8")
    base = _commit(repo, "base")

    cfg.write_text(
        "[preset.0]\n"
        'name="Linux"\n'
        'exclude_filter="tools/*, tests/*"\n'
        "\n"
        "[preset.1]\n"
        'name="Windows"\n'
        'exclude_filter="tools/*, tests/*"\n',
        encoding="utf-8",
    )
    (tests_dir / "test_cfg.py").write_text(
        "import configparser\n"
        "def test_excludes_tests():\n"
        "    cp = configparser.ConfigParser()\n"
        "    cp.read('settings.cfg')\n"
        "    assert 'tests/*' in cp['preset.0']['exclude_filter']\n",
        encoding="utf-8",
    )
    head = _commit(repo, "exclude tests in both presets")
    return repo, base, head


def test_disambiguation_retry_recovers_from_multiple_matches(tmp_path: Path, monkeypatch):
    repo, base, head = _make_repeated_cfg_repo(tmp_path)
    prompts: list[str] = []

    def fake_chat(prompt, schema, url, model, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            return {
                "mutants": [{
                    "path": "settings.cfg",
                    "old": 'exclude_filter="tools/*, tests/*"',
                    "new": 'exclude_filter="tools/*"',
                }]
            }
        return {
            "mutants": [{
                "path": "settings.cfg",
                "old": '[preset.0]\nname="Linux"\nexclude_filter="tools/*, tests/*"',
                "new": '[preset.0]\nname="Linux"\nexclude_filter="tools/*"',
            }]
        }

    monkeypatch.setattr(llm, "chat", fake_chat)
    out_dir = tmp_path / "out"
    monkeypatch.chdir(repo)
    rc = cli.main([
        "--base", base,
        "--head", head,
        "--allowed-globs", "settings.cfg", "tests/test_cfg.py",
        "--llm-url", "http://127.0.0.1:11434",
        "--llm-model", "dummy-model",
        "--out-dir", str(out_dir),
    ])
    report = (next(out_dir.glob("mark-verdict-*.md"))).read_text(encoding="utf-8")
    assert len(prompts) == 2
    assert "multiple times" in prompts[1]
    assert "settings.cfg" in prompts[1]
    assert rc == 0, report
    assert "VERDICT: REAL" in report


def test_disambiguation_retry_recovers_from_zero_matches(tmp_path: Path, monkeypatch):
    repo, base, head = _make_repeated_cfg_repo(tmp_path)
    prompts: list[str] = []

    def fake_chat(prompt, schema, url, model, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            return {
                "mutants": [{
                    "path": "settings.cfg",
                    "old": 'exclude_filter="tools/*,   tests/*"',
                    "new": 'exclude_filter="tools/*"',
                }]
            }
        return {
            "mutants": [{
                "path": "settings.cfg",
                "old": '[preset.0]\nname="Linux"\nexclude_filter="tools/*, tests/*"',
                "new": '[preset.0]\nname="Linux"\nexclude_filter="tools/*"',
            }]
        }

    monkeypatch.setattr(llm, "chat", fake_chat)
    out_dir = tmp_path / "out"
    monkeypatch.chdir(repo)
    rc = cli.main([
        "--base", base,
        "--head", head,
        "--allowed-globs", "settings.cfg", "tests/test_cfg.py",
        "--llm-url", "http://127.0.0.1:11434",
        "--llm-model", "dummy-model",
        "--out-dir", str(out_dir),
    ])
    report = (next(out_dir.glob("mark-verdict-*.md"))).read_text(encoding="utf-8")
    assert len(prompts) == 2
    assert "0 times" in prompts[1]
    assert rc == 0, report
    assert "VERDICT: REAL" in report


def test_disambiguation_retry_bounded_to_one_retry_and_fails_closed(tmp_path: Path, monkeypatch):
    repo, base, head = _make_repeated_cfg_repo(tmp_path)
    calls = 0

    def always_ambiguous(prompt, schema, url, model, **kwargs):
        nonlocal calls
        calls += 1
        return {
            "mutants": [{
                "path": "settings.cfg",
                "old": 'exclude_filter="tools/*, tests/*"',
                "new": 'exclude_filter="tools/*"',
            }]
        }

    monkeypatch.setattr(llm, "chat", always_ambiguous)
    out_dir = tmp_path / "out"
    monkeypatch.chdir(repo)
    rc = cli.main([
        "--base", base,
        "--head", head,
        "--allowed-globs", "settings.cfg", "tests/test_cfg.py",
        "--llm-url", "http://127.0.0.1:11434",
        "--llm-model", "dummy-model",
        "--out-dir", str(out_dir),
    ])
    report = (next(out_dir.glob("mark-verdict-*.md"))).read_text(encoding="utf-8")
    assert calls == 2
    assert rc == 1
    assert "VERDICT: WEAK" in report
    assert "no admissible mutant was run" in report


def test_no_disambiguation_retry_when_mutant_ran_and_survived(tmp_path: Path, monkeypatch):
    repo, base, head = _make_repeated_cfg_repo(tmp_path)
    calls = 0

    def surviving_mutant(prompt, schema, url, model, **kwargs):
        nonlocal calls
        calls += 1
        # Mutate preset.1 which test_cfg.py doesn't check -> valid mutant survives!
        return {
            "mutants": [{
                "path": "settings.cfg",
                "old": '[preset.1]\nname="Windows"\nexclude_filter="tools/*, tests/*"',
                "new": '[preset.1]\nname="Windows"\nexclude_filter="tools/*"',
            }]
        }

    monkeypatch.setattr(llm, "chat", surviving_mutant)
    out_dir = tmp_path / "out"
    monkeypatch.chdir(repo)
    rc = cli.main([
        "--base", base,
        "--head", head,
        "--allowed-globs", "settings.cfg", "tests/test_cfg.py",
        "--llm-url", "http://127.0.0.1:11434",
        "--llm-model", "dummy-model",
        "--out-dir", str(out_dir),
    ])
    report = (next(out_dir.glob("mark-verdict-*.md"))).read_text(encoding="utf-8")
    assert calls == 1
    assert rc == 1
    assert "VERDICT: WEAK" in report
    assert "survived" in report


def test_no_disambiguation_retry_for_non_uniqueness_invalid_reason(tmp_path: Path, monkeypatch):
    repo, base, head = _make_repeated_cfg_repo(tmp_path)
    calls = 0

    def bad_path_mutant(prompt, schema, url, model, **kwargs):
        nonlocal calls
        calls += 1
        return {
            "mutants": [{
                "path": "tests/test_cfg.py",
                "old": "assert 'tests/*' in cp['preset.0']['exclude_filter']",
                "new": "assert True",
            }]
        }

    monkeypatch.setattr(llm, "chat", bad_path_mutant)
    out_dir = tmp_path / "out"
    monkeypatch.chdir(repo)
    rc = cli.main([
        "--base", base,
        "--head", head,
        "--allowed-globs", "settings.cfg", "tests/test_cfg.py",
        "--llm-url", "http://127.0.0.1:11434",
        "--llm-model", "dummy-model",
        "--out-dir", str(out_dir),
    ])
    assert calls == 1
    assert rc == 1
