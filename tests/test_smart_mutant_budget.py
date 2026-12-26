"""Smart mutant budget: Ollama think=False, diff-scaled caps, anti-equivalence prompt, comment-only trivial filter."""
from __future__ import annotations

import pytest
from conftest import BASE_CALC, FIXED_CALC, GOOD_TEST

from mark_skeptic import llm, mutants
from mark_skeptic.models import MutantSpec


def _py_diff(path: str, added_lines: list[str]) -> str:
    body = "\n".join(f"+{line}" for line in added_lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,1 +1,{len(added_lines)} @@\n"
        f"{body}\n"
    )


# ---------- Ollama think: False (never sent on OpenAI) ----------

def test_ollama_payload_disables_thinking(fake_llm):
    fake_llm.mutants = [{"path": "a.py", "old": "x", "new": "y"}]
    llm.propose_mutants("DIFF", fake_llm.url, "m1")
    path, body = fake_llm.requests[0]
    assert path == "/api/chat"
    assert body.get("think") is False


def test_openai_payload_never_sends_think(fake_llm):
    fake_llm.mutants = [{"path": "a.py", "old": "x", "new": "y"}]
    llm.propose_mutants("DIFF", fake_llm.url + "/v1", "m1")
    llm.propose_mutants("DIFF", fake_llm.url, "m1", api="openai")
    assert len(fake_llm.requests) == 2
    for path, body in fake_llm.requests:
        assert path == "/v1/chat/completions"
        assert "think" not in body


def test_chat_direct_think_flag_ollama_vs_openai(fake_llm):
    llm.chat("prompt", llm.MUTANT_SCHEMA, fake_llm.url, "m1")
    llm.chat("prompt", llm.MUTANT_SCHEMA, fake_llm.url + "/v1", "m1")
    assert fake_llm.requests[0][0] == "/api/chat"
    assert fake_llm.requests[0][1].get("think") is False
    assert fake_llm.requests[1][0] == "/v1/chat/completions"
    assert "think" not in fake_llm.requests[1][1]


# ---------- Diff-scaled mutant cap & line counting ----------

def test_count_changed_prod_lines_ignores_headers_blanks_comments_tests_lockfiles_binary():
    assert hasattr(llm, "count_changed_prod_lines")
    diff = (
        "diff --git a/src/app.py b/src/app.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,2 +1,9 @@\n"
        " def calc(a, b):\n"
        "+    # comment line\n"
        "+\n"
        "+    left = a\n"
        "+    right = b  # inline comment\n"
        "+    total = left + right\n"
        "+    return total\n"
        "diff --git a/tests/test_app.py b/tests/test_app.py\n"
        "--- a/tests/test_app.py\n"
        "+++ b/tests/test_app.py\n"
        "@@ -1,1 +1,5 @@\n"
        "+def test_one():\n"
        "+    assert True\n"
        "diff --git a/pkg/calc_test.go b/pkg/calc_test.go\n"
        "--- a/pkg/calc_test.go\n"
        "+++ b/pkg/calc_test.go\n"
        "@@ -1,1 +1,3 @@\n"
        "+func TestAdd(t *testing.T) {}\n"
        "diff --git a/package-lock.json b/package-lock.json\n"
        "--- a/package-lock.json\n"
        "+++ b/package-lock.json\n"
        "@@ -1,1 +1,4 @@\n"
        '+  "version": "2.0.0",\n'
        '+  "lockfileVersion": 3\n'
        "diff --git a/assets/icon.png b/assets/icon.png\n"
        "Binary files a/assets/icon.png and b/assets/icon.png differ\n"
        "diff --git a/assets/blob.bin b/assets/blob.bin\n"
        "GIT binary patch\n"
        "literal 4\n"
        "LcmZQzU|<0R00031\n"
        "diff --git a/src/removed.py b/src/removed.py\n"
        "deleted file mode 100644\n"
        "--- a/src/removed.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-old = 1\n"
    )
    assert llm.count_changed_prod_lines(diff) == 4


def test_count_changed_prod_lines_respects_language_comment_syntax():
    assert hasattr(llm, "count_changed_prod_lines")
    c_diff = (
        "diff --git a/src/add.c b/src/add.c\n"
        "--- a/src/add.c\n"
        "+++ b/src/add.c\n"
        "@@ -1,1 +1,9 @@\n"
        "+#include <stdio.h>\n"
        "+// single-line comment\n"
        "+/* multi-line\n"
        "+ * block comment\n"
        "+ */\n"
        "+int x = 1;\n"
        '+const char *u = "/* not a comment";\n'
    )
    assert llm.count_changed_prod_lines(c_diff) == 3

    rs_diff = (
        "diff --git a/src/lib.rs b/src/lib.rs\n"
        "--- a/src/lib.rs\n"
        "+++ b/src/lib.rs\n"
        "@@ -1,1 +1,7 @@\n"
        "+#[derive(Debug)]\n"
        "+fn f<'a>(s: &'a str) -> &'a str { /* block\n"
        "+ * middle\n"
        "+ */\n"
        "+    // comment\n"
        "+    s\n"
        "+}\n"
    )
    assert llm.count_changed_prod_lines(rs_diff) == 4

    css_diff = (
        "diff --git a/web/app.css b/web/app.css\n"
        "--- a/web/app.css\n"
        "+++ b/web/app.css\n"
        "@@ -1,1 +1,4 @@\n"
        "+/* header comment */\n"
        "+#nav { color: #fff; }\n"
        "+* { margin: 0; }\n"
    )
    assert llm.count_changed_prod_lines(css_diff) == 2


def test_count_changed_prod_lines_respects_runner_and_test_globs():
    assert hasattr(llm, "count_changed_prod_lines")
    diff = (
        _py_diff("checks/verify.py", ["assert ok", "assert done"])
        + _py_diff("tests/helper.py", ["x = 1"])
        + _py_diff("pkg/calc_test.go", ["func TestA() {}"])
    )
    assert llm.count_changed_prod_lines(diff, runner="auto") == 2
    assert llm.count_changed_prod_lines(diff, runner="pytest") == 3
    assert llm.count_changed_prod_lines(diff, runner="auto", test_globs=("checks/*",)) == 2
    assert llm._parse_diff_path("b/src/app.py") == "src/app.py"
    assert llm._parse_diff_path("/dev/null") is None
    assert llm._parse_diff_path("") is None


@pytest.mark.parametrize("n_lines,max_mutants,expected", [
    (0, 12, 12),
    (0, 7, 7),
    (1, 12, 1),
    (2, 12, 2),
    (4, 12, 4),
    (9, 12, 9),
    (12, 12, 12),
    (15, 12, 12),
    (15, 6, 6),
    (1, 1, 1),
])
def test_effective_max_mutants_scaling(n_lines, max_mutants, expected):
    assert hasattr(llm, "effective_max_mutants")
    diff = _py_diff("src/app.py", [f"x_{i} = {i}" for i in range(n_lines)]) if n_lines else "DIFF"
    assert llm.effective_max_mutants(diff, max_mutants=max_mutants) == expected


def test_effective_max_mutants_unified_zero_prod_lines_caps_at_one():
    assert hasattr(llm, "effective_max_mutants")
    comment_only = _py_diff("src/app.py", ["# comment only"])
    deletion_only = (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,2 +1,1 @@\n"
        " def f():\n"
        "-    return 1\n"
    )
    assert llm.effective_max_mutants(comment_only, max_mutants=12) == 1
    assert llm.effective_max_mutants(deletion_only, max_mutants=12) == 1
    assert llm.effective_max_mutants("DIFF", max_mutants=12) == 12


def test_propose_mutants_scales_schema_prompt_and_slices_response(fake_llm):
    fake_llm.mutants = [{"path": "src/app.py", "old": f"x_{i} = {i}", "new": f"x_{i} = {i + 1}"} for i in range(15)]

    diff4 = _py_diff("src/app.py", [f"x_{i} = {i}" for i in range(4)])
    specs4 = llm.propose_mutants(diff4, fake_llm.url, "m1")
    assert len(specs4) == 4
    _path, body4 = fake_llm.requests[-1]
    assert body4["format"]["properties"]["mutants"]["maxItems"] == 4
    prompt4 = body4["messages"][0]["content"]
    assert "at most 4; fewer is better" in prompt4
    assert '"maxItems": 4' in prompt4

    diff1 = _py_diff("src/app.py", ["x_0 = 0"])
    specs1 = llm.propose_mutants(diff1, fake_llm.url, "m1")
    assert len(specs1) == 1
    assert fake_llm.requests[-1][1]["format"]["properties"]["mutants"]["maxItems"] == 1

    diff15 = _py_diff("src/app.py", [f"x_{i} = {i}" for i in range(15)])
    specs15 = llm.propose_mutants(diff15, fake_llm.url, "m1")
    assert len(specs15) == 12
    assert fake_llm.requests[-1][1]["format"]["properties"]["mutants"]["maxItems"] == 12

    specs_capped = llm.propose_mutants(diff15, fake_llm.url, "m1", max_mutants=3)
    assert len(specs_capped) == 3
    assert fake_llm.requests[-1][1]["format"]["properties"]["mutants"]["maxItems"] == 3


def test_mutant_prompt_and_schema_exports_and_anti_equivalence_guidance():
    assert llm.MUTANT_SCHEMA["properties"]["mutants"].get("minItems") == 1
    assert llm.MUTANT_SCHEMA["properties"]["mutants"]["maxItems"] == llm.MAX_MUTANTS
    prompt = llm.MUTANT_PROMPT
    assert f"at least 1 and at most {llm.MAX_MUTANTS}; fewer is better" in prompt
    assert "never return an empty list" in prompt
    assert "breaks the changed logic directly" in prompt
    assert "no-op early returns" in prompt
    assert "NEVER pad" in prompt
    assert "comment-only" in prompt
    assert "path_join" in prompt
    assert "trim_suffix" in prompt
    assert "unreachable" in prompt
    assert "default initializers" in prompt


def test_mutant_prompt_excludes_bijective_cache_keys_and_collapsed_defaults():
    prompt = llm.mutant_prompt(2)
    assert "equality-only" in prompt
    assert "cache" in prompt
    assert "x + 1" in prompt
    assert "replace it with a constant" in prompt
    assert "collapse" in prompt


def test_cli_forwards_max_mutants_and_scales_budget_end_to_end(make_repo, run_cli, fake_llm):
    fixed = (
        "def add(a, b):\n"
        "    left = a\n"
        "    right = b\n"
        "    total = left + right\n"
        "    return total\n"
    )
    repo, base, head = make_repo({"calc.py": BASE_CALC, "tests/__init__.py": ""},
                                 {"calc.py": fixed, "tests/test_calc.py": GOOD_TEST})
    fake_llm.mutants = [{"path": "calc.py", "old": "left + right", "new": "left * right"}]
    rc, out, _report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake",
                               "--max-mutants", "3", head=head)
    assert rc == 0, out
    _path, body = fake_llm.requests[-1]
    assert body.get("think") is False
    assert body["format"]["properties"]["mutants"]["maxItems"] == 3


# ---------- Deterministic comment/whitespace-only trivial filter ----------

@pytest.mark.parametrize("path,old,new", [
    # Python (#)
    ("a.py", "x = 1", "x = 1"),
    ("a.py", "def f():", "def f(): # dummy"),
    ("a.py", "x = 1", "x = 1  # note"),
    ("a.py", "x = 1  # old", "x = 1  # new"),
    ("a.py", "x = 1  # old", "x = 1"),
    ("a.py", "x = 1\ny = 2", "x = 1\n# added comment\ny = 2"),
    ("a.py", 'url = "http://a"', 'url = "http://a"  # ok'),
    ("a.py", 'color = "#ff0000"', 'color = "#ff0000" # red'),
    ("a.py", "a+b", "a + b"),
    ("a.py", "return (a + b)", "return (\n    a + b\n)"),
    # GDScript / Shell / YAML / Ruby (#)
    ("player.gd", "func f():", "func f(): # dummy"),
    ("player.gd", 'var p = "res://a.gd"', 'var p = "res://a.gd"  # path'),
    ("run.sh", "echo ok", "echo ok # note"),
    ("run.sh", "echo 'a\\'", "echo 'a\\' # note"),
    ("cfg.yml", "port: 8080", "port: 8080  # default"),
    ("cfg.yaml", "host: localhost", "host: localhost # local"),
    ("app.rb", "x = 1", "x = 1 # note"),
    # JS / TS / C / C++ / Rust / Go / Java / C# (// and /* */)
    ("app.js", "return a;", "return a; // noop"),
    ("app.ts", "return a;", "return a; // noop"),
    ("app.c", "return a;", "return a; // noop"),
    ("app.cpp", "return a;", "return a; // noop"),
    ("lib.rs", "return a;", "return a; // noop"),
    ("main.go", "return a", "return a // noop"),
    ("App.java", "return a;", "return a; // noop"),
    ("App.cs", "return a;", "return a; // noop"),
    ("app.js", "return a;", "return a; /* noop */"),
    ("app.js", "return// note\na;", "return a;"),
    ("app.js", "return a;\n// note\nreturn b;", "return a;\nreturn b;"),
    ("app.c", "return/* note */a;", "return a;"),
    ("app.c", "int x = 1;", "/* before */\nint x = 1;\n// after"),
    ("lib.rs", "return a;", "/* outer /* inner */ still */ return a;"),
    ("lib.rs", "fn f<'a>(s: &'a str) -> &'a str { s }", "fn f<'a>(s: &'a str) -> &'a str { s } // ok"),
    ("app.cpp", "int n = 1'000'000;", "int n = 1'000'000; // million"),
    ("app.c", "char c = '\"';", "char c = '\"'; // quote char"),
    ("app.c", "char c = '\\'';", "char c = '\\''; // escaped quote"),
    ("main.go", "p := `C:\\`", "p := `C:\\` // path"),
    # CSS (/* */)
    ("style.css", "color: #fff;", "color: #fff; /* white */"),
])
def test_is_trivial_filters_comment_and_whitespace_only_edits(path, old, new):
    assert mutants.is_trivial(MutantSpec("m1", path, old, new)) is True


@pytest.mark.parametrize("path,old,new", [
    # String literals containing # or //
    ("a.py", 'url = "http://a"', 'url = "http://b"'),
    ("a.py", 'color = "#ff0000"', 'color = "#00ff00"'),
    ("a.py", "color = '#ff0000'", "color = '#00ff00'"),
    ("a.py", 'doc = """a\n# b\n"""', 'doc = """a\n# c\n"""'),
    ("a.py", 'msg = "hello world"', 'msg = "helloworld"'),
    ("player.gd", 'var u = "res://a.gd"', 'var u = "res://b.gd"'),
    ("player.gd", 'var c = "#fff"', 'var c = "#000"'),
    ("app.js", 'const u = "http://x";', 'const u = "http://y";'),
    ("app.js", "const u = 'http://x';", "const u = 'http://y';"),
    ("app.ts", "const u = `http://x`;", "const u = `http://y`;"),
    ("app.c", 'const char *u = "http://x";', 'const char *u = "http://y";'),
    ("lib.rs", 'let u = "http://x";', 'let u = "http://y";'),
    ("lib.rs", 'let u = r#"say "hi" // a"#;', 'let u = r#"say "hi" // b"#;'),
    ("main.go", "u := `http://x`", "u := `http://y`"),
    ("App.java", 'String u = "http://x";', 'String u = "http://y";'),
    ("App.cs", 'var u = @"http://x";', 'var u = @"http://y";'),
    # Non-comment syntax using # or //
    ("a.py", "return a // 2", "return a // 3"),
    ("a.py", "return a // b", "return a"),
    ("app.c", "#define MAX 10", "#define MAX 20"),
    ("App.cs", "#if DEBUG", "#if RELEASE"),
    ("lib.rs", "#[cfg(unix)]", "#[cfg(windows)]"),
    ("app.js", "this.#a = 1;", "this.#b = 1;"),
    ("style.css", "color: #fff;", "color: #000;"),
    ("style.css", "#header { display: block; }", "#footer { display: block; }"),
    ("run.sh", "echo ${#arr}", "echo ${arr}"),
    ("run.sh", "echo $#", "echo $@"),
    ("run.sh", "echo foo#a", "echo foo#b"),
    ("cfg.yml", "url: http://example.com#a", "url: http://example.com#b"),
    # Commenting out code is a real behavioral change
    ("a.py", "return a + b", "# return a + b"),
    ("app.js", "return a + b;", "// return a + b;"),
    # Token pasting is not whitespace-only
    ("a.py", "return a", "returna"),
    ("app.js", "return// note\na;", "returna;"),
    ("app.js", "// first\nreturn a;", "// first\nreturn b;"),
    ("app.c", "return/* note */a;", "returna;"),
    ("app.c", "/* a */ return x;", "/* a */ return y;"),
    ("lib.rs", "/* outer /* inner */ still */ return a;", "still */ return a;"),
])
def test_is_trivial_never_misclassifies_real_code_or_string_literals(path, old, new):
    assert mutants.is_trivial(MutantSpec("m1", path, old, new)) is False


def test_comment_only_mutant_is_skipped_as_trivial_end_to_end(make_repo, run_cli, fake_llm):
    fixed = "def add(a, b):\n    total = a + b\n    return total\n"
    repo, base, head = make_repo({"calc.py": BASE_CALC, "tests/__init__.py": ""},
                                 {"calc.py": fixed, "tests/test_calc.py": GOOD_TEST})
    fake_llm.mutants = [
        {"path": "calc.py", "old": "return total", "new": "return total  # dummy"},
        {"path": "calc.py", "old": "a + b", "new": "a * b"},
    ]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 0, out
    assert "VERDICT: REAL" in report
    assert "Mutants: 1/1 killed (0 survived, 0 error, 0 invalid, 1 trivial)" in report


def test_mutant_tmpdir_is_outside_mutated_copy_for_nested_pytest(make_repo, run_cli, fake_llm):
    pyproject = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
    nested_test = (
        "from pathlib import Path\n"
        "from calc import add\n\n\n"
        "def test_add_and_isolated_tmpdir(tmp_path):\n"
        "    assert add(2, 3) == 5\n"
        "    assert not tmp_path.resolve().is_relative_to(Path.cwd().resolve())\n"
    )
    repo, base, head = make_repo(
        {"pyproject.toml": pyproject, "calc.py": BASE_CALC, "tests/__init__.py": ""},
        {"calc.py": FIXED_CALC, "tests/test_calc.py": nested_test},
    )
    fake_llm.mutants = [{"path": "calc.py", "old": "a + b", "new": "a * b"}]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 0, out
    assert "VERDICT: REAL" in report
    assert "Mutants: 1/1 killed" in report
