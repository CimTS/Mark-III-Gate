"""Unit, boundary, confinement, and end-to-end tests for the Unreal Engine 5.9 observer.

New modules are loaded via importlib after asserting presence so red-first runs on base
revisions fail cleanly with AssertionError rather than a collection-time ImportError.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mark_skeptic import cli, mutants, scope
from mark_skeptic.models import MutantSpec

PASS_MARKER = "**** TEST COMPLETE. EXIT CODE: 0 ****"
FAIL_MARKER = "**** TEST COMPLETE. EXIT CODE: -1 ****"


def _load_unreal_observer():
    assert importlib.util.find_spec("mark_skeptic.unreal_observer") is not None, (
        "mark_skeptic.unreal_observer module is missing"
    )
    return importlib.import_module("mark_skeptic.unreal_observer")


def _pass_payload() -> dict:
    return {
        "devices": [
            {
                "deviceName": "test-host",
                "instance": "01A29A4C43CE7703A59015F60DEB7508",
                "instanceName": "test-host-1",
                "platform": "LinuxEditor",
                "oSVersion": "GenericLinuxVersion 6.8",
                "model": "Default",
                "gPU": "UnknownVendor",
                "cPUModel": "Test CPU",
                "rAMInGB": 32,
                "renderMode": "SM6",
                "rHI": "",
                "appInstanceLog": "",
            }
        ],
        "reportCreatedOn": "2026.12.21-20.30.31",
        "succeeded": 1,
        "succeededWithWarnings": 0,
        "failed": 0,
        "notRun": 0,
        "inProcess": 0,
        "totalDuration": 0.0080769509077072144,
        "comparisonExported": False,
        "comparisonExportDirectory": "",
        "tests": [
            {
                "testDisplayName": "Pass",
                "fullTestPath": "FactoryProbe.Stamina.Pass",
                "tags": [],
                "state": "Success",
                "deviceInstance": ["01A29A4C43CE7703A59015F60DEB7508"],
                "duration": 0.0080769509077072144,
                "dateTime": "2026.12.21-20.30.31",
                "entries": [],
                "warnings": 0,
                "errors": 0,
                "artifacts": [],
            }
        ],
    }


def _fail_payload() -> dict:
    return {
        "devices": [
            {
                "deviceName": "test-host",
                "instance": "01A29A4C74A67017B320DDAC2B94A551",
                "instanceName": "test-host-1",
                "platform": "LinuxEditor",
                "oSVersion": "GenericLinuxVersion 6.8",
                "model": "Default",
                "gPU": "UnknownVendor",
                "cPUModel": "Test CPU",
                "rAMInGB": 32,
                "renderMode": "SM6",
                "rHI": "",
                "appInstanceLog": "",
            }
        ],
        "reportCreatedOn": "2026.12.21-20.30.42",
        "succeeded": 0,
        "succeededWithWarnings": 0,
        "failed": 1,
        "notRun": 0,
        "inProcess": 0,
        "totalDuration": 0.008114861324429512,
        "comparisonExported": False,
        "comparisonExportDirectory": "",
        "tests": [
            {
                "testDisplayName": "ControlledFail",
                "fullTestPath": "FactoryProbe.Stamina.ControlledFail",
                "tags": [],
                "state": "Fail",
                "deviceInstance": ["01A29A4C74A67017B320DDAC2B94A551"],
                "duration": 0.008114861324429512,
                "dateTime": "2026.12.21-20.30.42",
                "entries": [
                    {
                        "event": {
                            "type": "Error",
                            "message": "Expected 'exact_cost_stamina' to be 25, but it was 0.",
                            "context": "",
                            "artifact": "00000000000000000000000000000000",
                        },
                        "filename": "/work/Source/FactoryProbe/Private/Tests/StaminaAutomation.cpp",
                        "lineNumber": 49,
                        "timestamp": "2026.12.21-20.30.42",
                    }
                ],
                "warnings": 0,
                "errors": 1,
                "artifacts": [],
            }
        ],
    }


def _make_fake_engine(root: Path, editor_script: str = "#!/bin/sh\nexit 0\n") -> Path:
    eng = root / "fake-ue"
    (eng / "Engine" / "Build" / "BatchFiles" / "Linux").mkdir(parents=True, exist_ok=True)
    (eng / "Engine" / "Binaries" / "Linux").mkdir(parents=True, exist_ok=True)
    (eng / "Engine" / "Build" / "Build.version").write_text('{"MajorVersion": 5, "MinorVersion": 9}\n')
    build_sh = eng / "Engine" / "Build" / "BatchFiles" / "Linux" / "Build.sh"
    build_sh.write_text("#!/bin/sh\nexit 0\n")
    build_sh.chmod(0o755)
    editor = eng / "Engine" / "Binaries" / "Linux" / "UnrealEditor-Cmd"
    editor.write_text(editor_script)
    editor.chmod(0o755)
    return eng


# ---------- Registration & CLI surface ----------


def test_unreal_runner_registered_and_cli_flag():
    assert "unreal" in cli.RUNNERS
    parser = cli.build_parser()
    ns = parser.parse_args(["--base", "HEAD", "--runner", "unreal", "--engine-dir", "/opt/fake-ue"])
    assert ns.runner == "unreal"
    assert ns.engine_dir == "/opt/fake-ue"
    assert cli.select_runner("unreal", ("Source/Proj/Rules/Stamina.cpp",), "cmd") == "unreal"
    assert cli.select_runner("auto", ("Source/Proj/Rules/Stamina.cpp",), "cmd", engine_dir="/opt/fake-ue") == "unreal"
    assert scope.is_test_file("Source/FactoryProbe/Private/Tests/StaminaAutomation.cpp", multilang=True)
    assert scope.is_test_file("tests/core/test_stamina.cpp", multilang=True)
    assert not scope.is_test_file("Source/FactoryProbe/Rules/Stamina.cpp", multilang=True)


# ---------- Report reader tests ----------


def test_read_unreal_report_utf8_bom_and_boundaries(tmp_path: Path):
    obs = _load_unreal_observer()
    out_root = tmp_path / "out"
    auto_dir = out_root / "automation"
    auto_dir.mkdir(parents=True)

    raw_bytes = b"\xef\xbb\xbf" + json.dumps(_pass_payload()).encode("utf-8")
    report_path = auto_dir / "index.json"
    report_path.write_bytes(raw_bytes)

    parsed = obs.read_unreal_report(report_path, root=out_root)
    assert parsed is not None
    assert parsed["succeeded"] == 1
    assert parsed["tests"][0]["fullTestPath"] == "FactoryProbe.Stamina.Pass"

    # Missing file -> None
    assert obs.read_unreal_report(auto_dir / "missing.json", root=out_root) is None

    # Exact mtime floor boundary
    mtime_ns = report_path.stat().st_mtime_ns
    assert obs.read_unreal_report(report_path, floor_ns=mtime_ns, root=out_root) is not None
    assert obs.read_unreal_report(report_path, floor_ns=mtime_ns + 1, root=out_root) is None

    # Exact size boundary + default 16 MiB cap
    assert obs.MAX_REPORT_BYTES == 16 * 1024 * 1024
    assert obs.read_unreal_report(report_path, max_bytes=len(raw_bytes), root=out_root) is not None
    assert obs.read_unreal_report(report_path, max_bytes=len(raw_bytes) - 1, root=out_root) is None

    # Symlink rejected
    link_path = auto_dir / "link.json"
    link_path.symlink_to(report_path)
    assert obs.read_unreal_report(link_path, root=out_root) is None

    # Path traversal outside root rejected
    outside = tmp_path / "outside.json"
    outside.write_bytes(raw_bytes)
    traversal = auto_dir / ".." / ".." / "outside.json"
    assert obs.read_unreal_report(traversal, root=out_root) is None

    # Invalid JSON rejected
    bad_json = auto_dir / "bad.json"
    bad_json.write_bytes(b"{not-json")
    assert obs.read_unreal_report(bad_json, root=out_root) is None

    # Duplicate JSON keys rejected (top-level and nested)
    dup_json = auto_dir / "dup.json"
    dup_json.write_bytes(b'{"succeeded": 1, "succeeded": 0}')
    assert obs.read_unreal_report(dup_json, root=out_root) is None

    # Non-dict JSON rejected
    list_json = auto_dir / "list.json"
    list_json.write_bytes(b"[1, 2, 3]")
    assert obs.read_unreal_report(list_json, root=out_root) is None


# ---------- Classification & triple-check tests ----------


def test_classify_pass_and_genuine_fail_fixtures():
    obs = _load_unreal_observer()
    res_pass = obs.classify_unreal_report(0, f"LogAutomation: ok\n{PASS_MARKER}\n", _pass_payload())
    assert res_pass.ok
    assert res_pass.rc == 0
    assert res_pass.outcome == "pass"
    assert len(res_pass.cases) == 1

    for rc in (1, 255):
        res_fail = obs.classify_unreal_report(rc, f"LogAutomation: fail\n{FAIL_MARKER}\n", _fail_payload())
        assert not res_fail.ok
        assert res_fail.rc == rc
        assert res_fail.outcome == "assertion"
        assert len(res_fail.cases) == 1


def test_classify_triple_check_and_crash_rejections():
    obs = _load_unreal_observer()

    # nomatch: exit 255 + missing report
    nomatch = obs.classify_unreal_report(255, f"Error: No automation tests matched\n{FAIL_MARKER}\n", None)
    assert nomatch.outcome == "incomplete"

    # Missing completion markers
    assert obs.classify_unreal_report(0, "no marker here", _pass_payload()).outcome == "incomplete"
    assert obs.classify_unreal_report(255, "no marker here", _fail_payload()).outcome == "incomplete"
    # Wrong marker for rc
    assert obs.classify_unreal_report(0, FAIL_MARKER, _pass_payload()).outcome == "incomplete"
    assert obs.classify_unreal_report(255, PASS_MARKER, _fail_payload()).outcome == "incomplete"
    # rc/report mismatch
    assert obs.classify_unreal_report(0, PASS_MARKER, _fail_payload()).outcome == "incomplete"
    assert obs.classify_unreal_report(255, FAIL_MARKER, _pass_payload()).outcome == "incomplete"
    assert obs.classify_unreal_report(2, FAIL_MARKER, _fail_payload()).outcome == "incomplete"
    # Timeout always incomplete
    assert obs.classify_unreal_report(0, PASS_MARKER, _pass_payload(), timed_out=True).outcome == "incomplete"

    # Crashes, ensures, fatal errors, signals, loader/compile errors -> incomplete even with fail report
    for bad_log in (
        f"Fatal error: out of memory\n{FAIL_MARKER}",
        f"Ensure condition failed: Ptr != nullptr\n{FAIL_MARKER}",
        f"Caught signal SIGSEGV\n{FAIL_MARKER}",
        f"Caught signal SIGABRT\n{FAIL_MARKER}",
        f"Error: No automation tests matched\n{FAIL_MARKER}",
        f"LogCompile: Error: Failed to compile\n{FAIL_MARKER}",
        f"Failed to load module FactoryProbe\n{FAIL_MARKER}",
    ):
        assert obs.classify_unreal_report(255, bad_log, _fail_payload()).outcome == "incomplete", bad_log

    # Crash message inside failing test entry -> incomplete
    crash_entry = _fail_payload()
    crash_entry["tests"][0]["entries"][0]["event"]["message"] = "Ensure condition failed: x > 0"
    assert obs.classify_unreal_report(255, FAIL_MARKER, crash_entry).outcome == "incomplete"


def test_error_events_must_match_the_declared_count():
    obs = _load_unreal_observer()
    passing = _pass_payload()
    passing["tests"][0]["entries"] = [{"event": {"type": "Error", "message": " "}}]
    assert obs.classify_unreal_report(0, PASS_MARKER, passing).outcome == "incomplete"

    failing = _fail_payload()
    row = failing["tests"][0]
    row["errors"] = 2
    assert obs.classify_unreal_report(255, FAIL_MARKER, failing).outcome == "incomplete"
    row["entries"].append({"event": {"type": "Error", "message": "Another assertion failed"}})
    assert obs.classify_unreal_report(255, FAIL_MARKER, failing).outcome == "assertion"
    row["errors"] = 1
    assert obs.classify_unreal_report(255, FAIL_MARKER, failing).outcome == "incomplete"


def test_classify_schema_invariants():
    obs = _load_unreal_observer()

    # Zero tests
    zero = _pass_payload()
    zero["succeeded"] = 0
    zero["tests"] = []
    assert obs.classify_unreal_report(0, PASS_MARKER, zero).outcome == "incomplete"

    # Duplicate fullTestPath
    dup = _pass_payload()
    dup["succeeded"] = 2
    dup["tests"].append(dict(dup["tests"][0]))
    assert obs.classify_unreal_report(0, PASS_MARKER, dup).outcome == "incomplete"

    # Non-zero notRun, inProcess, succeededWithWarnings
    for field in ("notRun", "inProcess", "succeededWithWarnings"):
        p = _pass_payload()
        p[field] = 1
        assert obs.classify_unreal_report(0, PASS_MARKER, p).outcome == "incomplete", field

    # Skipped or unknown state (including Skip on a fail-shaped payload)
    for bad_state in ("Skipped", "Skip", "InProcess"):
        skipped = _pass_payload()
        skipped["tests"][0]["state"] = bad_state
        assert obs.classify_unreal_report(0, PASS_MARKER, skipped).outcome == "incomplete", bad_state
        skipped_fail = _fail_payload()
        skipped_fail["tests"][0]["state"] = bad_state
        assert obs.classify_unreal_report(255, FAIL_MARKER, skipped_fail).outcome == "incomplete", bad_state

    # Counter / row mismatch
    mismatch = _pass_payload()
    mismatch["succeeded"] = 2
    assert obs.classify_unreal_report(0, PASS_MARKER, mismatch).outcome == "incomplete"

    # Bool masquerading as int
    bool_int = _pass_payload()
    bool_int["succeeded"] = True
    assert obs.classify_unreal_report(0, PASS_MARKER, bool_int).outcome == "incomplete"

    # Non-finite or negative duration
    for bad_dur in (float("nan"), float("inf"), -0.01):
        d = _pass_payload()
        d["tests"][0]["duration"] = bad_dur
        assert obs.classify_unreal_report(0, PASS_MARKER, d).outcome == "incomplete"

    # Unexpected error on Success test
    err_on_pass = _pass_payload()
    err_on_pass["tests"][0]["errors"] = 1
    assert obs.classify_unreal_report(0, PASS_MARKER, err_on_pass).outcome == "incomplete"

    err_entry_on_pass = _pass_payload()
    err_entry_on_pass["tests"][0]["entries"] = [{"event": {"type": "Error", "message": "oops"}}]
    assert obs.classify_unreal_report(0, PASS_MARKER, err_entry_on_pass).outcome == "incomplete"

    # Failing test missing genuine error entry or errors count
    no_err_count = _fail_payload()
    no_err_count["tests"][0]["errors"] = 0
    assert obs.classify_unreal_report(255, FAIL_MARKER, no_err_count).outcome == "incomplete"

    no_err_entry = _fail_payload()
    no_err_entry["tests"][0]["entries"] = []
    assert obs.classify_unreal_report(255, FAIL_MARKER, no_err_entry).outcome == "incomplete"

    blank_msg = _fail_payload()
    blank_msg["tests"][0]["entries"][0]["event"]["message"] = "   "
    assert obs.classify_unreal_report(255, FAIL_MARKER, blank_msg).outcome == "incomplete"


# ---------- Engine dir validation & bwrap argv ----------


def test_validate_engine_dir_and_bwrap_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    obs = _load_unreal_observer()
    eng = _make_fake_engine(tmp_path)
    assert obs.validate_engine_dir(str(eng)) == eng.resolve()

    # Empty / None / control chars / missing dir
    for bad in (None, "", "   ", str(eng) + "\n", str(tmp_path / "nope")):
        with pytest.raises(obs.UnrealConfigError):
            obs.validate_engine_dir(bad)

    # Symlink engine root rejected
    eng_link = tmp_path / "ue-link"
    eng_link.symlink_to(eng)
    with pytest.raises(obs.UnrealConfigError):
        obs.validate_engine_dir(str(eng_link))

    # Missing each required artifact individually
    for rel in (
        "Engine/Build/Build.version",
        "Engine/Build/BatchFiles/Linux/Build.sh",
        "Engine/Binaries/Linux/UnrealEditor-Cmd",
    ):
        broken = _make_fake_engine(tmp_path / rel.replace("/", "_"))
        (broken / rel).unlink()
        with pytest.raises(obs.UnrealConfigError):
            obs.validate_engine_dir(str(broken))

    # Symlink escape inside engine dir rejected
    escaped_eng = _make_fake_engine(tmp_path / "escaped")
    outside_bin = tmp_path / "outside-editor"
    outside_bin.write_text("#!/bin/sh\nexit 0\n")
    target = escaped_eng / "Engine" / "Binaries" / "Linux" / "UnrealEditor-Cmd"
    target.unlink()
    target.symlink_to(outside_bin)
    with pytest.raises(obs.UnrealConfigError):
        obs.validate_engine_dir(str(escaped_eng))

    # Missing bwrap fails closed
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(obs.UnrealConfigError):
        obs.require_bwrap()
    monkeypatch.undo()

    # bwrap argv layout matches Phase 0 confinement
    work = tmp_path / "proj"
    work.mkdir()
    scratch = tmp_path / "scratch"
    out_dir = tmp_path / "out"
    etc_dir = tmp_path / "etc"
    argv = obs.build_bwrap_argv(
        bwrap_bin="/usr/bin/bwrap",
        engine_dir=eng.resolve(),
        work=work.resolve(),
        scratch=scratch,
        out_dir=out_dir,
        etc_dir=etc_dir,
        inner_cmd=["/bin/sh", "-c", "true"],
    )
    joined = " ".join(argv)
    for required in (
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        f"--ro-bind {eng.resolve()} /opt/ue",
        f"--ro-bind {work.resolve()} /work",
        f"--bind {work.resolve() / 'Binaries'} /work/Binaries",
        f"--bind {work.resolve() / 'Intermediate'} /work/Intermediate",
        f"--bind {work.resolve() / 'Saved'} /work/Saved",
        f"--bind {work.resolve() / 'DerivedDataCache'} /work/DerivedDataCache",
        f"--bind {scratch} /scratch",
        f"--bind {scratch / 'tmp'} /tmp",
        f"--bind {out_dir} /out",
        f"--ro-bind {etc_dir / 'passwd'} /etc/passwd",
        f"--ro-bind {etc_dir / 'group'} /etc/group",
        "--setenv HOME /scratch/home",
        "--setenv XDG_CONFIG_HOME /scratch/xdg-config",
        "--setenv XDG_CACHE_HOME /scratch/xdg-cache",
        "--setenv DOTNET_CLI_HOME /scratch/dotnet",
        "--setenv NUGET_PACKAGES /scratch/nuget",
        "--setenv uebp_LogFolder /out/ubt-logs",
        "--setenv DOTNET_CLI_TELEMETRY_OPTOUT 1",
        "--setenv DOTNET_NOLOGO 1",
        "--proc /proc",
        "--dev /dev",
        "--chdir /work",
    ):
        assert required in joined, required


# ---------- End-to-end confined CLI & mutant propagation ----------


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap not installed")
def test_end_to_end_unreal_cli_and_mutant_propagation(tmp_path: Path):
    obs = _load_unreal_observer()
    assert obs is not None

    # Fake UnrealEditor-Cmd that inspects /work/Source/FactoryProbe/Rules/Stamina.cpp inside bwrap
    editor_script = """#!/bin/sh
set -eu
filter=""
for arg in "$@"; do
  case "$arg" in
    -ExecCmds=*) filter="$arg" ;;
  esac
done
mkdir -p /out/automation
if echo "$filter" | grep -q "DoesNotExist"; then
  echo "Error: No automation tests matched"
  echo "**** TEST COMPLETE. EXIT CODE: -1 ****"
  exit 255
fi
if grep -q "stamina >= cost" /work/Source/FactoryProbe/Rules/Stamina.cpp; then
  printf '\\357\\273\\277{"succeeded":1,"succeededWithWarnings":0,"failed":0,"notRun":0,"inProcess":0,"tests":[{"fullTestPath":"FactoryProbe.Stamina.Pass","state":"Success","duration":0.01,"entries":[],"errors":0}]}\n' > /out/automation/index.json
  echo "**** TEST COMPLETE. EXIT CODE: 0 ****"
  exit 0
else
  printf '\\357\\273\\277{"succeeded":0,"succeededWithWarnings":0,"failed":1,"notRun":0,"inProcess":0,"tests":[{"fullTestPath":"FactoryProbe.Stamina.Pass","state":"Fail","duration":0.01,"entries":[{"event":{"type":"Error","message":"Expected stamina >= cost"}}],"errors":1}]}\n' > /out/automation/index.json
  echo "**** TEST COMPLETE. EXIT CODE: -1 ****"
  exit 255
fi
"""
    eng = _make_fake_engine(tmp_path, editor_script=editor_script)

    repo = tmp_path / "ue-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "FactoryProbe.uproject").write_text('{"FileVersion": 3}\n')
    rules_dir = repo / "Source" / "FactoryProbe" / "Rules"
    tests_dir = repo / "Source" / "FactoryProbe" / "Private" / "Tests"
    rules_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (rules_dir / "Stamina.cpp").write_text("bool can_dash(int stamina, int cost) { return stamina > cost; }\n")
    (tests_dir / "StaminaAutomation.cpp").write_text("// automation test\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    (rules_dir / "Stamina.cpp").write_text("bool can_dash(int stamina, int cost) { return stamina >= cost; }\n")
    (tests_dir / "StaminaAutomation.cpp").write_text("// automation test updated\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fix exact stamina")
    head = _git(repo, "rev-parse", "HEAD")

    test_cmd = (
        "/opt/ue/Engine/Binaries/Linux/UnrealEditor-Cmd /work/FactoryProbe.uproject "
        "-NullRHI -unattended -ReportExportPath=/out/automation "
        "'-ExecCmds=Automation RunTests FactoryProbe.Stamina.Pass; Quit'"
    )
    out_md = tmp_path / "verdict.md"
    rc = cli.main([
        "--repo", str(repo),
        "--base", base,
        "--head", head,
        "--runner", "unreal",
        "--engine-dir", str(eng),
        "--test-cmd", test_cmd,
        "--no-llm",
        "--allow-deterministic-only",
        "--no-competing-check",
        "--out", str(out_md),
    ])
    assert rc == 0, out_md.read_text() if out_md.exists() else "no report"
    assert "VERDICT: REAL" in out_md.read_text()

    # Mutant propagation with explicit engine_dir kills a reverted-operator mutant
    spec = MutantSpec("M1", "Source/FactoryProbe/Rules/Stamina.cpp", "stamina >= cost", "stamina > cost")
    mres = mutants.run_mutants(
        [spec],
        ("Source/FactoryProbe/Rules/Stamina.cpp", "Source/FactoryProbe/Private/Tests/StaminaAutomation.cpp"),
        repo,
        tmp_path / "mut-scratch",
        test_cmd,
        base,
        runner="unreal",
        engine_dir=str(eng),
        mutant_workers=1,
    )
    assert len(mres) == 1
    assert mres[0].status == "killed"

    # Invalid --engine-dir fails closed with exit 3 (ERROR)
    bad_md = tmp_path / "bad-engine.md"
    bad_rc = cli.main([
        "--repo", str(repo),
        "--base", base,
        "--head", head,
        "--runner", "unreal",
        "--engine-dir", str(tmp_path / "missing-ue"),
        "--test-cmd", test_cmd,
        "--no-llm",
        "--allow-deterministic-only",
        "--no-competing-check",
        "--out", str(bad_md),
    ])
    assert bad_rc == 3
    assert "VERDICT: ERROR" in bad_md.read_text()

    # nomatch filter fails closed (not REAL)
    nomatch_md = tmp_path / "nomatch.md"
    nomatch_rc = cli.main([
        "--repo", str(repo),
        "--base", base,
        "--head", head,
        "--runner", "unreal",
        "--engine-dir", str(eng),
        "--test-cmd", (
            "/opt/ue/Engine/Binaries/Linux/UnrealEditor-Cmd /work/FactoryProbe.uproject "
            "'-ExecCmds=Automation RunTests FactoryProbe.Stamina.DoesNotExist; Quit'"
        ),
        "--no-llm",
        "--allow-deterministic-only",
        "--no-competing-check",
        "--out", str(nomatch_md),
    ])
    assert nomatch_rc != 0


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap not installed")
def test_observe_build_cmd_editor_log_and_parent_symlink(tmp_path: Path):
    obs = _load_unreal_observer()
    editor_script = """#!/bin/sh
set -eu
mkdir -p /out/automation
printf '\\357\\273\\277{"succeeded":1,"succeededWithWarnings":0,"failed":0,"notRun":0,"inProcess":0,"tests":[{"fullTestPath":"FactoryProbe.Stamina.Pass","state":"Success","duration":0.01,"entries":[],"errors":0}]}\n' > /out/automation/index.json
echo "**** TEST COMPLETE. EXIT CODE: 0 ****" > /out/editor.log
exit 0
"""
    eng = _make_fake_engine(tmp_path, editor_script=editor_script)
    work = tmp_path / "proj"
    work.mkdir()

    # build_cmd succeeds and marker comes solely from /out/editor.log
    res_ok = obs.observe(
        work,
        "/opt/ue/Engine/Binaries/Linux/UnrealEditor-Cmd",
        timeout=30,
        build_cmd="/opt/ue/Engine/Build/BatchFiles/Linux/Build.sh",
        engine_dir=str(eng),
    )
    assert res_ok.ok
    assert res_ok.outcome == "pass"

    # failing build_cmd short-circuits to incomplete
    res_fail_build = obs.observe(
        work,
        "/opt/ue/Engine/Binaries/Linux/UnrealEditor-Cmd",
        timeout=30,
        build_cmd="exit 2",
        engine_dir=str(eng),
    )
    assert not res_fail_build.ok
    assert res_fail_build.outcome == "incomplete"
    assert res_fail_build.rc == 2

    # Parent symlink inside root rejected by read_unreal_report
    out_root = tmp_path / "sym-out"
    real_dir = tmp_path / "real-auto"
    out_root.mkdir()
    real_dir.mkdir()
    (real_dir / "index.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(_pass_payload()).encode("utf-8"))
    (out_root / "automation").symlink_to(real_dir)
    assert obs.read_unreal_report(out_root / "automation" / "index.json", root=out_root) is None


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap not installed")
def test_run_gate_unreal_runs_build_cmd_confined_and_uses_work_parent_scratch(tmp_path: Path, monkeypatch):
    from mark_skeptic import gate as gate_mod

    obs = _load_unreal_observer()
    build_script = """#!/bin/sh
set -eu
test -f /opt/ue/Engine/Build/Build.version
echo built > /work/Intermediate/built.ok
exit 0
"""
    editor_script = """#!/bin/sh
set -eu
test -f /work/Intermediate/built.ok
mkdir -p /out/automation
printf '\\357\\273\\277{"succeeded":1,"succeededWithWarnings":0,"failed":0,"notRun":0,"inProcess":0,"tests":[{"fullTestPath":"FactoryProbe.Stamina.Pass","state":"Success","duration":0.01,"entries":[],"errors":0}]}\n' > /out/automation/index.json
echo "**** TEST COMPLETE. EXIT CODE: 0 ****"
exit 0
"""
    eng = _make_fake_engine(tmp_path, editor_script=editor_script)
    build_sh = eng / "Engine" / "Build" / "BatchFiles" / "Linux" / "Build.sh"
    build_sh.write_text(build_script)
    build_sh.chmod(0o755)
    nvme_root = tmp_path / "nvme-root"
    work = nvme_root / "repo"
    work.mkdir(parents=True)

    seen_dirs: list[object] = []
    real_tmpdir = obs.tempfile.TemporaryDirectory

    def _spy_tmpdir(*args, **kwargs):
        seen_dirs.append(kwargs.get("dir"))
        return real_tmpdir(*args, **kwargs)

    monkeypatch.setattr(obs.tempfile, "TemporaryDirectory", _spy_tmpdir)
    res = gate_mod.run_gate(
        work,
        "/opt/ue/Engine/Binaries/Linux/UnrealEditor-Cmd",
        timeout=30,
        runner="unreal",
        build_cmd="/opt/ue/Engine/Build/BatchFiles/Linux/Build.sh",
        engine_dir=str(eng),
    )
    assert res.passed, res.detail
    assert seen_dirs == [work.resolve().parent]
