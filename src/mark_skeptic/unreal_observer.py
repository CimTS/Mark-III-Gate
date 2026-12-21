"""Unreal Engine 5.9 headless Automation observer with bubblewrap confinement.

Strictly validates --engine-dir, executes builds and UnrealEditor-Cmd inside bwrap
(--unshare-all, /opt/ue read-only, project sources read-only with writable runtime dirs,
isolated scratch, DDC, HOME, and out), and triple-checks exit code, completion marker, and
UTF-8 BOM index.json schema before classifying a run.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mark_skeptic import junit_observer
from mark_skeptic.evidence import CaseRun
from mark_skeptic.proc import run

MAX_REPORT_BYTES = 16 * 1024 * 1024
_PASS_MARKER = "**** TEST COMPLETE. EXIT CODE: 0 ****"
_FAIL_MARKER = "**** TEST COMPLETE. EXIT CODE: -1 ****"
_FATAL_OR_INFRA_RE = re.compile(
    r"(?:Fatal error|Ensure condition failed|SIGSEGV|SIGABRT|No automation tests matched"
    r"|Unable to load|Failed to load|Module .* could not be loaded|LogCompile:\s*Error)",
    re.IGNORECASE,
)
_REQUIRED_ENGINE_FILES = (
    "Engine/Build/Build.version",
    "Engine/Build/BatchFiles/Linux/Build.sh",
    "Engine/Binaries/Linux/UnrealEditor-Cmd",
)
_WRITABLE_PROJECT_DIRS = ("Binaries", "Intermediate", "Saved", "DerivedDataCache")
_RO_SYSTEM_PATHS = ("/usr", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/ssl", "/etc/ca-certificates")


class UnrealConfigError(RuntimeError):
    """Fail-closed configuration or confinement error for the Unreal runner."""


def _hash_case(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _is_nonneg_int(val: Any) -> bool:
    return type(val) is int and val >= 0


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key: {k}")
        out[k] = v
    return out


def _has_symlink_component(path: Path, stop_at: Path) -> bool:
    cur = path
    stop_res = stop_at.resolve()
    while True:
        if cur.is_symlink():
            return True
        if cur.resolve() == stop_res or cur.parent == cur:
            return False
        cur = cur.parent


def read_unreal_report(
    path: Path,
    *,
    floor_ns: int | None = None,
    root: Path | None = None,
    max_bytes: int = MAX_REPORT_BYTES,
) -> dict[str, Any] | None:
    """Strictly read a UE 5.9 Automation index.json (UTF-8 BOM aware), failing closed as None."""
    try:
        if path.is_symlink():
            return None
        if root is not None:
            root_res = root.resolve()
            resolved = path.resolve()
            resolved.relative_to(root_res)
            if _has_symlink_component(path, root):
                return None
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > max_bytes:
            return None
        if floor_ns is not None and st.st_mtime_ns < floor_ns:
            return None
        data = path.read_bytes()
        if len(data) > max_bytes:
            return None
        text = data.decode("utf-8-sig")
        obj = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def classify_unreal_report(
    rc: int,
    out: str,
    report: dict[str, Any] | None,
    *,
    changed: Iterable[str] = (),
    timed_out: bool = False,
) -> CaseRun:
    """Classify a UE 5.9 Automation run using exit code, completion marker, and index.json."""
    _ = changed
    invalid = CaseRun(rc, out, "incomplete")
    if timed_out or report is None or not isinstance(report, dict):
        return invalid
    if _FATAL_OR_INFRA_RE.search(out):
        return invalid

    succeeded = report.get("succeeded")
    succeeded_warn = report.get("succeededWithWarnings")
    failed = report.get("failed")
    not_run = report.get("notRun")
    in_process = report.get("inProcess")
    tests = report.get("tests")

    if not all(_is_nonneg_int(v) for v in (succeeded, succeeded_warn, failed, not_run, in_process)):
        return invalid
    if not_run > 0 or in_process > 0 or succeeded_warn > 0:
        return invalid
    if not isinstance(tests, list) or not tests:
        return invalid

    seen_paths: set[str] = set()
    actual_succeeded = 0
    actual_failed = 0

    for row in tests:
        if not isinstance(row, dict):
            return invalid
        full_path = row.get("fullTestPath")
        state = row.get("state")
        duration = row.get("duration")
        entries = row.get("entries")
        errors = row.get("errors")

        if not isinstance(full_path, str) or not full_path.strip() or full_path in seen_paths:
            return invalid
        seen_paths.add(full_path)

        if state not in ("Success", "Fail"):
            return invalid
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            return invalid
        if not math.isfinite(duration) or duration < 0:
            return invalid
        if not isinstance(entries, list) or not _is_nonneg_int(errors):
            return invalid

        error_events = 0
        for entry in entries:
            if not isinstance(entry, dict):
                return invalid
            event = entry.get("event")
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                return invalid
            if event["type"] == "Error":
                msg = event.get("message")
                if not isinstance(msg, str) or not msg.strip() or _FATAL_OR_INFRA_RE.search(msg):
                    return invalid
                error_events += 1

        if error_events != errors:
            return invalid
        if state == "Success":
            if errors != 0:
                return invalid
            actual_succeeded += 1
        else:
            if errors < 1:
                return invalid
            actual_failed += 1

    if actual_succeeded != succeeded or actual_failed != failed:
        return invalid

    hashed = frozenset(_hash_case(p) for p in seen_paths)
    if rc == 0:
        if _PASS_MARKER in out and _FAIL_MARKER not in out and failed == 0 and succeeded >= 1:
            return CaseRun(0, out, "pass", hashed)
        return invalid
    if rc in (1, 255):
        if _FAIL_MARKER in out and _PASS_MARKER not in out and failed >= 1:
            return CaseRun(rc, out, "assertion", hashed)
        return invalid
    return invalid


def validate_engine_dir(engine_dir: str | Path | None) -> Path:
    """Validate --engine-dir before launching bwrap; fail closed with UnrealConfigError."""
    if engine_dir is None:
        raise UnrealConfigError("--engine-dir is required for --runner unreal")
    raw_in = str(engine_dir)
    if any(ord(c) < 32 or ord(c) == 127 for c in raw_in):
        raise UnrealConfigError("invalid --engine-dir")
    raw = raw_in.strip()
    if not raw:
        raise UnrealConfigError("invalid --engine-dir")
    p = Path(raw)
    if p.is_symlink() or not p.is_dir():
        raise UnrealConfigError("invalid --engine-dir: must be an existing non-symlink directory")
    resolved = p.resolve()
    for rel in _REQUIRED_ENGINE_FILES:
        cand = resolved / rel
        if cand.is_symlink() or not cand.is_file():
            raise UnrealConfigError(f"invalid --engine-dir: missing {rel}")
        try:
            cand.resolve().relative_to(resolved)
        except ValueError as exc:
            raise UnrealConfigError(f"invalid --engine-dir: symlink escape at {rel}") from exc
    return resolved


def require_bwrap() -> str:
    """Locate bubblewrap; never fall back to unconfined execution."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise UnrealConfigError("bwrap executable not found; refusing unconfined Unreal execution")
    return bwrap


def build_bwrap_argv(
    *,
    bwrap_bin: str,
    engine_dir: Path,
    work: Path,
    scratch: Path,
    out_dir: Path,
    etc_dir: Path,
    inner_cmd: Sequence[str],
) -> list[str]:
    """Construct the confined bwrap command matching Phase 0 qualification."""
    argv: list[str] = [
        bwrap_bin,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
    ]
    for sys_path in _RO_SYSTEM_PATHS:
        if Path(sys_path).exists():
            argv.extend(["--ro-bind", sys_path, sys_path])
    argv.extend([
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/sbin", "/sbin",
        "--ro-bind", str(etc_dir / "passwd"), "/etc/passwd",
        "--ro-bind", str(etc_dir / "group"), "/etc/group",
        "--ro-bind", str(engine_dir), "/opt/ue",
        "--ro-bind", str(work), "/work",
    ])
    for dname in _WRITABLE_PROJECT_DIRS:
        target = _validate_writable_project_dir(work, dname)
        argv.extend(["--bind", str(target), f"/work/{dname}"])
    argv.extend([
        "--bind", str(scratch), "/scratch",
        "--bind", str(scratch / "tmp"), "/tmp",
        "--bind", str(out_dir), "/out",
        "--proc", "/proc",
        "--dev", "/dev",
        "--chdir", "/work",
        "--setenv", "HOME", "/scratch/home",
        "--setenv", "XDG_CONFIG_HOME", "/scratch/xdg-config",
        "--setenv", "XDG_CACHE_HOME", "/scratch/xdg-cache",
        "--setenv", "DOTNET_CLI_HOME", "/scratch/dotnet",
        "--setenv", "NUGET_PACKAGES", "/scratch/nuget",
        "--setenv", "uebp_LogFolder", "/out/ubt-logs",
        "--setenv", "DOTNET_CLI_TELEMETRY_OPTOUT", "1",
        "--setenv", "DOTNET_NOLOGO", "1",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "USER", "builder",
        "--setenv", "LOGNAME", "builder",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "LC_ALL", "C.UTF-8",
        "--",
        *inner_cmd,
    ])
    return argv


def _validate_writable_project_dir(work: Path, dname: str) -> Path:
    """Ensure a writable UE project dir is not a symlink and stays inside work."""
    work_res = work.resolve()
    target = work_res / dname
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_dir():
            raise ValueError(f"unsafe writable project dir: {dname}")
        try:
            resolved = target.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"unsafe writable project dir: {dname}") from exc
        if not resolved.is_relative_to(work_res):
            raise ValueError(f"unsafe writable project dir escapes work: {dname}")
    return target


def _prepare_sandbox_dirs(base: Path, work: Path) -> tuple[Path, Path, Path]:
    scratch = base / "scratch"
    out_dir = base / "out"
    etc_dir = base / "etc"
    for sub in ("home", "xdg-config", "xdg-cache", "dotnet", "nuget", "ddc", "tmp"):
        (scratch / sub).mkdir(parents=True, exist_ok=True)
    for sub in ("ubt-logs", "automation"):
        (out_dir / sub).mkdir(parents=True, exist_ok=True)
    etc_dir.mkdir(parents=True, exist_ok=True)
    uid, gid = os.getuid(), os.getgid()
    (etc_dir / "passwd").write_text(f"builder:x:{uid}:{gid}:Builder:/scratch/home:/bin/sh\n")
    (etc_dir / "group").write_text(f"builder:x:{gid}:\n")
    for dname in _WRITABLE_PROJECT_DIRS:
        target = _validate_writable_project_dir(work, dname)
        target.mkdir(parents=True, exist_ok=True)
    return scratch, out_dir, etc_dir


def observe(
    work: Path,
    test_cmd: str,
    timeout: float,
    env: Mapping[str, str] | None = None,
    *,
    changed: Iterable[str] = (),
    build_cmd: str | None = None,
    build_timeout: float | None = None,
    engine_dir: str | None = None,
) -> CaseRun:
    """Run optional UE build and Automation tests inside bwrap and classify index.json."""
    _ = env
    engine_root = validate_engine_dir(engine_dir)
    bwrap_bin = require_bwrap()
    work_res = work.resolve()

    with tempfile.TemporaryDirectory(prefix="mark-unreal-", dir=work_res.parent) as tmp:
        try:
            scratch, out_dir, etc_dir = _prepare_sandbox_dirs(Path(tmp), work_res)
        except ValueError as exc:
            return CaseRun(127, str(exc), "incomplete")

        if build_cmd and build_cmd.strip():
            build_argv = build_bwrap_argv(
                bwrap_bin=bwrap_bin,
                engine_dir=engine_root,
                work=work_res,
                scratch=scratch,
                out_dir=out_dir,
                etc_dir=etc_dir,
                inner_cmd=["/bin/sh", "-c", build_cmd],
            )
            bp = run(build_argv, cwd=work_res, timeout=build_timeout or timeout)
            if bp.timed_out or bp.rc != 0:
                return CaseRun(bp.rc, bp.out, "incomplete")

        floor_ns = junit_observer.mtime_floor_ns(out_dir)
        test_argv = build_bwrap_argv(
            bwrap_bin=bwrap_bin,
            engine_dir=engine_root,
            work=work_res,
            scratch=scratch,
            out_dir=out_dir,
            etc_dir=etc_dir,
            inner_cmd=["/bin/sh", "-c", test_cmd],
        )
        proc = run(test_argv, cwd=work_res, timeout=timeout)

        combined_out = proc.out
        editor_log = out_dir / "editor.log"
        try:
            if not editor_log.is_symlink() and editor_log.is_file():
                st = editor_log.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_REPORT_BYTES:
                    combined_out = f"{combined_out}\n{editor_log.read_text(encoding='utf-8', errors='replace')}"
        except OSError:
            pass

        report = read_unreal_report(
            out_dir / "automation" / "index.json",
            floor_ns=floor_ns,
            root=out_dir,
        )
        return classify_unreal_report(
            proc.rc,
            combined_out,
            report,
            changed=changed,
            timed_out=proc.timed_out,
        )
