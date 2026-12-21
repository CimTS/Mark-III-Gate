"""Changed-test source assertions cannot substitute for observing behavior."""
from __future__ import annotations

import pytest

from mark_skeptic import cli, llm


def test_source_only_kill_is_weak_even_with_green_gate(make_repo, run_cli, fake_llm):
    before = '''def parse(sub):
    if any(not p for p in sub.split("/")):
        return None, 404, "Invalid path"
    return sub
'''
    guard = '    if sub.endswith("/"):\n        return None, 404, "Invalid path"\n'
    after = before.replace("    if any", guard + "    if any")
    test = '''import pathlib
import router as m

def test_path():
    src = pathlib.Path(m.__file__).read_text()
    assert 'sub.endswith("/")' in src
'''
    repo, base, head = make_repo({"router.py": before, "test_router.py": "import router\n"},
                                 {"router.py": after, "test_router.py": test})
    fake_llm.mutants = [{"path": "router.py", "old": 'sub.endswith("/")', "new": 'sub.startswith("/")'}]
    rc, out, report = run_cli(repo, base, "--llm-url", fake_llm.url, "--llm-model", "fake", head=head)
    assert rc == 1, out
    assert "VERDICT: WEAK" in report
    assert "test hygiene: source-inspection assertion in test_router.py:6" in report
    assert "Gate: PASS" in report and "reverted outcome assertion" in report
    assert "Mutants: 1/1 killed" in report
    assert "sub.endswith" not in report.split("## Evidence")[0]


def test_mutant_prompt_excludes_duplicate_guard_with_identical_outcome():
    prompt = llm.mutant_prompt(1)
    assert 'sub.endswith("/")' in prompt and 'any(not p for p in sub.split("/"))' in prompt
    assert "immediately following" in prompt and "identical" in prompt


PROD = "src/pkg/router.py"
TEST = "tests/test_router.py"


def scan(work, body, *, test=TEST, changed=(PROD,), **kwargs):
    for path in (*changed, test):
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(body if path == test else "def parse(): pass\n")
    assert hasattr(cli, "source_hygiene")
    return cli.source_hygiene.check(work, (*changed, test), **kwargs)


@pytest.mark.parametrize("body", [
    "import pkg.router as m\nsrc = pathlib.Path(m.__file__).read_text()\nassert 'token' in src",
    "from pkg import router as m\nsrc = open(m.__file__).read()\nassert 'token' not in src",
    "from pkg.router import parse\nassert 'token' in inspect.getsource(parse)",
    "import pkg.router\nassert re.search('token', inspect.getsource(pkg.router.parse))",
    "from inspect import getsource as source\nfrom pkg.router import parse as p\nassert 'token' in source(p)",
    "import pkg.router as m\npath = inspect.getsourcefile(m.parse)\nassert 'token' in Path(path).read_text()",
    "import pkg.router as m\nwith open(m.__file__) as f:\n    assert not re.search('token', f.read())",
    "src: str = Path('src/pkg/router.py').read_text(encoding='utf8')\nassert 'token' in src",
    "source = (Path(__file__).resolve().parents[1] / 'src/pkg/router.py').read_text()\nassert 'token' in source",
    "src = open('./src/pkg/router.py').read()\nself.assertNotIn('token', src)",
    "import pkg.router as m\nself.assertRegex(inspect.getsource(m.parse), 'token')",
    "m = importlib.import_module('pkg.router')\nsrc = Path(m.__file__).read_text()\nassert 'token' in src",
    "import pkg.router as m\nmatched = re.search('token', inspect.getsource(m))\nassert matched",
    "src = Path('src/pkg/router.py').open().read()\nassert 'token' in src",
])
def test_changed_python_source(tmp_path, body):
    assert scan(tmp_path, body) == (
        f"test hygiene: source-inspection assertion in {TEST}:{len(body.splitlines())}",
    )


@pytest.mark.parametrize("body", [
    "import other.router as m\nassert 'token' in Path(m.__file__).read_text()",
    "from other import parse\nassert 'token' in inspect.getsource(parse)",
    "import pkg.router as m\nassert 'router' in inspect.getsourcefile(m)",
    "assert 'token' in Path('fixtures/router.py').read_text()",
    "assert 'token' in Path('src/pkg/unchanged.py').read_text()",
    "src = Path('src/pkg/router.py').read_text()\nassert 'token' in response.body",
    "src = Path('src/pkg/router.py').read_text()\nsrc = call_api()\nassert 'token' in src",
    "def first():\n    src = Path('src/pkg/router.py').read_text()\ndef second(src):\n    assert 'token' in src",
    "src = Path('src/pkg/router.py').read_text()\nassert 'token' in sha256(src).hexdigest()",
    "assert 'token' in Path(__file__).read_text()",
    "assert 'token' in m.parse('token')",
    "src = Path('src/pkg/router.py').read_text()\nassert len(src) > 0",
    "# assert 'token' in Path('src/pkg/router.py').read_text()",
])
def test_no_source_assertion_on_changed_module(tmp_path, body):
    assert scan(tmp_path, body) == ()


@pytest.mark.parametrize("asset", ["index.html", "style.css", "schema.json", "README.md", "sw.js", "setup.py"])
def test_static_assets_and_packaging(tmp_path, asset):
    body = f"assert 'token' in Path({asset!r}).read_text()"
    assert scan(tmp_path, body, changed=(PROD, asset)) == ()


def test_static_audit_exempts_literal_paths_but_not_module_introspection(tmp_path):
    audit = "tests/test_static_audit.py"
    assert scan(tmp_path, f"assert 'token' in Path({PROD!r}).read_text()", test=audit) == ()
    body = "import pkg.router as m\nassert 'token' in Path(m.__file__).read_text()"
    assert scan(tmp_path, body, test=audit) == (f"test hygiene: source-inspection assertion in {audit}:2",)


@pytest.mark.parametrize("changed", [(), ("README.md",), ("tests/test_other.py",), ("schema.json",)])
def test_no_changed_production_module(tmp_path, changed):
    body = "import pkg.router as m\nassert 'token' in inspect.getsource(m.parse)"
    assert scan(tmp_path, body, changed=changed) == ()


def test_respects_test_globs_and_skips_deleted_or_symlinked_tests(tmp_path):
    test = "checks/routes.py"
    body = f"assert 'token' in Path({PROD!r}).read_text()"
    assert scan(tmp_path, body, test=test, test_globs=("checks/*.py",)) == (
        f"test hygiene: source-inspection assertion in {test}:1",
    )
    (tmp_path / TEST).parent.mkdir()
    (tmp_path / TEST).symlink_to(tmp_path / test)
    assert cli.source_hygiene.check(tmp_path, (PROD, TEST, "tests/deleted.py")) == ()


def test_importlib_module_file_and_class_scope(tmp_path):
    body = '''from importlib.util import module_from_spec, spec_from_file_location
class ParserTests:
    def test_source(self):
        spec = spec_from_file_location("temporary", "src/pkg/router.py")
        m = module_from_spec(spec)
        src = pathlib.Path(m.__file__).read_text()
        assert 'token' in src
'''
    assert scan(tmp_path, body) == (f"test hygiene: source-inspection assertion in {TEST}:7",)
    assert scan(tmp_path, body.replace("pkg/router", "pkg/other")) == ()


def test_class_binding_does_not_replace_unrelated_global(tmp_path):
    body = '''src = response.body
class TestMetadata:
    src = Path("src/pkg/router.py").read_text()

def test_body():
    assert 'token' in src
'''
    assert scan(tmp_path, body) == ()


def test_init_change_does_not_cover_unchanged_submodule(tmp_path):
    body = "import pkg.other as other\nassert 'token' in inspect.getsource(other.parse)"
    assert scan(tmp_path, body, changed=("src/pkg/__init__.py",)) == ()


@pytest.mark.parametrize("fixture", ["fixtures/router.py", "src/__fixtures__/router.py"])
def test_changed_test_fixture_alongside_runtime(tmp_path, fixture):
    body = f"assert 'token' in Path({fixture!r}).read_text()"
    assert scan(tmp_path, body, changed=(PROD, fixture)) == ()


def test_test_only_change_never_opens_candidate(tmp_path, monkeypatch):
    path = tmp_path / TEST
    path.parent.mkdir()
    path.write_text("assert 'token' in Path('router.py').read_text()")
    (tmp_path / "router.py").write_text("token = 1")

    assert hasattr(cli, "source_hygiene")
    reads = []
    read_bytes = type(path).read_bytes

    def record_read(file):
        reads.append(file)
        return read_bytes(file)

    # The observer must still be able to read the failing test's own AST.
    with monkeypatch.context() as patch:
        patch.setattr(type(path), "read_bytes", record_read)
        result = cli.source_hygiene.check(tmp_path, (TEST,))
    assert result == ()
    assert path not in reads


def test_unchanged_test_file_is_not_scanned(tmp_path):
    path = tmp_path / TEST
    path.parent.mkdir()
    path.write_text("assert 'token' in Path('router.py').read_text()")
    assert scan(tmp_path, "assert parse() == 1", changed=("router.py",), test="tests/test_other.py") == ()
