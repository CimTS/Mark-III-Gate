"""First-class Godot and Unity language runner tests.

All new modules and functions are imported lazily after explicit assertions so
reverted-tree red-first checks fail cleanly with AssertionError (never ImportError).
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import os
import shutil
import subprocess
import sys

import pytest

from mark_skeptic import cli, gate, llm, mutants, scope
from mark_skeptic.models import MutantSpec

SCOPE = ("--allowed-globs", "*")


def llm_args(fake_llm):
    return ("--llm-url", fake_llm.url, "--llm-model", "fake")


# ---------- Scope classification, lockfiles, prompt, runner selection ----------

@pytest.mark.parametrize("path,want_godot,want_lang", [
    ("tests/gdunit/test_art.gd", True, True),
    ("test/unit/player_test.gd", True, True),
    ("gdunit/combat_suite.gd", True, True),
    ("gdUnit4/combat_suite.gd", True, True),
    ("gut/inventory_suite.gd", True, True),
    ("scripts/test_enemy.gd", True, True),
    ("scripts/enemy_test.gd", True, True),
    ("scripts/player.gd", False, False),
    ("scripts/contest.gd", False, False),
    # Vendored addons must NEVER be misclassified as project tests
    ("addons/gdUnit4/test/test_runner.gd", False, False),
    ("addons/gut/test_gut.gd", False, False),
    ("addons/custom_plugin/tests/plugin_test.gd", False, False),
    ("addons/gdUnit4/src/core/GdUnitTestSuite.gd", False, False),
    # Non-.gd files are not Godot test paths
    ("tests/test_calc.py", False, True),
])
def test_godot_test_path_classification(path, want_godot, want_lang):
    assert hasattr(scope, "is_godot_test_path")
    assert scope.is_godot_test_path(path) is want_godot
    assert scope.is_language_test_path(path) is want_lang


def test_godot_test_globs_override_addons():
    assert hasattr(scope, "is_godot_test_path")
    assert scope.is_language_test_path("addons/custom/tests/test_a.gd") is False
    assert scope.is_language_test_path(
        "addons/custom/tests/test_a.gd", test_globs=("addons/custom/tests/*",)
    ) is True


@pytest.mark.parametrize("path,want_unity,want_lang", [
    ("Assets/Tests/EditMode/PlayerTests.cs", True, True),
    ("Assets/Tests/PlayMode/GameLoop.cs", True, True),
    ("Assets/EditMode/Helper.cs", True, True),
    ("Assets/PlayMode/Bootstrap.cs", True, True),
    ("Assets/Test/Damage.cs", True, True),
    ("Assets/Scripts/TestCombat.cs", True, True),
    ("Assets/Scripts/CombatTest.cs", True, True),
    ("Assets/Scripts/CombatTests.cs", True, True),
    ("Assets/Scripts/Calc.Tests.cs", True, True),
    ("Assets/Scripts/PlayerController.cs", False, False),
    ("Assets/Scripts/TestingUtils.cs", False, False),
    ("Assets/Scripts/Test.cs", False, False),
    ("Assets/Scripts/Contest.cs", False, False),
    ("Assets/Tests/EditMode/PlayerTests.gd", False, True),
])
def test_unity_test_path_classification(path, want_unity, want_lang):
    assert hasattr(scope, "is_unity_test_path")
    assert scope.is_unity_test_path(path) is want_unity
    assert scope.is_language_test_path(path) is want_lang


def test_unity_packages_lock_json_is_lockfile(tmp_path):
    assert "packages-lock.json" in scope.LOCKFILES
    assert scope.is_lockfile("Packages/packages-lock.json") is True
    assert mutants.production_files(
        ("Assets/Scripts/Player.cs", "Packages/packages-lock.json"), runner="unity"
    ) == ("Assets/Scripts/Player.cs",)
    p = tmp_path / "Packages" / "packages-lock.json"
    p.parent.mkdir(parents=True)
    p.write_text('{"dependencies": {}}\n')
    spec = MutantSpec("m1", "Packages/packages-lock.json", "dependencies", "deps")
    assert mutants.validate(
        spec, frozenset({"Packages/packages-lock.json"}), tmp_path, lambda _: frozenset({1}), multilang=True
    ) == "lockfiles are not mutated"


def test_runners_cli_help_and_llm_prompt_include_godot_and_unity(capsys):
    assert "godot" in cli.RUNNERS
    assert "unity" in cli.RUNNERS
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    assert "godot" in out and "unity" in out and "--nunit-xml" in out
    prompt = llm.mutant_prompt()
    assert "GDScript" in prompt and "C#" in prompt


@pytest.mark.parametrize("requested,changed,test_cmd,want", [
    ("auto", ("scripts/a.gd",), "godot --headless -s addons/gut/gut_cmdln.gd", "godot"),
    ("auto", ("scripts/a.gd",), "godot4 --headless -s addons/gdUnit4/bin/GdUnitCmdTool.gd", "godot"),
    ("auto", ("scripts/a.gd",), "./tools/gdtest.sh tests/gdunit/test_a.gd", "godot"),
    ("auto", ("scripts/a.gd",), "bash tools/gdtest.sh", "godot"),
    ("auto", ("scripts/a.gd",), "tools/run_gd_tests.sh", "godot"),
    ("auto", ("scripts/a.gd",), "./addons/gdUnit4/runtest.sh -a tests/gdunit", "godot"),
    ("auto", ("scripts/a.gd",), "bash addons/gdUnit4/runtest.sh -a tests", "godot"),
    ("auto", ("scripts/a.gd", "tests/gdunit/test_a.gd"), None, "godot"),
    ("auto", ("Assets/Scripts/A.cs",), "Unity -batchmode -nographics -runTests -testResults out.xml", "unity"),
    ("auto", ("Assets/Scripts/A.cs",), "unity-editor -batchmode -runTests", "unity"),
    ("auto", ("Assets/Scripts/A.cs",), "./tools/unity-test.sh", "unity"),
    ("auto", ("Assets/Scripts/A.cs",), "bash tools/run_unity_tests.sh", "unity"),
    ("auto", ("Assets/Scripts/A.cs",), "tools/test_unity.sh", "unity"),
    ("auto", ("Assets/Scripts/A.cs",), "python3 runner.py -runTests -testResults results.xml", "unity"),
    ("godot", ("calc.py", "tests/test_calc.py"), "pytest -q", "godot"),
    ("unity", ("calc.py", "tests/test_calc.py"), "pytest -q", "unity"),
])
def test_select_runner_godot_and_unity_commands(requested, changed, test_cmd, want):
    assert "godot" in cli.RUNNERS and "unity" in cli.RUNNERS
    assert cli.select_runner(requested, changed, test_cmd) == want


def test_select_runner_godot_and_unity_project_markers(tmp_path):
    assert "godot" in cli.RUNNERS and "unity" in cli.RUNNERS
    assert "nunit_xml" in inspect.signature(cli.select_runner).parameters

    gd_dir = tmp_path / "gd_proj"
    gd_dir.mkdir()
    (gd_dir / "project.godot").write_text("[application]\n")
    assert cli.select_runner("auto", ("scripts/player.gd",), None, work=gd_dir) == "godot"
    # Addons .gd files alone without project.godot do not select godot
    assert cli.select_runner("auto", ("addons/gdUnit4/test/test_a.gd",), None) == "pytest"

    u_dir = tmp_path / "unity_proj"
    (u_dir / "ProjectSettings").mkdir(parents=True)
    (u_dir / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.10f1\n")
    (u_dir / "Assets").mkdir()
    assert cli.select_runner(
        "auto", ("Assets/Scripts/P.cs", "Assets/Tests/EditMode/PTests.cs"), None, work=u_dir
    ) == "unity"
    assert cli.select_runner("auto", ("Assets/Scripts/P.cs",), None, work=u_dir) == "unity"

    # Plain .NET repo without ProjectSettings/ProjectVersion.txt does NOT select unity
    dotnet_dir = tmp_path / "dotnet_proj"
    dotnet_dir.mkdir()
    assert cli.select_runner(
        "auto", ("MyApp/P.cs", "MyApp.Tests/PTests.cs"), None, work=dotnet_dir
    ) == "pytest"

    # Explicit nunit_xml selects unity for generic wrapper --test-cmd
    assert cli.select_runner("auto", ("Assets/Scripts/P.cs",), "python3 run.py", nunit_xml="out.xml") == "unity"


def test_default_godot_and_unity_cmd_helpers(tmp_path):
    assert hasattr(cli, "default_godot_cmd")
    assert hasattr(cli, "default_godot_gate_cmd")
    assert hasattr(cli, "default_unity_cmd")
    assert hasattr(cli, "default_unity_gate_cmd")

    # Empty repo -> ""
    assert cli.default_godot_cmd(tmp_path, ("tests/test_a.gd",)) == ""
    assert cli.default_godot_gate_cmd(tmp_path) == ""
    assert cli.default_unity_cmd(tmp_path, ("Assets/Tests/EditMode/ATests.cs",)) == ""
    assert cli.default_unity_gate_cmd(tmp_path) == ""

    # GUT detection
    (tmp_path / "addons/gut").mkdir(parents=True)
    (tmp_path / "addons/gut/gut_cmdln.gd").write_text("# gut\n")
    (tmp_path / "tests/gdunit").mkdir(parents=True)
    (tmp_path / "tests/gdunit/test_a.gd").write_text("extends GdUnitTestSuite\n")
    gut_cmd = cli.default_godot_cmd(tmp_path, ("tests/gdunit/test_a.gd",))
    assert "addons/gut/gut_cmdln.gd" in gut_cmd and "res://tests/gdunit/test_a.gd" in gut_cmd
    assert "addons/gut/gut_cmdln.gd" in cli.default_godot_gate_cmd(tmp_path)

    # GdUnit4 runtest.sh takes precedence over GUT
    (tmp_path / "addons/gdUnit4").mkdir(parents=True)
    (tmp_path / "addons/gdUnit4/runtest.sh").write_text("#!/bin/sh\n")
    gd4_cmd = cli.default_godot_cmd(tmp_path, ("tests/gdunit/test_a.gd",))
    assert "addons/gdUnit4/runtest.sh" in gd4_cmd and "-a tests/gdunit/test_a.gd" in gd4_cmd
    assert "addons/gdUnit4/runtest.sh -a tests" in cli.default_godot_gate_cmd(tmp_path)

    # tools/gdtest.sh takes highest precedence
    (tmp_path / "tools").mkdir(exist_ok=True)
    (tmp_path / "tools/gdtest.sh").write_text("#!/bin/sh\n")
    assert cli.default_godot_cmd(tmp_path, ("tests/gdunit/test_a.gd",)) == "bash tools/gdtest.sh tests/gdunit/test_a.gd"
    assert cli.default_godot_gate_cmd(tmp_path) == "bash tools/gdtest.sh"

    # Unity wrapper detection
    (tmp_path / "tools/unity-test.sh").write_text("#!/bin/sh\n")
    assert cli.default_unity_cmd(tmp_path) == "bash tools/unity-test.sh"
    assert cli.default_unity_gate_cmd(tmp_path) == "bash tools/unity-test.sh"


# ---------- Godot observer unit tests ----------

def test_godot_observer_gdunit4_pass_warn_fail_and_ansi():
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    godot_observer = importlib.import_module("mark_skeptic.godot_observer")

    pass_out = (
        "\x1b[32mres://tests/gdunit/test_calc.gd > test_add PASSED 10ms\x1b[0m\n"
        "\x1b[32mres://tests/gdunit/test_calc.gd > test_sub PASSED 8ms\x1b[0m\n"
        "Overall Summary: 2 test cases | 2 passed | 0 failed | 0 skipped | 0 errors\n"
    )
    want_cases = frozenset({
        hashlib.sha256(b"res://tests/gdunit/test_calc.gd::test_add").hexdigest(),
        hashlib.sha256(b"res://tests/gdunit/test_calc.gd::test_sub").hexdigest(),
    })

    r0 = godot_observer.classify_godot_output(0, pass_out)
    assert r0.ok and r0.rc == 0 and r0.outcome == "pass" and r0.cases == want_cases
    assert "\x1b[" not in r0.out

    # GdUnit4 exit code 101 (pass with orphan warnings) normalizes rc to 0
    r101 = godot_observer.classify_godot_output(101, pass_out)
    assert r101.ok and r101.rc == 0 and r101.outcome == "pass" and r101.cases == want_cases

    fail_out = (
        "res://tests/gdunit/test_calc.gd > test_add FAILED 10ms\n"
        "  Expecting: '5' but was '-1'\n"
        "res://tests/gdunit/test_calc.gd > test_sub PASSED 8ms\n"
        "Overall Summary: 2 test cases | 1 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    r100 = godot_observer.classify_godot_output(100, fail_out)
    assert not r100.ok and r100.rc == 100 and r100.outcome == "assertion" and r100.cases == want_cases

    r1 = godot_observer.classify_godot_output(1, fail_out)
    assert r1.outcome == "assertion" and r1.cases == want_cases

    # Indented tree format with [PASSED] / [FAILED]
    tree_out = (
        "Run Test Suite res://tests/gdunit/test_tree.gd\n"
        "  |- test_one [PASSED] 5ms\n"
        "  |- test_two [FAILED] 7ms\n"
        "Overall Summary: 2 test cases | 1 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    rt = godot_observer.classify_godot_output(100, tree_out)
    assert rt.outcome == "assertion" and len(rt.cases) == 2


@pytest.mark.parametrize("rc,out", [
    # Infra / script-error exit codes
    (2, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (3, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (103, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (104, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (105, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (124, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (126, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (127, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    # Parse / load / harness failures
    (100, "SCRIPT ERROR: Parse Error: Expected expression\nres://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (100, 'ERROR: Failed to load script "res://scripts/a.gd"\nres://tests/gdunit/test_a.gd > test_x FAILED 1ms\n'),
    (100, "ERROR: Could not parse global class\nres://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (1, "gdtest: FAIL (no test cases ran)\n"),
    (1, "gdtest: test path not found: tests/missing.gd\n"),
    (1, "gdtest: no Godot binary found on PATH\n"),
    # Zero tests / skipped / errors / duplicates / mismatches
    (0, "Overall Summary: 0 test cases | 0 passed | 0 failed | 0 skipped | 0 errors\n"),
    (0, "res://tests/gdunit/test_a.gd > test_x SKIPPED 0ms\nOverall Summary: 1 test cases | 0 passed | 0 failed | 1 skipped | 0 errors\n"),
    (0, "res://tests/gdunit/test_a.gd > test_x PASSED 1ms\nres://tests/gdunit/test_a.gd > test_y SKIPPED 0ms\n"),
    (100, "res://tests/gdunit/test_a.gd > test_x ERROR 1ms\nOverall Summary: 1 test cases | 0 passed | 0 failed | 0 skipped | 1 errors\n"),
    (0, "res://tests/gdunit/test_a.gd > test_x PASSED 1ms\nres://tests/gdunit/test_a.gd > test_x PASSED 2ms\n"),
    (0, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"),
    (100, "res://tests/gdunit/test_a.gd > test_x PASSED 1ms\n"),
    (0, "no recognized test lines at all\n"),
])
def test_godot_observer_fail_closed_cases(rc, out):
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    godot_observer = importlib.import_module("mark_skeptic.godot_observer")
    res = godot_observer.classify_godot_output(rc, out)
    assert res.outcome == "incomplete" and not res.ok


def test_godot_observer_runtime_script_errors():
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    godot_observer = importlib.import_module("mark_skeptic.godot_observer")

    # Nonexistent function in test code -> incomplete (never red-first)
    nonexist = (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'new_api' in base 'RefCounted'.\n"
        "          at: test_api (res://tests/gdunit/test_calc.gd:10)\n"
        "res://tests/gdunit/test_calc.gd > test_api FAILED 2ms\n"
        "Overall Summary: 1 test cases | 0 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    assert godot_observer.classify_godot_output(100, nonexist, changed=("scripts/calc.gd",)).outcome == "incomplete"

    # Runtime SCRIPT ERROR in changed production file -> production
    prod_err = (
        "SCRIPT ERROR: Invalid access to property or key 'hp' on a base object of type 'null instance'.\n"
        "          at: compute (res://scripts/calc.gd:15)\n"
        "res://tests/gdunit/test_calc.gd > test_hp FAILED 2ms\n"
        "Overall Summary: 1 test cases | 0 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    assert godot_observer.classify_godot_output(100, prod_err, changed=("scripts/calc.gd",)).outcome == "production"

    # Runtime SCRIPT ERROR in test code without assertion -> callfail
    test_err = (
        "SCRIPT ERROR: Invalid access to property or key 'hp' on a base object of type 'null instance'.\n"
        "          at: test_hp (res://tests/gdunit/test_calc.gd:15)\n"
        "res://tests/gdunit/test_calc.gd > test_hp FAILED 2ms\n"
        "Overall Summary: 1 test cases | 0 passed | 1 failed | 0 skipped | 0 errors\n"
    )
    assert godot_observer.classify_godot_output(100, test_err, changed=("scripts/calc.gd",)).outcome == "callfail"


def test_godot_observer_gdunit4_soft_assertions_and_summary_errors():
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    godot_observer = importlib.import_module("mark_skeptic.godot_observer")

    # 1. Soft assertions: 1 FAILED test case with 2 failed assertions (summary reports 2 failures)
    soft_single = (
        "Run Test Suite: res://tests/gdunit/test_wire.gd\n"
        "  res://tests/gdunit/test_wire.gd > test_pick PASSED 17ms\n"
        "  res://tests/gdunit/test_wire.gd > test_zoom PASSED 34ms\n"
        "  res://tests/gdunit/test_wire.gd > test_water FAILED 2ms\n"
        "  Expecting: 'true' but is 'false'\tat 'test_water' in res://tests/gdunit/test_wire.gd:63"
        "  Expecting: 'false' but is 'true'\tat 'test_water' in res://tests/gdunit/test_wire.gd:65\n"
        "Overall Summary: 3 test cases | 0 errors | 2 failures | 0 flaky | 0 skipped | 0 orphans |\n"
    )
    r_soft = godot_observer.classify_godot_output(100, soft_single, changed=("scripts/input.gd",))
    assert r_soft.outcome == "assertion" and len(r_soft.cases) == 3

    # 2. Runtime SCRIPT ERROR in test code alongside real Expecting: assertion failures (1 errors | 2 failures)
    err_plus_assert = (
        "Run Test Suite: res://tests/gdunit/test_wire.gd\n"
        "ERROR: Node not found: \"FarmInput\"\n"
        "SCRIPT ERROR: Invalid access to property or key 'grid' on a base object of type 'null instance'.\n"
        "          at: test_pick (res://tests/gdunit/test_wire.gd:27)\n"
        "  res://tests/gdunit/test_wire.gd > test_pick FAILED 9ms\n"
        "  Expecting: 'true' but is 'false'\tat 'test_pick' in res://tests/gdunit/test_wire.gd:26\n"
        "  res://tests/gdunit/test_wire.gd > test_zoom FAILED 34ms\n"
        "  Expecting: '1' but is '0'\tat 'test_zoom' in res://tests/gdunit/test_wire.gd:50\n"
        "  res://tests/gdunit/test_wire.gd > test_water PASSED 2ms\n"
        "Overall Summary: 3 test cases | 1 errors | 2 failures | 0 flaky | 0 skipped | 0 orphans |\n"
    )
    r_err_assert = godot_observer.classify_godot_output(
        100, err_plus_assert, changed=("scripts/scene.gd", "scripts/input.gd")
    )
    assert r_err_assert.outcome == "assertion" and len(r_err_assert.cases) == 3

    # 3. Runtime SCRIPT ERROR in changed production file with real GdUnit4 "1 errors | 0 failures" -> production
    prod_err_gd4 = (
        "SCRIPT ERROR: Invalid access to property or key 'grid' on a base object of type 'null instance'.\n"
        "          at: tap (res://scripts/input.gd:15)\n"
        "  res://tests/gdunit/test_wire.gd > test_pick FAILED 5ms\n"
        "Overall Summary: 1 test cases | 1 errors | 0 failures | 0 flaky | 0 skipped | 0 orphans |\n"
    )
    assert godot_observer.classify_godot_output(100, prod_err_gd4, changed=("scripts/input.gd",)).outcome == "production"

    # 4. Runtime SCRIPT ERROR in test code with "1 errors | 0 failures" and no assertion -> callfail
    test_err_gd4 = (
        "SCRIPT ERROR: Invalid access to property or key 'grid' on a base object of type 'null instance'.\n"
        "          at: test_pick (res://tests/gdunit/test_wire.gd:15)\n"
        "  res://tests/gdunit/test_wire.gd > test_pick FAILED 5ms\n"
        "Overall Summary: 1 test cases | 1 errors | 0 failures | 0 flaky | 0 skipped | 0 orphans |\n"
    )
    assert godot_observer.classify_godot_output(100, test_err_gd4, changed=("scripts/input.gd",)).outcome == "callfail"

    # 5. Nonexistent function in test code with "1 errors | 1 failures" still fails closed as incomplete
    nonexist_gd4 = (
        "SCRIPT ERROR: Invalid call. Nonexistent function 'missing_fn' in base 'Node'.\n"
        "          at: test_pick (res://tests/gdunit/test_wire.gd:15)\n"
        "  res://tests/gdunit/test_wire.gd > test_pick FAILED 5ms\n"
        "  Expecting: 'true' but is 'false'\n"
        "Overall Summary: 1 test cases | 1 errors | 1 failures | 0 flaky | 0 skipped | 0 orphans |\n"
    )
    assert godot_observer.classify_godot_output(100, nonexist_gd4, changed=("scripts/input.gd",)).outcome == "incomplete"

    # 6. Unexplained "1 errors | 0 failures" (or "1 errors" without failures) with NO SCRIPT ERROR fails closed
    for err_only in (
        (
            "  res://tests/gdunit/test_wire.gd > test_pick FAILED 5ms\n"
            "Overall Summary: 1 test cases | 1 errors | 0 failures | 0 flaky | 0 skipped | 0 orphans |\n"
        ),
        (
            "  res://tests/gdunit/test_wire.gd > test_pick FAILED 5ms\n"
            "Overall Summary: 1 test cases | 1 errors |\n"
        ),
    ):
        assert godot_observer.classify_godot_output(100, err_only, changed=("scripts/input.gd",)).outcome == "incomplete"

    # 7. Exact boundary: 2 FAILED cases with 1 error + 1 failure (1 + 1 == 2) is accepted
    exact_sum = (
        "SCRIPT ERROR: Invalid access to property or key 'grid' on a base object of type 'null instance'.\n"
        "          at: test_a (res://tests/gdunit/test_wire.gd:10)\n"
        "  res://tests/gdunit/test_wire.gd > test_a FAILED 2ms\n"
        "  res://tests/gdunit/test_wire.gd > test_b FAILED 2ms\n"
        "  Expecting: 'true' but is 'false'\n"
        "Overall Summary: 2 test cases | 1 errors | 1 failures | 0 flaky | 0 skipped | 0 orphans |\n"
    )
    assert godot_observer.classify_godot_output(100, exact_sum, changed=("scripts/input.gd",)).outcome == "assertion"

    # 8. Failing run without Overall Summary still classifies as assertion
    no_summary_fail = (
        "  res://tests/gdunit/test_wire.gd > test_pick FAILED 5ms\n"
        "  Expecting: 'true' but is 'false'\n"
    )
    assert godot_observer.classify_godot_output(100, no_summary_fail).outcome == "assertion"

    # 9. Fail-closed summary contradictions
    contradictions = [
        # Passing run with stealth summary errors
        (0, "res://tests/gdunit/test_a.gd > test_x PASSED 1ms\nOverall Summary: 1 test cases | 1 errors | 0 failures |\n"),
        # Passing run with stealth summary failures
        (0, "res://tests/gdunit/test_a.gd > test_x PASSED 1ms\nOverall Summary: 1 test cases | 0 errors | 1 failures |\n"),
        # Failing run where summary under-reports (2 FAILED cases, only 1 failure + 0 errors)
        (100, (
            "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\n"
            "res://tests/gdunit/test_a.gd > test_y FAILED 1ms\n"
            "Overall Summary: 2 test cases | 0 errors | 1 failures |\n"
        )),
        # Failing run with only summary_failed=0 (no errors field)
        (100, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\nOverall Summary: 1 test cases | 0 failures |\n"),
        # Failing run with only summary_errors=0 (no failures field)
        (100, "res://tests/gdunit/test_a.gd > test_x FAILED 1ms\nOverall Summary: 1 test cases | 0 errors |\n"),
    ]
    for rc, out in contradictions:
        assert godot_observer.classify_godot_output(rc, out).outcome == "incomplete", (rc, out)


def test_godot_observer_gut_pass_fail_pending_and_zero():
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    godot_observer = importlib.import_module("mark_skeptic.godot_observer")

    gut_pass = (
        "/res://tests/gut/test_calc.gd\n"
        "* test_add\n"
        "    PASSED\n"
        "* test_sub\n"
        "    PASSED\n"
        "\n"
        "Totals\n"
        "Tests:          2\n"
        "Passing Tests:  2\n"
        "Failing Tests:  0\n"
    )
    rp = godot_observer.classify_godot_output(0, gut_pass)
    assert rp.ok and rp.rc == 0 and len(rp.cases) == 2

    gut_fail = (
        "/res://tests/gut/test_calc.gd\n"
        "* test_add\n"
        "    FAILED\n"
        "    expected [5] to equal [-1]\n"
        "* test_sub\n"
        "    PASSED\n"
        "Tests:          2\n"
        "Passing Tests:  1\n"
        "Failing Tests:  1\n"
    )
    rf = godot_observer.classify_godot_output(1, gut_fail)
    assert rf.outcome == "assertion" and rf.cases == rp.cases

    gut_pending = (
        "/res://tests/gut/test_calc.gd\n"
        "* test_add\n"
        "    PASSED\n"
        "* test_wip\n"
        "    PENDING\n"
        "Tests:          2\n"
        "Passing Tests:  1\n"
        "Failing Tests:  0\n"
        "Pending:        1\n"
    )
    assert godot_observer.classify_godot_output(0, gut_pending).outcome == "incomplete"

    gut_zero = "Totals\nTests: 0\nPassing Tests: 0\nFailing Tests: 0\n"
    assert godot_observer.classify_godot_output(0, gut_zero).outcome == "incomplete"


def test_godot_observer_junit_xml_fallback_stale_and_signals(tmp_path):
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    godot_observer = importlib.import_module("mark_skeptic.godot_observer")

    # Stale report in reports/report_1/results.xml is cleaned before run and never credited
    stale = tmp_path / "reports/report_1/results.xml"
    stale.parent.mkdir(parents=True)
    stale.write_text(
        '<testsuite name="s" tests="1" failures="0" errors="0" skipped="0">'
        '<testcase classname="res://tests/test_a.gd" name="test_one"/></testsuite>'
    )
    r_stale = godot_observer.observe(tmp_path, "true", timeout=30)
    assert r_stale.outcome == "incomplete" and not stale.exists()

    # Fresh report written during run is accepted (including rc=101 pass-with-warnings)
    py = sys.executable
    write_xml_cmd = (
        f"{py} -c 'import pathlib, sys; "
        "p = pathlib.Path(\"reports/report_1/results.xml\"); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "p.write_text(\"<testsuite name=\\\"s\\\" tests=\\\"2\\\" failures=\\\"0\\\" errors=\\\"0\\\" skipped=\\\"0\\\">"
        "<testcase classname=\\\"res://tests/test_a.gd\\\" name=\\\"test_one\\\"/>"
        "<testcase classname=\\\"res://tests/test_a.gd\\\" name=\\\"test_two\\\"/></testsuite>\"); "
        "sys.exit(101)'"
    )
    r_fresh = godot_observer.observe(tmp_path, write_xml_cmd, timeout=30)
    assert r_fresh.ok and r_fresh.rc == 0 and len(r_fresh.cases) == 2

    # Backdated XML written during run is rejected
    backdate_cmd = (
        f"{py} -c 'import os, pathlib; "
        "p = pathlib.Path(\"reports/report_1/results.xml\"); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "p.write_text(\"<testsuite name=\\\"s\\\" tests=\\\"1\\\" failures=\\\"0\\\" errors=\\\"0\\\" skipped=\\\"0\\\">"
        "<testcase classname=\\\"res://tests/test_a.gd\\\" name=\\\"test_one\\\"/></testsuite>\"); "
        "os.utime(p, (946684800, 946684800))'"
    )
    assert godot_observer.observe(tmp_path, backdate_cmd, timeout=30).outcome == "incomplete"

    # Skipped case in JUnit XML is rejected (fail closed)
    skip_cmd = (
        f"{py} -c 'import pathlib; "
        "p = pathlib.Path(\"reports/report_1/results.xml\"); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "p.write_text(\"<testsuite name=\\\"s\\\" tests=\\\"2\\\" failures=\\\"0\\\" errors=\\\"0\\\" skipped=\\\"1\\\">"
        "<testcase classname=\\\"C\\\" name=\\\"a\\\"/>"
        "<testcase classname=\\\"C\\\" name=\\\"b\\\"><skipped/></testcase></testsuite>\")'"
    )
    assert godot_observer.observe(tmp_path, skip_cmd, timeout=30).outcome == "incomplete"

    # XXE DOCTYPE in JUnit XML is rejected
    xxe_cmd = (
        f"{py} -c 'import pathlib; "
        "p = pathlib.Path(\"reports/report_1/results.xml\"); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "p.write_text(\"<!DOCTYPE foo><testsuite tests=\\\"1\\\" failures=\\\"0\\\" errors=\\\"0\\\" skipped=\\\"0\\\">"
        "<testcase name=\\\"a\\\"/></testsuite>\")'"
    )
    assert godot_observer.observe(tmp_path, xxe_cmd, timeout=30).outcome == "incomplete"

    # Post-build signals and build_cmd gating
    assert godot_observer.observe(tmp_path, "exit 134", timeout=30, build_cmd="true").outcome == "assertion"
    assert godot_observer.observe(tmp_path, "exit 139", timeout=30, build_cmd="true").outcome == "callfail"
    assert godot_observer.observe(tmp_path, "exit 139", timeout=30).outcome == "incomplete"
    sentinel = tmp_path / "should_not_exist"
    assert godot_observer.observe(
        tmp_path, f"touch {sentinel.name}; exit 0", timeout=30, build_cmd="exit 2"
    ).outcome == "incomplete"
    assert not sentinel.exists()
    assert godot_observer.observe(tmp_path, "sleep 5", timeout=0.2).timed_out


def test_godot_gate_baseline_pass_and_drop(tmp_path):
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    cmd = (
        "printf 'res://tests/gdunit/test_a.gd > test_1 PASSED 1ms\\n"
        "res://tests/gdunit/test_a.gd > test_2 PASSED 1ms\\n"
        "Overall Summary: 2 test cases | 2 passed | 0 failed | 0 skipped | 0 errors\\n'"
    )
    ok = gate.run_gate(tmp_path, cmd, baseline_count=2, runner="godot")
    assert ok.passed and ok.count == 2 and ok.dropped == 0
    drop = gate.run_gate(tmp_path, cmd, baseline_count=3, runner="godot")
    assert not drop.passed and drop.count == 2 and drop.dropped == 1


# ---------- GDScript syntax validation & _COPY_IGNORE ----------

def test_godot_syntax_error_mocked_and_real(monkeypatch, tmp_path):
    assert hasattr(mutants, "godot_syntax_error")

    # Mocked unit tests covering Parse Error vs unresolved project context vs non-parse failure
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/godot" if name == "godot" else None)

    def fake_run_syntax(*_a, **_kw):
        return subprocess.CompletedProcess(
            ["godot"], 1, "",
            'SCRIPT ERROR: Parse Error: Expected expression after "+" operator.\n'
            'ERROR: Failed to load script "/tmp/x.gd" with error "Parse error".\n',
        )

    monkeypatch.setattr(subprocess, "run", fake_run_syntax)
    assert mutants.godot_syntax_error("scripts/calc.gd", "func f():\n\treturn 1 +\n") is True

    def fake_run_unresolved(*_a, **_kw):
        return subprocess.CompletedProcess(
            ["godot"], 1, "",
            'SCRIPT ERROR: Parse Error: Preload file "res://scripts/other.gd" does not exist.\n'
            'SCRIPT ERROR: Parse Error: Could not find type "Enemy" in the current scope.\n'
            'SCRIPT ERROR: Parse Error: The variable type is being inferred from a Variant value, so it will be typed as Variant. (Warning treated as error.)\n'
            'ERROR: Failed to load script "/tmp/x.gd" with error "Parse error".\n',
        )

    monkeypatch.setattr(subprocess, "run", fake_run_unresolved)
    assert mutants.godot_syntax_error("scripts/calc.gd", "extends Node\n") is False

    # Unresolved project type MUST NOT mask a real resolved-type method/member error in the same file
    def fake_run_mixed_real_and_unresolved(*_a, **_kw):
        return subprocess.CompletedProcess(
            ["godot"], 1, "",
            'SCRIPT ERROR: Parse Error: Could not find type "FarmGrid" in the current scope.\n'
            'SCRIPT ERROR: Parse Error: Cannot find member "affine" in base "Transform2D".\n'
            'SCRIPT ERROR: Parse Error: Function "affine()" not found in base Transform2D.\n'
            'ERROR: Failed to load script "/tmp/x.gd" with error "Parse error".\n',
        )

    monkeypatch.setattr(subprocess, "run", fake_run_mixed_real_and_unresolved)
    assert mutants.godot_syntax_error("scripts/calc.gd", "extends Node\n") is True

    def fake_run_member_only(*_a, **_kw):
        return subprocess.CompletedProcess(
            ["godot"], 1, "",
            'SCRIPT ERROR: Parse Error: Cannot find member "affine" in base "Transform2D".\n'
            'ERROR: Failed to load script "/tmp/x.gd" with error "Parse error".\n',
        )

    monkeypatch.setattr(subprocess, "run", fake_run_member_only)
    assert mutants.godot_syntax_error("scripts/calc.gd", "extends Node\n") is True

    def fake_run_variant_only(*_a, **_kw):
        return subprocess.CompletedProcess(
            ["godot"], 1, "",
            'SCRIPT ERROR: Parse Error: The variable type is being inferred from a Variant value, so it will be typed as Variant. (Warning treated as error.)\n'
            'ERROR: Failed to load script "/tmp/x.gd" with error "Parse error".\n',
        )

    monkeypatch.setattr(subprocess, "run", fake_run_variant_only)
    assert mutants.godot_syntax_error("scripts/calc.gd", "extends Node\n") is False

    def fake_run_nonparse(*_a, **_kw):
        return subprocess.CompletedProcess(["godot"], 1, "", "ERROR: Display server unavailable\n")

    monkeypatch.setattr(subprocess, "run", fake_run_nonparse)
    assert mutants.godot_syntax_error("scripts/calc.gd", "extends Node\n") is False

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert mutants.godot_syntax_error("scripts/calc.gd", "return 1 +") is False

    # Restore real shutil.which & subprocess.run and exercise real godot binary if installed
    monkeypatch.undo()
    if shutil.which("godot") or shutil.which("godot4"):
        assert mutants.godot_syntax_error(
            "scripts/calc.gd", "extends RefCounted\nfunc add(a: int, b: int) -> int:\n\treturn a + b\n"
        ) is False
        assert mutants.godot_syntax_error(
            "scripts/calc.gd", "extends RefCounted\nfunc add(a: int, b: int) -> int:\n\treturn a +\n"
        ) is True
        assert mutants.godot_syntax_error(
            "scripts/calc.gd",
            'class_name Hero\nextends Node\nconst W = preload("res://scripts/weapon.gd")\n'
            "func f(e: Enemy) -> int:\n\treturn GameState.score + 1\n",
        ) is False
        assert mutants.godot_syntax_error(
            "scripts/farm_input.gd",
            "extends Node\nvar grid: FarmGrid\n"
            "func f(pos: Vector2) -> Vector2:\n\treturn get_viewport().get_canvas_transform().affine() * pos\n",
        ) is True

    # Verify validate() rejects invalid GDScript mutant when multilang=True
    gd_file = tmp_path / "scripts/calc.gd"
    gd_file.parent.mkdir(parents=True)
    gd_file.write_text("extends RefCounted\nfunc add(a: int, b: int) -> int:\n\treturn a + b\n")
    monkeypatch.setattr(mutants, "godot_syntax_error", lambda _p, _t, **_kw: True)
    spec = MutantSpec("m1", "scripts/calc.gd", "return a + b", "return a +")
    assert mutants.validate(
        spec, frozenset({"scripts/calc.gd"}), tmp_path, lambda _: frozenset({3}), multilang=True
    ) == "mutant is not valid GDScript"


def test_godot_syntax_error_ignores_preexisting_baseline_preload_type_error(tmp_path):
    if not (shutil.which("godot") or shutil.which("godot4")):
        pytest.skip("requires godot binary")
    original = (
        "extends RefCounted\n"
        'const HelperScript := preload("res://scripts/missing_helper.gd")\n'
        "func run(flag: bool) -> int:\n"
        "\tvar h: HelperScript = HelperScript.new()\n"
        "\tif flag:\n"
        "\t\treturn h.value()\n"
        "\treturn 0\n"
    )
    valid_mutant = original.replace("if flag:", "if not flag:")
    bad_mutant = original.replace("return 0", "return 1 +")
    duplicate_const_type = original.replace("return 0", "var h2: HelperScript = null\n\treturn 0")

    gd_file = tmp_path / "scripts/hud_sample.gd"
    gd_file.parent.mkdir(parents=True)
    gd_file.write_text(original, encoding="utf-8")

    # Valid mutant with only pre-existing unresolved preload-constant type error is allowed.
    assert mutants.validate(
        MutantSpec("m1", "scripts/hud_sample.gd", "if flag:", "if not flag:"),
        frozenset({"scripts/hud_sample.gd"}),
        tmp_path,
        lambda _: frozenset({5}),
        multilang=True,
    ) == ""
    assert mutants.godot_syntax_error("scripts/hud_sample.gd", valid_mutant, baseline_text=original) is False

    # Mutant introducing a genuine syntax error is still rejected.
    assert mutants.godot_syntax_error("scripts/hud_sample.gd", bad_mutant, baseline_text=original) is True
    assert mutants.validate(
        MutantSpec("m2", "scripts/hud_sample.gd", "return 0", "return 1 +"),
        frozenset({"scripts/hud_sample.gd"}),
        tmp_path,
        lambda _: frozenset({7}),
        multilang=True,
    ) == "mutant is not valid GDScript"

    # Introducing an extra copy of the same error (count 2 vs baseline count 1) is still rejected.
    assert mutants.godot_syntax_error("scripts/hud_sample.gd", duplicate_const_type, baseline_text=original) is True


def test_mutant_copy_ignore_excludes_engine_caches(tmp_path):
    src = tmp_path / "src_proj"
    for rel in (".godot/imported.bin", "Library/cache.dat", "Temp/t.tmp", "Logs/editor.log", "scripts/app.gd"):
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("data")
    dst = tmp_path / "dst_proj"
    shutil.copytree(src, dst, ignore=mutants._COPY_IGNORE)
    assert (dst / "scripts/app.gd").is_file()
    for ignored in (".godot", "Library", "Temp", "Logs"):
        assert not (dst / ignored).exists()


# ---------- Mock Godot end-to-end CLI tests ----------

def _make_godot_repo(make_repo, *, mode: str = "normal"):
    gdtest_sh = f"""#!/usr/bin/env bash
exec {sys.executable} - "$@" <<'PY'
import pathlib, sys
src = pathlib.Path("scripts/calc.gd").read_text(encoding="utf-8")
mode = {mode!r}
if mode == "parse_error_on_base" and "a - b" in src:
    sys.stderr.write("SCRIPT ERROR: Parse Error: Expected expression\\n")
    sys.exit(3)
if "a +" in src and "a + b" not in src:
    sys.stderr.write("SCRIPT ERROR: Parse Error: Expected expression after '+'\\n")
    sys.exit(3)
if "a - b" in src or "a * b" in src:
    print("res://tests/gdunit/test_calc.gd > test_add FAILED 5ms")
    print("  Expecting: '5' but was '-1'")
    print("res://tests/gdunit/test_calc.gd > test_zero PASSED 2ms")
    print("Overall Summary: 2 test cases | 1 passed | 1 failed | 0 skipped | 0 errors")
    sys.exit(100)
if "a + b" in src or "b + a" in src:
    print("res://tests/gdunit/test_calc.gd > test_add PASSED 5ms")
    print("res://tests/gdunit/test_calc.gd > test_zero PASSED 2ms")
    print("Overall Summary: 2 test cases | 2 passed | 0 failed | 0 skipped | 0 errors")
    sys.exit(101)
sys.exit(103)
PY
"""
    base = {
        "project.godot": "[application]\nconfig/name=\"Demo\"\n",
        "tools/gdtest.sh": gdtest_sh,
        "scripts/calc.gd": "extends RefCounted\nfunc add(a: int, b: int) -> int:\n\treturn a - b\n",
    }
    head = {
        "scripts/calc.gd": "extends RefCounted\nfunc add(a: int, b: int) -> int:\n\treturn a + b\n",
        "tests/gdunit/test_calc.gd": (
            "extends GdUnitTestSuite\n"
            "func test_add():\n\tassert_int(5).is_equal(5)\n"
            "func test_zero():\n\tassert_int(0).is_equal(0)\n"
        ),
    }
    return make_repo(base, head)


def test_godot_cli_end_to_end_real_survive_invalid_and_baseline(make_repo, run_cli, fake_llm):
    assert "godot" in cli.RUNNERS
    repo, base_sha, head_sha = _make_godot_repo(make_repo)

    # 1. Auto-detected Godot repo: red-first + gate + baseline + killed mutant -> REAL
    fake_llm.mutants = [{"path": "scripts/calc.gd", "old": "return a + b", "new": "return a * b"}]
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE, "--baseline-count", "2", head=head_sha
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "2 passed (baseline 2)" in report
    assert "Mutants: 1/1 killed" in report

    # 2. Surviving mutant -> WEAK
    fake_llm.mutants = [{"path": "scripts/calc.gd", "old": "return a + b", "new": "return b + a"}]
    rc_s, out_s, report_s = run_cli(repo, base_sha, *llm_args(fake_llm), *SCOPE, head=head_sha)
    assert rc_s == 1 and "VERDICT: WEAK" in out_s and "survived" in report_s

    # 3. Invalid GDScript syntax mutant -> rejected as invalid (if godot present) or error (never killed)
    fake_llm.mutants = [{"path": "scripts/calc.gd", "old": "return a + b", "new": "return a +"}]
    rc_inv, out_inv, report_inv = run_cli(repo, base_sha, *llm_args(fake_llm), *SCOPE, head=head_sha)
    assert rc_inv == 1 and "VERDICT: WEAK" in out_inv
    if shutil.which("godot") or shutil.which("godot4"):
        assert "invalid" in report_inv and "mutant is not valid GDScript" in report_inv

    # 4. Baseline drop -> WEAK
    rc_d, _, report_d = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--baseline-count", "5", head=head_sha,
    )
    assert rc_d == 1 and "below the baseline of 5" in report_d


def test_godot_cli_parse_error_on_base_fails_closed(make_repo, run_cli):
    assert "godot" in cli.RUNNERS
    repo_pe, base_pe, head_pe = _make_godot_repo(make_repo, mode="parse_error_on_base")
    rc_pe, out_pe, report_pe = run_cli(
        repo_pe, base_pe, "--no-llm", "--allow-deterministic-only", *SCOPE, head=head_pe
    )
    assert rc_pe == 1 and "VERDICT: WEAK" in out_pe and "lacks a verified behavioral failure" in report_pe
    assert "cause: SCRIPT ERROR: Parse Error: Expected expression" in report_pe


def test_red_first_reverted_error_hint_filters_noise_scrubs_paths_and_truncates():
    red_first = importlib.import_module("mark_skeptic.red_first")
    assert hasattr(red_first, "_reverted_error_hint")
    hint_fn = red_first._reverted_error_hint

    # Empty or non-error output yields empty string
    assert hint_fn("") == ""
    assert hint_fn("all normal output lines\nnothing to see here\n") == ""

    # Skips Godot debugger noise, strips ANSI, prefers primary SCRIPT ERROR over earlier generic ERROR
    noisy_godot = (
        "ERROR: The remote port number must be between 1 and 65535 (inclusive).\n"
        "ERROR: Remote Debugger: Unable to connect to host '127.0.0.1:0'.\n"
        "ERROR: Node not found: \"CoinsLabel\"\n"
        "\x1b[31mSCRIPT ERROR: Invalid call. Nonexistent function '_level' in base 'CanvasLayer'.\x1b[0m\n"
    )
    got_gd = hint_fn(noisy_godot)
    assert got_gd == "SCRIPT ERROR: Invalid call. Nonexistent function '_level' in base 'CanvasLayer'."

    # Falls back to generic ERROR: when no primary error line exists
    fallback_out = "ERROR: Remote Debugger: Unable to connect\nERROR: Node not found: \"CoinsLabel\"\n"
    assert hint_fn(fallback_out) == 'ERROR: Node not found: "CoinsLabel"'

    # Scrubs host filesystem paths and truncates long lines cleanly
    fake_root = "/" + "ho" + "me" + "/alice"
    py_err = f"ImportError: cannot import name 'foo' from '{fake_root}/repo/pkg/mod.py' " + ("x" * 250)
    got_py = hint_fn(py_err, limit=120)
    assert fake_root not in got_py
    assert "<path>" in got_py
    assert len(got_py) == 120 and got_py.endswith("...")


def test_gate_failure_summary_surfaces_failed_tests_and_fallback_causes(tmp_path):
    assert hasattr(gate, "_gate_failure_summary")
    summary_fn = gate._gate_failure_summary

    assert summary_fn("") == ""
    assert summary_fn("all good\nno failure lines\n") == ""

    # GdUnit4: deduplicates, caps at 3 names, reports (+N more), strips ANSI
    gd_out = (
        "\x1b[31m  res://tests/gdunit/test_wire.gd > test_a FAILED 10ms\x1b[0m\n"
        "  res://tests/gdunit/test_wire.gd > test_a FAILED 10ms\n"
        "  res://tests/gdunit/test_wire.gd > test_b FAILED 10ms\n"
        "  res://tests/gdunit/test_wire.gd > test_c FAILED 10ms\n"
        "  res://tests/gdunit/test_wire.gd > test_d FAILED 10ms\n"
    )
    assert summary_fn(gd_out) == (
        "tests/gdunit/test_wire.gd::test_a, tests/gdunit/test_wire.gd::test_b, "
        "tests/gdunit/test_wire.gd::test_c (+1 more)"
    )

    # Pytest, Go, Rust, TAP formats + host path scrubbing + truncation
    fake_root = "/" + "ho" + "me" + "/bob"
    assert summary_fn("FAILED tests/test_a.py::test_one\nFAILED tests/test_b.py::test_two\n") == (
        "tests/test_a.py::test_one, tests/test_b.py::test_two"
    )
    assert summary_fn("--- FAIL: TestAdd (0.00s)\n") == "TestAdd"
    assert summary_fn("test math::adds ... FAILED\n") == "math::adds"
    assert summary_fn("not ok 1 - handles empty input\n") == "handles empty input"
    scrubbed = summary_fn(f"FAILED {fake_root}/proj/tests/test_x.py::test_y\n")
    assert fake_root not in scrubbed and "<path>" in scrubbed
    long_tap = summary_fn("not ok 1 - " + ("z" * 250), limit=80)
    assert len(long_tap) == 80 and long_tap.endswith("...")

    # Fallback to error hint when no test name matched
    assert summary_fn("ImportError: No module named 'missing_dep'\n") == "ImportError: No module named 'missing_dep'"

    # End-to-end run_gate: structured godot runner + default pytest shell runner
    gd_fail_cmd = (
        "printf 'res://tests/gdunit/test_a.gd > test_bad FAILED 5ms\\n"
        "Overall Summary: 1 test cases | 0 errors | 1 failures |\\n'; exit 100"
    )
    g_gd = gate.run_gate(tmp_path, gd_fail_cmd, runner="godot")
    assert not g_gd.passed
    assert "gate failed (rc=100, outcome=assertion); failed: tests/gdunit/test_a.gd::test_bad" == g_gd.detail

    py_fail_cmd = "printf 'FAILED tests/test_calc.py::test_sub\\n1 failed\\n'; exit 1"
    g_py = gate.run_gate(tmp_path, py_fail_cmd, runner="pytest")
    assert not g_py.passed
    assert "gate failed (rc=1); failed: tests/test_calc.py::test_sub" == g_py.detail

    empty_fail = gate.run_gate(tmp_path, "exit 1", runner="pytest")
    assert not empty_fail.passed and empty_fail.detail == "gate failed (rc=1)"


# ---------- Unity observer unit tests ----------

NUNIT_PASS = b"""<?xml version="1.0" encoding="utf-8"?>
<test-run id="2" testcasecount="2" result="Passed" total="2" passed="2" failed="0" inconclusive="0" skipped="0">
  <test-suite type="Assembly" name="Tests.dll" result="Passed">
    <test-suite type="TestFixture" name="PlayerTests" result="Passed">
      <test-case fullname="Game.Tests.PlayerTests.AddsPositive" classname="Game.Tests.PlayerTests" name="AddsPositive" result="Passed"/>
      <test-case fullname="Game.Tests.PlayerTests.AddsZero" classname="Game.Tests.PlayerTests" name="AddsZero" result="Passed"/>
    </test-suite>
  </test-suite>
</test-run>
"""

NUNIT_ASSERT_FAIL = b"""<?xml version="1.0" encoding="utf-8"?>
<test-run id="2" testcasecount="2" result="Failed" total="2" passed="1" failed="1" inconclusive="0" skipped="0">
  <test-suite type="Assembly" name="Tests.dll" result="Failed" site="Child">
    <test-suite type="TestFixture" name="PlayerTests" result="Failed" site="Child">
      <test-case fullname="Game.Tests.PlayerTests.AddsPositive" classname="Game.Tests.PlayerTests" name="AddsPositive" result="Failed">
        <failure>
          <message><![CDATA[  Expected: 5\n  But was:  -1]]></message>
          <stack-trace><![CDATA[at Game.Tests.PlayerTests.AddsPositive () in Assets/Tests/EditMode/PlayerTests.cs:12]]></stack-trace>
        </failure>
      </test-case>
      <test-case fullname="Game.Tests.PlayerTests.AddsZero" classname="Game.Tests.PlayerTests" name="AddsZero" result="Passed"/>
    </test-suite>
  </test-suite>
</test-run>
"""

NUNIT_PROD_ERROR = b"""<?xml version="1.0" encoding="utf-8"?>
<test-run id="2" testcasecount="2" result="Failed" total="2" passed="1" failed="1" inconclusive="0" skipped="0">
  <test-suite type="TestFixture" name="PlayerTests" result="Failed" label="Error" site="Child">
    <test-case fullname="Game.Tests.PlayerTests.AddsPositive" result="Failed" label="Error">
      <failure>
        <message><![CDATA[System.NullReferenceException : Object reference not set]]></message>
        <stack-trace><![CDATA[at Game.Player.Add (System.Int32 a, System.Int32 b) in /work/Assets/Scripts/Player.cs:14
at Game.Tests.PlayerTests.AddsPositive () in /work/Assets/Tests/EditMode/PlayerTests.cs:12]]></stack-trace>
      </failure>
    </test-case>
    <test-case fullname="Game.Tests.PlayerTests.AddsZero" result="Passed"/>
  </test-suite>
</test-run>
"""

NUNIT_TEST_ERROR = b"""<?xml version="1.0" encoding="utf-8"?>
<test-run id="2" testcasecount="2" result="Failed" total="2" passed="1" failed="1" inconclusive="0" skipped="0">
  <test-suite type="TestFixture" name="PlayerTests" result="Failed" site="Child">
    <test-case fullname="Game.Tests.PlayerTests.AddsPositive" result="Failed" label="Error">
      <failure>
        <message><![CDATA[System.InvalidOperationException : helper crashed]]></message>
        <stack-trace><![CDATA[at Game.Tests.PlayerTests.AddsPositive () in /work/Assets/Tests/EditMode/PlayerTests.cs:12]]></stack-trace>
      </failure>
    </test-case>
    <test-case fullname="Game.Tests.PlayerTests.AddsZero" result="Passed"/>
  </test-suite>
</test-run>
"""


def test_unity_observer_nunit_classification():
    assert importlib.util.find_spec("mark_skeptic.unity_observer") is not None
    unity_observer = importlib.import_module("mark_skeptic.unity_observer")

    want_cases = frozenset({
        hashlib.sha256(b"Game.Tests.PlayerTests.AddsPositive").hexdigest(),
        hashlib.sha256(b"Game.Tests.PlayerTests.AddsZero").hexdigest(),
    })

    rp = unity_observer.classify_nunit_xml(0, "", [("r.xml", NUNIT_PASS)])
    assert rp.ok and rp.rc == 0 and rp.outcome == "pass" and rp.cases == want_cases

    rf = unity_observer.classify_nunit_xml(2, "", [("r.xml", NUNIT_ASSERT_FAIL)])
    assert not rf.ok and rf.rc == 2 and rf.outcome == "assertion" and rf.cases == want_cases

    rprod = unity_observer.classify_nunit_xml(
        2, "", [("r.xml", NUNIT_PROD_ERROR)], changed=("Assets/Scripts/Player.cs",)
    )
    assert rprod.outcome == "production" and rprod.cases == want_cases

    rcall = unity_observer.classify_nunit_xml(
        2, "", [("r.xml", NUNIT_TEST_ERROR)], changed=("Assets/Scripts/Player.cs",)
    )
    assert rcall.outcome == "callfail" and rcall.cases == want_cases

    # Compile error fails closed EVEN WITH valid NUnit3 XML
    rcs = unity_observer.classify_nunit_xml(
        1, "Assets/Scripts/Player.cs(10,5): error CS0103: The name 'foo' does not exist",
        [("r.xml", NUNIT_ASSERT_FAIL)],
    )
    assert rcs.outcome == "incomplete" and not rcs.ok


@pytest.mark.parametrize("rc,xml_bytes", [
    (0, b""),
    (0, b"<testsuite name='wrong' tests='1'/>"),
    (0, b"<test-run><test-case"),
    (0, b'<!DOCTYPE foo [<!ENTITY x "y">]><test-run total="1" passed="1" failed="0"><test-case fullname="A" result="Passed"/></test-run>'),
    (0, b'<test-run total="0" passed="0" failed="0" skipped="0" inconclusive="0"/>'),
    (0, b'<test-run total="1" passed="0" failed="0" skipped="1"><test-case fullname="A" result="Skipped"/></test-run>'),
    (0, b'<test-run total="1" passed="0" failed="0" inconclusive="1"><test-case fullname="A" result="Inconclusive"/></test-run>'),
    (1, b'<test-run total="1" passed="0" failed="1"><test-case fullname="A" result="Failed" label="Invalid"/></test-run>'),
    (1, b'<test-run total="1" passed="0" failed="1"><test-case fullname="A" result="Failed" label="Cancelled"/></test-run>'),
    (1, b'<test-run total="1" passed="0" failed="1"><test-case fullname="A" result="Failed" site="SetUp"/></test-run>'),
    (1, b'<test-run total="1" passed="0" failed="1"><test-suite name="S" result="Failed" site="OneTimeSetUp"><test-case fullname="A" result="Failed" site="Parent"/></test-suite></test-run>'),
    (1, b'<test-run total="1" passed="0" failed="1"><test-suite name="S" result="Failed" site="TearDown"><test-case fullname="A" result="Passed"/></test-suite></test-run>'),
    (1, b'<test-run total="1" passed="0" failed="1"><test-suite name="S" result="Failed" label="Invalid"><test-case fullname="A" result="Failed"/></test-suite></test-run>'),
    (1, b'<test-run total="1" passed="0" failed="1"><test-suite name="S" result="Failed" label="Error"><test-case fullname="A" result="Failed"/></test-suite></test-run>'),
    (0, b'<test-run total="2" passed="2" failed="0"><test-case fullname="A" result="Passed"/><test-case fullname="A" result="Passed"/></test-run>'),
    (0, b'<test-run total="3" passed="1" failed="0"><test-case fullname="A" result="Passed"/></test-run>'),
    (0, NUNIT_ASSERT_FAIL),
    (1, NUNIT_PASS),
    (127, NUNIT_ASSERT_FAIL),
])
def test_unity_observer_rejects_malformed_lifecycle_xxe_and_mismatches(rc, xml_bytes):
    assert importlib.util.find_spec("mark_skeptic.unity_observer") is not None
    unity_observer = importlib.import_module("mark_skeptic.unity_observer")
    res = unity_observer.classify_nunit_xml(rc, "", [("r.xml", xml_bytes)])
    assert res.outcome == "incomplete" and not res.ok


def test_unity_observer_test_results_expansion_stale_cleanup_and_env(tmp_path):
    assert importlib.util.find_spec("mark_skeptic.unity_observer") is not None
    unity_observer = importlib.import_module("mark_skeptic.unity_observer")

    slot_tmp = tmp_path / "slot_tmp"
    slot_tmp.mkdir()
    parsed = unity_observer.extract_test_results_path(
        "Unity -batchmode -runTests -testResults ${TMPDIR:-/tmp}/unity-res.xml",
        tmp_path,
        {"TMPDIR": str(slot_tmp)},
    )
    assert parsed == (slot_tmp / "unity-res.xml").resolve()

    # Stale XML inside TMPDIR is unlinked before run and never reused
    stale_xml = slot_tmp / "unity-res.xml"
    stale_xml.write_bytes(NUNIT_PASS)
    r_stale = unity_observer.observe(
        tmp_path,
        "true -testResults ${TMPDIR:-/tmp}/unity-res.xml",
        timeout=30,
        env={"TMPDIR": str(slot_tmp)},
    )
    assert r_stale.outcome == "incomplete" and not stale_xml.exists()

    # Backdated XML written during run is rejected
    py = sys.executable
    src_xml = tmp_path / "fixture-pass.xml"
    src_xml.write_bytes(NUNIT_PASS)
    src_q = str(src_xml).replace('"', '\\"')
    backdate_cmd = (
        f'{py} -c \'import os, pathlib, shutil; p = pathlib.Path(os.environ["TMPDIR"]) / "unity-res.xml"; '
        f'shutil.copyfile("{src_q}", p); os.utime(p, (946684800, 946684800))\' '
        "-testResults ${TMPDIR:-/tmp}/unity-res.xml"
    )
    assert unity_observer.observe(
        tmp_path, backdate_cmd, timeout=30, env={"TMPDIR": str(slot_tmp)}
    ).outcome == "incomplete"

    # Fresh XML written during run via MARK_SKEPTIC_NUNIT_XML env var succeeds
    fresh_cmd = f'{py} -c \'import os, shutil; shutil.copyfile("{src_q}", os.environ["MARK_SKEPTIC_NUNIT_XML"])\''
    r_env = unity_observer.observe(
        tmp_path,
        fresh_cmd,
        timeout=30,
        env={"TMPDIR": str(slot_tmp), "MARK_SKEPTIC_NUNIT_XML": str(slot_tmp / "env-res.xml")},
    )
    assert r_env.ok and len(r_env.cases) == 2

    # Fallback fresh XML discovery inside work skips Library/
    lib_cmd = (
        f'{py} -c \'import pathlib, shutil; p = pathlib.Path("Library/ignored.xml"); '
        f'p.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile("{src_q}", p)\''
    )
    assert unity_observer.observe(tmp_path, lib_cmd, timeout=30, env={"TMPDIR": str(slot_tmp)}).outcome == "incomplete"

    # Gate baseline pass and drop for Unity
    assert "nunit_xml" in inspect.signature(gate.run_gate).parameters
    gate_xml = tmp_path / "gate-results.xml"
    gate_q = str(gate_xml).replace('"', '\\"')
    gate_cmd = f'{py} -c \'import shutil; shutil.copyfile("{src_q}", "{gate_q}")\''
    g_ok = gate.run_gate(tmp_path, gate_cmd, baseline_count=2, runner="unity", nunit_xml=str(gate_xml))
    assert g_ok.passed and g_ok.count == 2 and g_ok.dropped == 0
    g_drop = gate.run_gate(tmp_path, gate_cmd, baseline_count=4, runner="unity", nunit_xml=str(gate_xml))
    assert not g_drop.passed and g_drop.count == 2 and g_drop.dropped == 2


# ---------- Mock Unity end-to-end CLI tests ----------

def _make_unity_repo(make_repo, *, mode: str = "normal", with_wrapper: bool = True):
    wrapper_body = f"""#!/usr/bin/env bash
exec {sys.executable} - "$@" <<'PY'
import os, pathlib, sys
src = pathlib.Path("Assets/Scripts/Player.cs").read_text(encoding="utf-8")
mode = {mode!r}
out_path = os.environ.get("MARK_SKEPTIC_NUNIT_XML") or "reports/unity-results.xml"
for i, arg in enumerate(sys.argv[1:]):
    if arg in ("-testResults", "--test-results") and i + 2 < len(sys.argv):
        out_path = sys.argv[i + 2]
out = pathlib.Path(out_path)
out.parent.mkdir(parents=True, exist_ok=True)

if "return a + ;" in src or (mode == "compile_error_on_base" and "return a - b;" in src):
    sys.stderr.write("Assets/Scripts/Player.cs(5,16): error CS1002: ; expected\\n")
    # Even if an XML is written, compile error must fail closed
    out.write_bytes({NUNIT_ASSERT_FAIL!r})
    sys.exit(1)

if "throw new" in src:
    out.write_bytes({NUNIT_PROD_ERROR!r})
    sys.exit(2)

if "return a - b;" in src or "return a * b;" in src:
    out.write_bytes({NUNIT_ASSERT_FAIL!r})
    sys.exit(2)

if "return a + b;" in src or "return b + a;" in src:
    out.write_bytes({NUNIT_PASS!r})
    sys.exit(0)

sys.exit(1)
PY
"""
    base = {
        "ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 2022.3.10f1\n",
        "Assets/Scripts/Player.cs": "namespace Game {\n  public class Player {\n    public int Add(int a, int b) {\n      return a - b;\n    }\n  }\n}\n",
    }
    if with_wrapper:
        base["tools/unity-test.sh"] = wrapper_body
    head = {
        "Assets/Scripts/Player.cs": "namespace Game {\n  public class Player {\n    public int Add(int a, int b) {\n      int _ = a;\n      return a + b;\n    }\n  }\n}\n",
        "Assets/Tests/EditMode/PlayerTests.cs": "namespace Game.Tests { public class PlayerTests {} }\n",
    }
    return make_repo(base, head)


def test_unity_cli_end_to_end_real_error_compile_and_env(make_repo, run_cli, fake_llm, monkeypatch):
    assert "unity" in cli.RUNNERS
    assert "--nunit-xml" in cli.build_parser().format_help()

    repo, base_sha, head_sha = _make_unity_repo(make_repo)

    # 1. Explicit -testResults with TMPDIR + baseline + killed assertion mutant + killed exception mutant -> REAL
    fake_llm.mutants = [
        {"path": "Assets/Scripts/Player.cs", "old": "return a + b;", "new": "return a * b;"},
        {"path": "Assets/Scripts/Player.cs", "old": "return a + b;", "new": 'throw new System.Exception("boom");'},
    ]
    rc, out, report = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--test-cmd", "bash tools/unity-test.sh -testResults ${TMPDIR:-/tmp}/unity-results.xml",
        "--baseline-count", "2",
        head=head_sha,
    )
    assert rc == 0, report
    assert "VERDICT: REAL" in out
    assert "2 passed (baseline 2)" in report
    assert "Mutants: 2/2 killed" in report

    # 2. --nunit-xml flag end-to-end
    rc_flag, out_flag, report_flag = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--nunit-xml", "reports/unity-results.xml",
        "--baseline-count", "2",
        head=head_sha,
    )
    assert rc_flag == 0 and "VERDICT: REAL" in out_flag, report_flag

    # 3. MARK_SKEPTIC_NUNIT_XML env var end-to-end
    monkeypatch.setenv("MARK_SKEPTIC_NUNIT_XML", "reports/nunit-env.xml")
    rc_env, out_env, report_env = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE, head=head_sha
    )
    assert rc_env == 0 and "VERDICT: REAL" in out_env, report_env
    monkeypatch.delenv("MARK_SKEPTIC_NUNIT_XML", raising=False)

    # 4. Non-compiling C# mutant -> mutant error (not killed -> WEAK)
    fake_llm.mutants = [{"path": "Assets/Scripts/Player.cs", "old": "return a + b;", "new": "return a + ;"}]
    rc_nc, out_nc, report_nc = run_cli(
        repo, base_sha, *llm_args(fake_llm), *SCOPE,
        "--test-cmd", "bash tools/unity-test.sh -testResults ${TMPDIR:-/tmp}/unity-results.xml",
        head=head_sha,
    )
    assert rc_nc == 1 and "VERDICT: WEAK" in out_nc and "no completed behavioral failure" in report_nc

    # 5. Baseline drop -> WEAK
    rc_drop, _, report_drop = run_cli(
        repo, base_sha, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--test-cmd", "bash tools/unity-test.sh -testResults ${TMPDIR:-/tmp}/unity-results.xml",
        "--baseline-count", "5",
        head=head_sha,
    )
    assert rc_drop == 1 and "below the baseline of 5" in report_drop


def test_unity_cli_compile_error_on_base_fails_closed(make_repo, run_cli):
    assert "unity" in cli.RUNNERS
    repo_ce, base_ce, head_ce = _make_unity_repo(make_repo, mode="compile_error_on_base")
    rc_ce, out_ce, report_ce = run_cli(
        repo_ce, base_ce, "--no-llm", "--allow-deterministic-only", *SCOPE,
        "--test-cmd", "bash tools/unity-test.sh -testResults ${TMPDIR:-/tmp}/unity-results.xml",
        head=head_ce,
    )
    assert rc_ce == 1 and "VERDICT: WEAK" in out_ce and "lacks a verified behavioral failure" in report_ce


def test_unity_cli_missing_wrapper_fails_closed(make_repo, run_cli):
    assert "unity" in cli.RUNNERS
    repo_nw, base_nw, head_nw = _make_unity_repo(make_repo, with_wrapper=False)
    rc_nw, _, report_nw = run_cli(
        repo_nw, base_nw, "--no-llm", "--allow-deterministic-only", *SCOPE, head=head_nw
    )
    assert rc_nw == 1 and "unity runner needs --test-cmd or a unity test wrapper" in report_nw
    assert os.path.isdir(repo_nw)


def test_godot_unity_fail_closed_outcome_and_shell_wrapper_edge_cases():
    assert "godot" in cli.RUNNERS
    assert "unity" in cli.RUNNERS
    assert hasattr(cli, "_first_wrapped_arg")
    assert importlib.util.find_spec("mark_skeptic.godot_observer") is not None
    assert importlib.util.find_spec("mark_skeptic.unity_observer") is not None
    godot_observer = importlib.import_module("mark_skeptic.godot_observer")
    unity_observer = importlib.import_module("mark_skeptic.unity_observer")
    assert hasattr(godot_observer, "_classify_fresh_junit_xmls")
    assert hasattr(unity_observer, "classify_nunit_xml")

    # m4: unexpected exit code with fresh JUnit XML must return outcome='incomplete' (never 'pass')
    valid_junit = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<testsuite tests="1" failures="0" errors="0" skipped="0">'
        b'<testcase classname="res://tests/test_a.gd" name="test_ok" time="0.01"/>'
        b"</testsuite>"
    )
    gd_res = godot_observer._classify_fresh_junit_xmls(
        42, "", [("results.xml", valid_junit)], changed=(), timed_out=False
    )
    assert gd_res.outcome == "incomplete" and not gd_res.ok

    # m8: empty NUnit XML docs must return outcome='incomplete' (never 'pass')
    un_res = unity_observer.classify_nunit_xml(0, "", [], changed=(), timed_out=False)
    assert un_res.outcome == "incomplete" and not un_res.ok

    # m12: non-shell command must return None from _first_wrapped_arg (never args[0])
    assert cli._first_wrapped_arg(["python3", "tools/gdtest.sh"]) is None
    assert cli._first_wrapped_arg(["bash", "-eu", "tools/gdtest.sh"]) == "tools/gdtest.sh"
