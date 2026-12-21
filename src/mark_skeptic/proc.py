"""One subprocess helper: bounded, captured, never raises on timeout."""
from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

TIMEOUT_RC = 124
GIT_TIMEOUT = 300
# The scratch clone never runs repository hooks and never signs anything.
_GIT_CONFIG = ("-c", "user.name=mark-skeptic", "-c", "user.email=mark-skeptic@localhost",
               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null")


@dataclass(frozen=True)
class Proc:
    rc: int
    out: str

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def timed_out(self) -> bool:
        return self.rc == TIMEOUT_RC


def run(cmd: Sequence[str], cwd, timeout: float, env: Mapping[str, str] | None = None,
        *, pass_fds: tuple[int, ...] = ()) -> Proc:
    exec_cmd: Sequence[str] = cmd
    cmd0 = Path(cmd[0]).name if cmd else ""
    if cmd and cmd[0] != "git" and cmd0 != "bwrap" and cwd is not None:
        cwd_path = Path(cwd)
        from mark_skeptic.sandbox import has_linked_node_modules_manifest, readonly_node_modules_argv
        if has_linked_node_modules_manifest(cwd_path):
            wrapped = readonly_node_modules_argv(cwd_path, cmd)
            if wrapped is None:
                return Proc(127, "mark-skeptic: read-only node_modules isolation unavailable (bwrap missing or broken link)")
            exec_cmd = wrapped
    try:
        proc = subprocess.Popen(
            list(exec_cmd),
            cwd=cwd,
            env=None if env is None else dict(env),
            pass_fds=pass_fds,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            start_new_session=(os.name == "posix"),
        )
    except OSError as exc:
        return Proc(127, f"{type(exc).__name__}: {exc}")
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            proc.kill()
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
        return Proc(TIMEOUT_RC, stdout or "")
    return Proc(proc.returncode, (stdout or "") + (stderr or ""))


def git(work: Path | str, *args: str, timeout: float = GIT_TIMEOUT, env: Mapping[str, str] | None = None) -> Proc:
    return run(["git", *_GIT_CONFIG, *args], cwd=work, timeout=timeout, env=env)


def git_bytes(work: Path | str, *args: str, timeout: float = GIT_TIMEOUT) -> bytes | None:
    """Byte-exact git output (binary-safe diffs), or None on failure."""
    try:
        p = subprocess.run(["git", *_GIT_CONFIG, *args], cwd=work, capture_output=True,
                           timeout=timeout, check=False, stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return p.stdout if p.returncode == 0 else None
