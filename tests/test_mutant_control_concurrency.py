"""Regression tests for mutant control-run serialization, retry, diagnostics, and worker defaults."""
from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

import pytest

from mark_skeptic import cli, mutants
from mark_skeptic.evidence import CaseRun
from mark_skeptic.models import MutantSpec


def _make_git_work(tmp_path: Path) -> tuple[Path, str]:
    import subprocess

    work = tmp_path / "repo"
    work.mkdir()
    git_cfg = [
        "git", "-c", "user.name=test", "-c", "user.email=test@localhost",
        "-c", "commit.gpgsign=false",
    ]
    subprocess.run([*git_cfg, "init", "-q"], cwd=work, check=True)
    (work / "calc.py").write_text("def calc(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run([*git_cfg, "add", "calc.py"], cwd=work, check=True)
    subprocess.run([*git_cfg, "commit", "-q", "-m", "base"], cwd=work, check=True)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, check=True, capture_output=True, text=True).stdout.strip()
    (work / "calc.py").write_text(
        "def calc(a, b):\n    x = a + b\n    y = x + 1\n    return y + 2\n",
        encoding="utf-8",
    )
    subprocess.run([*git_cfg, "add", "calc.py"], cwd=work, check=True)
    subprocess.run([*git_cfg, "commit", "-q", "-m", "head"], cwd=work, check=True)
    return work, base


def _three_specs() -> list[MutantSpec]:
    return [
        MutantSpec("m1", "calc.py", "x = a + b", "x = a - b"),
        MutantSpec("m2", "calc.py", "y = x + 1", "y = x - 1"),
        MutantSpec("m3", "calc.py", "return y + 2", "return y - 2"),
    ]


def test_control_run_never_overlaps_parallel_mutant_slots(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)
    lock = threading.Lock()
    active_mutants = 0
    control_saw_active = 0
    control_calls = 0
    all_started = threading.Event()
    started = 0

    def fake_run_tests(slot_dir, *_args, **_kwargs):
        nonlocal active_mutants, control_saw_active, control_calls, started
        if slot_dir.name == "unmodified":
            with lock:
                control_calls += 1
                control_saw_active = max(control_saw_active, active_mutants)
            return CaseRun(0, "", "pass", frozenset({"t1", "t2"}))
        with lock:
            active_mutants += 1
            started += 1
            if started == 3:
                all_started.set()
        try:
            all_started.wait(timeout=2.0)
            # Keep slots 1 and 2 busy briefly after slot 0 returns so an in-pool control call would overlap them.
            if slot_dir.name != "slot-0":
                time.sleep(0.15)
            return CaseRun(1, "", "assertion", frozenset({"t1", "t2"}))
        finally:
            with lock:
                active_mutants -= 1

    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    res = mutants.run_mutants(
        _three_specs(), ("calc.py",), work, tmp_path / "scratch", "pytest", base,
        mutant_workers=3,
    )
    assert [r.status for r in res] == ["killed", "killed", "killed"]
    assert control_calls == 1
    assert control_saw_active == 0


def test_failed_control_run_retries_in_serial_pass_without_poisoning(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)
    control_calls = 0

    def fake_run_tests(slot_dir, *_args, **_kwargs):
        nonlocal control_calls
        if slot_dir.name == "unmodified":
            control_calls += 1
            if control_calls == 1:
                return CaseRun(8, "transient failure", "incomplete", frozenset())
            return CaseRun(0, "", "pass", frozenset({"t1"}))
        return CaseRun(1, "", "assertion", frozenset({"t1"}))

    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    res = mutants.run_mutants(
        _three_specs(), ("calc.py",), work, tmp_path / "scratch", "pytest", base,
        mutant_workers=3,
    )
    assert [r.status for r in res] == ["killed", "killed", "killed"]
    assert control_calls == 2


def test_persistent_control_failure_reports_rc_and_outcome_and_caps_retries(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)
    control_calls = 0

    def fake_run_tests(slot_dir, *_args, **_kwargs):
        nonlocal control_calls
        if slot_dir.name == "unmodified":
            control_calls += 1
            return CaseRun(124, "timed out", "incomplete", frozenset())
        return CaseRun(1, "", "assertion", frozenset({"t1"}))

    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    res = mutants.run_mutants(
        _three_specs(), ("calc.py",), work, tmp_path / "scratch", "pytest", base,
        mutant_workers=3,
    )
    assert [r.status for r in res] == ["error", "error", "error"]
    for r in res:
        assert "unmodified control run did not pass" in r.detail
        assert "rc=124" in r.detail
        assert "incomplete" in r.detail
    assert control_calls == 2


def test_control_run_oserror_returns_clean_error_result(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)
    real_copytree = shutil.copytree

    def flaky_copytree(src, dst, *args, **kwargs):
        if Path(dst).name == "unmodified":
            raise OSError("disk full")
        return real_copytree(src, dst, *args, **kwargs)

    def fake_run_tests(slot_dir, *_args, **_kwargs):
        return CaseRun(1, "", "assertion", frozenset({"t1"}))

    monkeypatch.setattr(shutil, "copytree", flaky_copytree)
    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    res = mutants.run_mutants(
        _three_specs()[:1], ("calc.py",), work, tmp_path / "scratch", "pytest", base,
        mutant_workers=1,
    )
    assert len(res) == 1
    assert res[0].status == "error"
    assert "unmodified control run did not pass" in res[0].detail
    assert "OSError" in res[0].detail


def test_control_run_empty_cases_on_ok_reports_no_cases_recorded(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)

    def fake_run_tests(slot_dir, *_args, **_kwargs):
        if slot_dir.name == "unmodified":
            return CaseRun(0, "", "pass", frozenset())
        return CaseRun(1, "", "assertion", frozenset({"t1"}))

    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    res = mutants.run_mutants(
        _three_specs()[:1], ("calc.py",), work, tmp_path / "scratch", "pytest", base,
        mutant_workers=1,
    )
    assert res[0].status == "error"
    assert "unmodified control run did not pass" in res[0].detail
    assert "no cases recorded" in res[0].detail


@pytest.mark.parametrize("runner,expected", [
    ("unity", 1),
    ("unreal", 1),
    ("pytest", 4),
    ("node", 4),
    ("java", 4),
    ("godot", 4),
    ("ctest", 4),
    ("junit", 4),
    ("tap", 4),
    ("generic", 4),
])
def test_default_mutant_workers_by_runner(runner, expected):
    assert mutants.default_mutant_workers(runner) == expected


def test_unity_defaults_to_serial_and_allows_explicit_override(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)
    assert cli.build_parser().parse_args(["--base", "HEAD"]).mutant_workers is None

    def measure(explicit_workers):
        lock = threading.Lock()
        active = 0
        max_active = 0
        control_saw_active = 0
        barrier = threading.Barrier(2) if explicit_workers == 2 else None

        def fake_run_tests(slot_dir, *_args, **_kwargs):
            nonlocal active, max_active, control_saw_active
            if slot_dir.name == "unmodified":
                with lock:
                    control_saw_active = max(control_saw_active, active)
                return CaseRun(0, "", "pass", frozenset({"t1"}))
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                if barrier is not None and slot_dir.name in ("slot-0", "slot-1"):
                    barrier.wait(timeout=2.0)
                else:
                    time.sleep(0.05)
                return CaseRun(1, "", "assertion", frozenset({"t1"}))
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
        kwargs = {} if explicit_workers is None else {"mutant_workers": explicit_workers}
        res = mutants.run_mutants(
            _three_specs(), ("calc.py",), work, tmp_path / f"scratch-{explicit_workers}", "unity test .", base,
            runner="unity", **kwargs,
        )
        assert [r.status for r in res] == ["killed", "killed", "killed"]
        return max_active, control_saw_active

    default_max, default_ctrl = measure(None)
    assert default_max == 1
    assert default_ctrl == 0

    override_max, override_ctrl = measure(2)
    assert override_max == 2
    assert override_ctrl == 0


def test_lazy_control_not_run_when_all_mutants_survive(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)
    control_calls = 0

    def fake_run_tests(slot_dir, *_args, **_kwargs):
        nonlocal control_calls
        if slot_dir.name == "unmodified":
            control_calls += 1
            return CaseRun(0, "", "pass", frozenset({"t1"}))
        return CaseRun(0, "", "pass", frozenset({"t1"}))

    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    res = mutants.run_mutants(
        _three_specs()[:2], ("calc.py",), work, tmp_path / "scratch", "pytest", base,
        mutant_workers=2,
    )
    assert [r.status for r in res] == ["survived", "survived"]
    assert control_calls == 0


def test_killed_mutant_not_retried_while_survivor_is_retried(tmp_path, monkeypatch):
    work, base = _make_git_work(tmp_path)
    slot_calls: dict[str, int] = {}

    def fake_run_tests(slot_dir, *_args, **_kwargs):
        slot_calls[slot_dir.name] = slot_calls.get(slot_dir.name, 0) + 1
        if slot_dir.name == "unmodified":
            return CaseRun(0, "", "pass", frozenset({"t1"}))
        if slot_dir.name == "slot-0":
            return CaseRun(1, "", "assertion", frozenset({"t1"}))
        return CaseRun(0, "", "pass", frozenset({"t1"}))

    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    res = mutants.run_mutants(
        _three_specs()[:2], ("calc.py",), work, tmp_path / "scratch", "pytest", base,
        mutant_workers=2,
    )
    assert [r.status for r in res] == ["killed", "survived"]
    assert slot_calls["slot-0"] == 1
    assert slot_calls["slot-1"] == 2
    assert slot_calls["unmodified"] == 1
