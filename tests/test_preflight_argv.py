"""Argv-token detection of competing test runs, using a fake /proc tree (no processes spawned)."""
from __future__ import annotations

import os

import pytest

from mark_skeptic import preflight

GATE = preflight.GATE_SCRIPT

POSITIVE = [
    ["pytest", "-q"],
    ["/opt/u/.venv/bin/pytest"],
    ["py.test", "tests"],
    ["python3", "-m", "pytest", "-q"],
    ["python", "-m", "pytest"],
    ["/usr/bin/python3.12", "-u", "-m", "pytest"],
    ["python3", "-W", "ignore", "-m", "pytest"],
    ["python3", "/opt/u/.venv/bin/pytest", "-q"],
    ["python3", "-m", "tox"],
    ["tox", "-e", "py"],
    ["bash", GATE],
    ["bash", "-e", "tools/" + GATE],
    ["dash", GATE],
    ["zsh", "tools/" + GATE],
    ["bash", "--", GATE],
    [GATE, "--verify-pass"],
    ["python3", "-mpytest", "-q"],
    ["python3", "-um", "pytest"],
    ["python", "--", "pytest"],
    ["/bin/sh", "./" + GATE, "--verify-pass"],
]

NEGATIVE = [
    [],
    [""],
    ["grok", "--prompt", "please run python3 -m pytest now"],
    ["opencode", "run", "fix it and run pytest"],
    ["vim", "pytest.ini"],
    ["grep", "-r", "pytest", "."],
    ["rg", "python -m pytest"],
    ["node", "pytest"],
    ["cat", "pytest"],
    ["python3", "-c", "import pytest"],
    ["python3", "-c", "pytest"],
    ["python3", "script.py", "-m", "pytest"],
    ["python3", "-m", "unittest"],
    ["pythonista", "-m", "pytest"],
    ["bash", "-c", "python3 -m pytest -q"],
    ["bash", "-lc", "bash " + GATE],
    ["python3", "-Bc", "pytest"],
    ["dash", "-c", GATE],
    ["zsh", "-c", "pytest -q"],
    ["bash", "deploy.sh", GATE],
    ["make", "test"],
]


# GitHub issue 2: attached and combined Python short options, judged by their argument boundaries.
COMPACT_POSITIVE = [
    ["python3", "-mpytest"],
    ["python3", "-Impytest"],
    ["python3", "-BImpytest"],
    ["python3", "-uImpytest", "-q"],
    ["python3", "-Im", "pytest"],
    ["python3", "-Wignore", "-m", "pytest"],
    ["python3", "-Wignore", "-mpytest"],
    ["python3", "-Xutf8", "-Impytest"],
    ["python3", "-X", "utf8", "-BImpytest"],
    ["python3", "-Wignore", "pytest"],  # -W takes ignore; pytest is the script Python runs
    ["python3", "-Imtox"],
]

COMPACT_NEGATIVE = [
    ["python3", "-cpass", "pytest"],
    ["python3", "-ucpass", "pytest"],
    ["python3", "-Icpass", "pytest"],
    ["python3", "-Bcpass", "pytest"],
    ["python3", "-cpytest"],
    ["python3", "-Wignore", "-c", "pytest"],
    ["python3", "-Xutf8", "script.py", "pytest"],
    ["python3", "-Xutf8", "-c", "import pytest"],
    ["python3", "-Impytest.py"],
    ["python3", "-Im", "unittest"],
    ["python3", "-Imscript", "pytest"],
]


@pytest.mark.parametrize("argv", COMPACT_POSITIVE)
def test_compact_python_options_running_pytest_are_recognised(argv):
    assert preflight.is_test_invocation(argv) is True


@pytest.mark.parametrize("argv", COMPACT_NEGATIVE)
def test_compact_python_options_with_program_text_are_ignored(argv):
    assert preflight.is_test_invocation(argv) is False


@pytest.mark.parametrize("argv", POSITIVE)
def test_real_test_invocations_are_recognised(argv):
    assert preflight.is_test_invocation(argv) is True


@pytest.mark.parametrize("argv", NEGATIVE)
def test_unrelated_processes_mentioning_pytest_are_ignored(argv):
    assert preflight.is_test_invocation(argv) is False


def fake_proc(root, table):
    """table: pid -> (ppid, argv)."""
    for pid, (ppid, argv) in table.items():
        d = root / str(pid)
        d.mkdir(parents=True)
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + (b"\0" if argv else b""))
        # "pid (comm) state ppid ..."; comm deliberately contains a ')' and a space.
        (d / "stat").write_text(f"{pid} (x) y) S {ppid} {pid} 0 0 -1 0\n")
    (root / "cpuinfo").write_text("")
    return root


def test_competing_pids_reads_argv_tokens_and_skips_self_and_ancestors(tmp_path):
    me = os.getpid()
    table = {
        1: (0, ["/sbin/init"]),
        100: (1, ["grok", "agent session"]),          # ancestor (grandparent)
        200: (100, ["bash"]),                          # ancestor (parent)
        me: (200, ["python3", "-m", "pytest"]),        # self, even though it is pytest
        300: (200, ["python3", "-m", "pytest", "-q"]),  # sibling real run
        301: (200, ["grok", "run", "python3 -m pytest"]),
        302: (200, ["opencode", "please", "run", "pytest"]),
        303: (200, ["vim", "test_pytest.py"]),
        304: (200, ["bash", "-c", "python3 -m pytest"]),
        305: (200, ["pytest", "tests"]),
        306: (200, ["bash", "tools/" + GATE]),
        307: (1, []),                                  # kernel thread
        308: (100, ["python3", "-m", "pytest"]),       # child of ancestor, not ancestor: counts
    }
    root = fake_proc(tmp_path / "proc", table)
    assert preflight.competing_pids(root) == (300, 305, 306, 308)


def test_competing_pids_ancestor_pytest_is_not_competing(tmp_path):
    me = os.getpid()
    root = fake_proc(tmp_path / "proc", {
        1: (0, ["init"]),
        50: (1, ["python3", "-m", "pytest"]),
        me: (50, ["python3", "-c", "x"]),
    })
    assert preflight.competing_pids(root) == ()


def test_live_competing_pids_excludes_this_pytest_process():
    assert os.getpid() not in preflight.competing_pids()


def test_explicit_patterns_keep_regex_meaning(tmp_path):
    root = fake_proc(tmp_path / "proc", {
        1: (0, ["init"]),
        900: (1, ["myrunner", "--fast"]),
        901: (1, ["grok", "myrunner"]),
        902: (1, ["pytest", "-q"]),
    })
    assert preflight.competing_pids(root, [r"^myrunner( |$)"]) == (900,)
    # Default detection ignores myrunner and still finds the real pytest run.
    assert preflight.competing_pids(root) == (902,)


def test_no_proc_falls_back_to_pgrep(monkeypatch, tmp_path):
    calls = []

    class R:
        stdout = "4242\n" + str(os.getpid()) + "\n"

    def fake_run(argv, **kw):
        calls.append(argv)
        return R()
    monkeypatch.setattr(preflight.subprocess, "run", fake_run)
    assert preflight.competing_pids(tmp_path / "missing") == (4242,)
    assert calls and all(c[:2] == ["pgrep", "-f"] for c in calls)
