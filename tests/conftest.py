"""Shared fixtures: throwaway git repos, an in-process CLI runner and a local fake LLM server."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mark_skeptic import cli

BASE_CALC = "def add(a, b):\n    return a - b\n"
FIXED_CALC = "def add(a, b):\n    return a + b\n"
GOOD_TEST = (
    "from calc import add\n\n\n"
    "def test_add():\n"
    "    assert add(2, 3) == 5\n"
    "    assert add(-1, 4) == 3\n"
)
PY = shlex.quote(sys.executable)


def git(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return p.stdout.strip()


def _write(root: Path, files: dict[str, str | None]) -> None:
    for rel, text in files.items():
        path = root / rel
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def make_repo(tmp_path):
    """make_repo(base_files, head_files) -> (repo, base_sha, head_sha)."""

    def make(base: dict[str, str], head: dict[str, str | None]):
        repo = tmp_path / "proj"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "Test Author")
        git(repo, "config", "user.email", "author@example.invalid")
        git(repo, "config", "commit.gpgsign", "false")
        _write(repo, base)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "base")
        base_sha = git(repo, "rev-parse", "HEAD")
        _write(repo, head)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "candidate")
        return repo, base_sha, git(repo, "rev-parse", "HEAD")

    return make


@pytest.fixture
def bugfix_repo(make_repo):
    return make_repo({"calc.py": BASE_CALC, "tests/__init__.py": ""},
                     {"calc.py": FIXED_CALC, "tests/test_calc.py": GOOD_TEST})


@pytest.fixture
def run_cli(tmp_path, capsys):
    """Run the CLI in-process with hermetic defaults; returns (rc, stdout, report_text)."""
    out = tmp_path / "out" / "verdict.md"

    def run(repo: Path, base: str, *extra: str, head: str | None = None, competing: bool = False):
        argv = ["--repo", str(repo), "--base", base, "--python", sys.executable,
                "--tmp-root", str(tmp_path / "scratch"), "--out", str(out), "--max-tmp-used", "1.0"]
        if head is not None:
            argv += ["--head", head]
        if not competing:
            argv.append("--no-competing-check")
        rc = cli.main([*argv, *extra])
        text = out.read_text() if out.exists() else ""
        return rc, capsys.readouterr().out, text

    return run


class FakeLLM:
    """Local HTTP server speaking Ollama /api/chat and OpenAI /v1/chat/completions."""

    def __init__(self):
        self.mutants: list[dict] = []
        self.raw_content: str | None = None
        self.requests: list[tuple[str, dict]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, body))
                content = fake.raw_content if fake.raw_content is not None else json.dumps({"mutants": fake.mutants})
                if self.path == "/api/chat":
                    frame = {"model": body["model"], "message": {"role": "assistant", "content": content},
                             "done": True}
                elif self.path == "/v1/chat/completions":
                    frame = {"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(frame).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake_llm(monkeypatch):
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY",
                "MARK_SKEPTIC_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    server = FakeLLM()
    yield server
    server.close()
