"""Bounded preflight wait with a fake clock: zero real sleeping."""
from __future__ import annotations

import pytest

from mark_skeptic import preflight


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    def boom(_):
        raise AssertionError("real sleep called")
    # Preflight sleeps only through its injectable hook; subprocess internals may still poll.
    monkeypatch.setattr(preflight, "SLEEP", boom)


def probe_sequence(*seq):
    calls = list(seq)

    def probe():
        return calls.pop(0) if len(calls) > 1 else calls[0]
    return probe


def test_clears_on_retry_and_proceeds():
    clock = FakeClock()
    probe = probe_sequence((41,), (41,), ())
    assert preflight.check(0.1, path="/", wait_s=180, poll_s=5, probe=probe,
                           sleep=clock.sleep, monotonic=clock.monotonic) == ""
    assert clock.sleeps == [5, 5]


def test_blocks_cleanly_after_timeout():
    clock = FakeClock()
    why = preflight.check(0.1, wait_s=180, poll_s=5, probe=lambda: (41, 42),
                          sleep=clock.sleep, monotonic=clock.monotonic)
    assert why == "competing test process(es) still running after 180s: 41, 42"
    assert sum(clock.sleeps) == pytest.approx(180)
    assert len(clock.sleeps) == 36


def test_last_poll_is_capped_by_remaining_time():
    clock = FakeClock()
    preflight.check(0.1, wait_s=12, poll_s=5, probe=lambda: (7,), sleep=clock.sleep, monotonic=clock.monotonic)
    assert clock.sleeps == [5, 5, 2]


def test_tmp_full_fails_immediately_without_probing_or_waiting():
    clock = FakeClock()

    def probe():
        raise AssertionError("probe must not run when scratch is full")
    why = preflight.check(0.95, wait_s=180, probe=probe, sleep=clock.sleep, monotonic=clock.monotonic)
    assert "95% full" in why
    assert clock.sleeps == []


def test_direct_pids_and_zero_wait_never_sleep():
    clock = FakeClock()
    assert preflight.check(0.1, (9,), wait_s=180, sleep=clock.sleep) == "competing test process(es): 9"
    assert preflight.check(0.1, (), sleep=clock.sleep) == ""
    assert preflight.check(0.1, wait_s=0, probe=lambda: (9,), sleep=clock.sleep,
                           monotonic=clock.monotonic) == "competing test process(es): 9"
    assert clock.sleeps == []


def test_unmeasurable_scratch_fails_closed(tmp_path):
    assert "cannot measure" in preflight.check(path=tmp_path / "missing", pids=())


def test_competing_pids_excludes_self():
    import os
    assert os.getpid() not in preflight.competing_pids()


def test_cli_tmp_full_exits_3_fast(bugfix_repo, run_cli, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(preflight, "tmp_used_fraction", lambda path="/tmp": 0.99)
    monkeypatch.setattr(preflight, "competing_pids", lambda *a: (_ for _ in ()).throw(AssertionError("probed")))
    monkeypatch.setattr(preflight, "SLEEP", clock.sleep)
    repo, base, head = bugfix_repo
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", "--max-tmp-used", "0.8",
                              head=head, competing=True)
    assert rc == 3, out
    assert "99% full" in report and "VERDICT: ERROR" in report
    assert clock.sleeps == []


def test_cli_competing_run_times_out_with_exit_3(bugfix_repo, run_cli, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(preflight, "competing_pids", lambda *a: (4242,))
    monkeypatch.setattr(preflight, "SLEEP", clock.sleep)
    monkeypatch.setattr(preflight, "MONOTONIC", clock.monotonic)
    repo, base, head = bugfix_repo
    rc, out, report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", "--preflight-wait", "30",
                              head=head, competing=True)
    assert rc == 3, out
    assert "still running after 30s: 4242" in report
    assert sum(clock.sleeps) == pytest.approx(30)


def test_cli_competing_run_clears_then_verifies(bugfix_repo, run_cli, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(preflight, "competing_pids", probe_sequence((4242,), ()))
    monkeypatch.setattr(preflight, "SLEEP", clock.sleep)
    monkeypatch.setattr(preflight, "MONOTONIC", clock.monotonic)
    repo, base, head = bugfix_repo
    rc, out, _report = run_cli(repo, base, "--no-llm", "--allow-deterministic-only", head=head, competing=True)
    assert rc == 0, out
    assert clock.sleeps == [5]
