"""Regression tests for security, sandbox, observer, and hygiene audit fixes."""
from __future__ import annotations

import http.server
import os
import threading
import time
from unittest import mock

import pytest

from mark_skeptic import (
    godot_observer,
    java_observer,
    junit_observer,
    llm,
    mutants,
    proc,
    sandbox,
    unity_observer,
    unreal_observer,
)
from mark_skeptic.models import MutantSpec

# --- High 1 & Low 4: node_modules bwrap isolation in mutant/control slots + no nested bwrap ---


def test_slot_node_modules_manifest_propagates_and_clears(tmp_path):
    slot = tmp_path / "slot-0"
    slot.mkdir()
    real_nm = tmp_path / "real_nm"
    real_nm.mkdir()
    (slot / "node_modules").symlink_to(real_nm, target_is_directory=True)

    assert not sandbox.has_linked_node_modules_manifest(slot)
    assert sandbox.linked_node_modules(slot) == ()

    sandbox.record_slot_node_modules(slot, ("node_modules",))
    assert sandbox.has_linked_node_modules_manifest(slot)
    assert sandbox.linked_node_modules(slot) == ("node_modules",)
    assert sandbox.linked_node_modules_targets(slot) == (real_nm.resolve(),)

    wrapped = sandbox.readonly_node_modules_argv(slot, ["node", "--version"], bwrap_bin="/usr/bin/bwrap")
    assert wrapped is not None
    assert wrapped[0] == "/usr/bin/bwrap"
    assert "--ro-bind" in wrapped and str(real_nm.resolve()) in wrapped

    sandbox.clear_slot_node_modules(slot)
    assert not sandbox.has_linked_node_modules_manifest(slot)
    assert sandbox.linked_node_modules(slot) == ()


def test_proc_run_wraps_slot_manifest_and_avoids_nested_bwrap(tmp_path, monkeypatch):
    slot = tmp_path / "slot-1"
    slot.mkdir()
    real_nm = tmp_path / "real_nm"
    real_nm.mkdir()
    (slot / "node_modules").symlink_to(real_nm, target_is_directory=True)
    sandbox.record_slot_node_modules(slot, ("node_modules",))

    seen_cmds: list[list[str]] = []

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            seen_cmds.append(list(argv))
            self.returncode = 0
            self.pid = 999999

        def communicate(self, timeout=None):
            return ("ok", "")

    monkeypatch.setattr(proc.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)

    res = proc.run(["node", "-e", "1"], cwd=slot, timeout=5)
    assert res.ok
    assert seen_cmds[-1][0] == "/usr/bin/bwrap"

    # Low 4: never double-wrap when argv[0] is already bwrap.
    res_nested = proc.run(["/usr/bin/bwrap", "--unshare-all", "--", "/bin/true"], cwd=slot, timeout=5)
    assert res_nested.ok
    assert seen_cmds[-1] == ["/usr/bin/bwrap", "--unshare-all", "--", "/bin/true"]


def test_mutant_attempt_preserves_node_modules_manifest_in_copy(tmp_path, monkeypatch):
    work = tmp_path / "repo"
    work.mkdir()
    (work / ".git").mkdir()
    real_nm = tmp_path / "real_nm"
    real_nm.mkdir()
    (work / "node_modules").symlink_to(real_nm, target_is_directory=True)
    sandbox._record_linked_node_modules(work, ["node_modules"])
    (work / "app.py").write_text("x = 1\n", encoding="utf-8")

    observed_manifest: list[bool] = []

    def fake_run_tests(copy_dir, *args, **kwargs):
        observed_manifest.append(sandbox.has_linked_node_modules_manifest(copy_dir))
        from mark_skeptic.evidence import CaseRun
        return CaseRun(0, "ok", "pass", frozenset({"t1"}))

    monkeypatch.setattr(mutants, "run_tests", fake_run_tests)
    spec = MutantSpec("m1", "app.py", "x = 1", "x = 2")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    res = mutants._attempt(0, spec, work, scratch, "pytest", lambda: frozenset({"t1"}), 10)
    assert res.status == "survived"
    assert observed_manifest == [True]
    # Manifest is cleaned up after slot finishes.
    assert not sandbox.has_linked_node_modules_manifest(scratch / "slot-0")


# --- High 2: Reject symlinked production files in mutants.validate and mutants._attempt ---


def test_mutants_reject_symlinked_file_and_parent(tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")

    work = tmp_path / "work"
    work.mkdir()
    (work / "link.py").symlink_to(outside)
    (work / "pkg").symlink_to(outside_dir, target_is_directory=True)

    spec_file = MutantSpec("m1", "link.py", "x = 1", "x = 2")
    why_file = mutants.validate(spec_file, frozenset({"link.py"}), work, lambda p: frozenset({1}))
    assert "symlink" in why_file

    spec_dir = MutantSpec("m2", "pkg/mod.py", "x = 1", "x = 2")
    why_dir = mutants.validate(spec_dir, frozenset({"pkg/mod.py"}), work, lambda p: frozenset({1}))
    assert "symlink" in why_dir

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    res = mutants._attempt(0, spec_file, work, scratch, "pytest", lambda: frozenset({"t1"}), 10)
    assert res.status == "error"
    assert "symlink" in res.detail
    assert outside.read_text(encoding="utf-8") == "x = 1\n"


# --- High 3: Reject symlinks in Unreal writable bind dirs ---


def test_unreal_rejects_symlinked_writable_project_dir(tmp_path, monkeypatch):
    outside = tmp_path / "outside_inter"
    outside.mkdir()
    work = tmp_path / "proj"
    work.mkdir()
    (work / "Intermediate").symlink_to(outside, target_is_directory=True)

    engine = tmp_path / "ue"
    for rel in (
        "Engine/Build/Build.version",
        "Engine/Build/BatchFiles/Linux/Build.sh",
        "Engine/Binaries/Linux/UnrealEditor-Cmd",
    ):
        p = engine / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("stub", encoding="utf-8")

    with pytest.raises(ValueError, match="unsafe writable project dir: Intermediate"):
        unreal_observer.build_bwrap_argv(
            bwrap_bin="/usr/bin/bwrap",
            engine_dir=engine,
            work=work,
            scratch=tmp_path / "s",
            out_dir=tmp_path / "o",
            etc_dir=tmp_path / "e",
            inner_cmd=["/bin/true"],
        )

    monkeypatch.setattr(unreal_observer, "require_bwrap", lambda: "/usr/bin/bwrap")
    run_res = unreal_observer.observe(work, "/bin/true", 10, engine_dir=str(engine))
    assert run_res.outcome == "incomplete"
    assert "Intermediate" in run_res.out


# --- High 4: Reject symlinked / out-of-root XML reports in junit/java/godot/unity ---


def test_observers_skip_symlinked_xmls_and_never_unlink_external(tmp_path):
    outside = tmp_path / "host_secret.xml"
    outside.write_text("<testsuite name='s' tests='1'><testcase name='t'/></testsuite>", encoding="utf-8")
    outside_dir = tmp_path / "host_dir"
    outside_dir.mkdir()
    outside_dir_xml = outside_dir / "nested.xml"
    outside_dir_xml.write_text("<testsuite name='s' tests='1'><testcase name='t'/></testsuite>", encoding="utf-8")

    work = tmp_path / "work"
    # JUnit dir
    jdir = work / "reports_j"
    jdir.mkdir(parents=True)
    (jdir / "evil.xml").symlink_to(outside)
    (jdir / "evil_sub").symlink_to(outside_dir, target_is_directory=True)
    assert junit_observer.discover_xmls_in_dirs([jdir], root=work) == []
    junit_observer.clean_xmls([jdir / "evil.xml", outside], root=work)
    assert outside.exists()
    assert outside_dir_xml.exists()

    # Java standard report dir
    java_dir = work / "build" / "test-results" / "test"
    java_dir.mkdir(parents=True)
    (java_dir / "evil.xml").symlink_to(outside)
    assert java_observer.discover_report_xmls(work) == []
    java_observer.clean_reports(work)
    assert outside.exists()

    # Godot reports dir
    gd_rep = work / "reports" / "report_1"
    gd_rep.mkdir(parents=True)
    (gd_rep / "results.xml").symlink_to(outside)
    (work / "reports" / "report_2").symlink_to(outside_dir, target_is_directory=True)
    assert godot_observer._discover_godot_xmls(work, ()) == []

    # Unity snapshot
    unity_dir = work / "unity_out"
    unity_dir.mkdir(parents=True)
    (unity_dir / "evil.xml").symlink_to(outside)
    (unity_dir / "evil_sub").symlink_to(outside_dir, target_is_directory=True)
    assert unity_observer._snapshot_xmls((unity_dir,), skip_dirs=frozenset()) == {}


# --- Medium 2 & 3: XXE guard and bounded XML reads in junit_observer ---


def test_junit_rejects_doctype_and_entity():
    doctype_xml = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE testsuite [<!ENTITY xxe "boom">]>'
        b'<testsuite name="s" tests="1"><testcase name="t"/></testsuite>'
    )
    res = junit_observer.classify_junit_xml(0, "", [("a.xml", doctype_xml)])
    assert res.outcome == "incomplete"

    entity_xml = b'<!entity x "y"><testsuite name="s" tests="1"><testcase name="t"/></testsuite>'
    res2 = junit_observer.classify_junit_xml(0, "", [("b.xml", entity_xml)])
    assert res2.outcome == "incomplete"


def test_junit_bounded_read_rejects_oversized_xml(tmp_path, monkeypatch):
    work = tmp_path / "work"
    rep = work / "junit"
    rep.mkdir(parents=True)
    monkeypatch.setattr(junit_observer, "_LIMIT", 64)
    big_path = str(rep / "big.xml")
    py_code = f'from pathlib import Path; Path({big_path!r}).write_bytes(b"<testsuite>" + b"a"*200 + b"</testsuite>")'
    cmd = f"python3 -c {py_code!r}"
    res = junit_observer.observe(work, cmd, timeout=10, junit_dir="junit")
    assert res.outcome == "incomplete"


# --- Medium 4: Kill child process groups on timeout ---


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_proc_run_kills_process_group_on_timeout(tmp_path):
    pid_file = tmp_path / "child.pid"
    cmd = [
        "sh",
        "-c",
        f"sleep 30 & echo $! > {str(pid_file)!r}; sleep 30",
    ]
    res = proc.run(cmd, cwd=tmp_path, timeout=0.3)
    assert res.timed_out
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Give kernel a brief moment to reap the SIGKILLed descendant.
    dead = False
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            dead = True
            break
        time.sleep(0.05)
    assert dead, f"descendant pid {child_pid} survived timeout"


# --- Low 2: llm.py no-redirect opener ---


def test_llm_blocks_http_redirects():
    redirected_to_second = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path == "/v1/chat/completions":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leaked")
                self.end_headers()
            else:
                redirected_to_second.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/v1"
        with pytest.raises(llm.LlmError) as ei:
            llm.chat("hi", {"type": "object"}, url, "m", api_key="top-secret", retries=0)
        assert ei.value.code == "llm_transport"
        assert "302" in ei.value.detail
        assert redirected_to_second == []
    finally:
        srv.shutdown()
        srv.server_close()


# --- Low 3: sandbox.prepare passes hardened git config on clone ---


def test_sandbox_clone_disables_hooks_and_fsmonitor(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    assert proc.git(src, "init", "-q").ok
    (src / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert proc.git(src, "add", "a.py").ok
    assert proc.git(src, "commit", "-q", "-m", "init").ok
    base = proc.git(src, "rev-parse", "HEAD").out.strip()
    (src / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert proc.git(src, "commit", "-q", "-am", "change").ok
    head = proc.git(src, "rev-parse", "HEAD").out.strip()

    seen_clone: list[list[str]] = []
    real_run = sandbox.run

    def spy_run(cmd, *args, **kwargs):
        if "clone" in cmd:
            seen_clone.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    root = sandbox.make_root(tmp_path)
    try:
        with mock.patch.object(sandbox, "run", side_effect=spy_run):
            _, ident = sandbox.prepare(src, base, root, head=head)
        assert ident.ok
        assert len(seen_clone) == 1
        clone_cmd = seen_clone[0]
        assert "-c" in clone_cmd
        assert "core.hooksPath=/dev/null" in clone_cmd
        assert "core.fsmonitor=false" in clone_cmd
    finally:
        sandbox.remove_root(root)
