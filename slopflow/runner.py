"""Flow step command parsing, trust gate, staleness signatures, and runner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from slopflow.events import HUB
from slopflow.media import FFMPEG
from slopflow.projects import (
    ROOT_DIR,
    _WRITE_LOCK,
    project_lock,
    read_yaml_file,
    safe_project_dir,
    safe_resolve,
    validate_identifier,
    write_text_atomic,
    write_yaml_atomic,
)

FORBIDDEN_ENV_KEYS = {
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
    "PYTHONSTARTUP", "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS",
}
DISALLOWED_SHELL_TOKENS = {"|", "||", "&&", ";", ">", ">>", "<", "<<", "2>", "&"}

ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

RUN_STATES: dict[tuple[str, str], dict[str, Any]] = {}

def _resolve_watch_path(pdir: Path, rel: str, workspace_root: Path | None = None) -> Path:
    """Resolve a watched path inside pdir, or inside workspace_root when starting with '..'."""
    norm = str(rel or "").replace("\\", "/")
    if norm.startswith("../") or norm == "..":
        if workspace_root is None:
            raise ValueError(f"External watch path requires workspace_root: {rel!r}")
        root = workspace_root.resolve()
        candidate = (pdir / norm).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Watch path escapes workspace root: {rel!r}") from exc
        return candidate
    return safe_resolve(pdir, rel)


def compute_watches_sig(
    pdir: Path,
    watches: list[str] | None,
    workspace_root: Path | None = None,
) -> str:
    if not watches:
        return ""
    parts: list[str] = []
    for rel in sorted(str(w) for w in watches):
        try:
            fp = _resolve_watch_path(pdir, rel, workspace_root=workspace_root)
            if fp.is_file():
                st = fp.stat()
                parts.append(f"{rel}:{st.st_size}:{int(st.st_mtime)}")
            else:
                parts.append(f"{rel}:missing")
        except Exception:
            parts.append(f"{rel}:err")
    return "|".join(parts)



def _substitute_flow_vars(token: str, pdir: Path) -> str:
    return (
        token.replace("{project_dir}", str(pdir))
        .replace("{root_dir}", str(ROOT_DIR))
        .replace("{ffmpeg}", FFMPEG or "ffmpeg")
    )


def _parse_flow_command(raw_run: Any, pdir: Path) -> tuple[list[str], dict[str, str], str]:
    """Parse a flow step `run:` field into (argv, extra_env, display_cmd) with NO shell."""
    extra_env: dict[str, str] = {}
    if isinstance(raw_run, list):
        if not raw_run or not all(isinstance(x, str) for x in raw_run):
            raise ValueError("`run:` list must be a non-empty array of strings")
        argv = [_substitute_flow_vars(x, pdir) for x in raw_run]
        if not argv[0].strip():
            raise ValueError("`run:` command executable is empty")
        display = " ".join(shlex.quote(x) for x in argv)
        return argv, extra_env, display

    cmd_tpl = str(raw_run or "").strip()
    if not cmd_tpl:
        raise ValueError("Flow step has no `run:` command")
    # Reject command substitution / backticks even in legacy string form
    if "$(" in cmd_tpl or "`" in cmd_tpl:
        raise ValueError("Shell command substitution is not allowed in `run:`; use an argv list")
    # Reject unquoted shell operators (e.g. `echo hi; id`, pipes, redirects)
    lexer = shlex.shlex(cmd_tpl, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    punct_tokens = list(lexer)
    for tok in punct_tokens:
        if tok in DISALLOWED_SHELL_TOKENS:
            raise ValueError(f"Shell operator {tok!r} is not allowed in `run:`; use an argv list or script")
    tokens = shlex.split(cmd_tpl, posix=True)
    if not tokens:
        raise ValueError("Flow step `run:` command is empty")

    idx = 0
    while idx < len(tokens) and ENV_ASSIGN_RE.match(tokens[idx]):
        k, v = tokens[idx].split("=", 1)
        if k.upper() in FORBIDDEN_ENV_KEYS or k.upper().startswith("DYLD_"):
            raise ValueError(f"Disallowed environment variable in `run:`: {k}")
        extra_env[k] = _substitute_flow_vars(v, pdir)
        idx += 1

    if idx >= len(tokens):
        raise ValueError("Flow step `run:` contains only environment assignments")
    argv = [_substitute_flow_vars(t, pdir) for t in tokens[idx:]]
    env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in extra_env.items())
    cmd_disp = " ".join(shlex.quote(x) for x in argv)
    display = f"{env_prefix} {cmd_disp}".strip()
    return argv, extra_env, display


class ProjectUntrustedError(PermissionError):
    """Raised when attempting to execute a flow step's `run:` command for an untrusted project."""

    def __init__(self, project_id: str, step_id: str, command: str) -> None:
        self.project_id = project_id
        self.step_id = step_id
        self.command = command
        super().__init__(f"Project '{project_id}' is not trusted to run flow commands.")


def _trust_store_path() -> Path:
    override = os.environ.get("SLOPFLOW_TRUST_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "slopflow" / "trusted.json"


def compute_flow_run_hash(manifest: dict[str, Any]) -> str:
    entries: list[dict[str, Any]] = []
    for step in manifest.get("flow") or []:
        if isinstance(step, dict) and step.get("run") is not None:
            entries.append({"id": str(step.get("id") or ""), "run": step.get("run")})
    entries.sort(key=lambda x: x["id"])
    blob = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _read_trust_store() -> dict[str, Any]:
    path = _trust_store_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_project_trusted(pdir: Path, manifest: dict[str, Any]) -> bool:
    store = _read_trust_store()
    rec = store.get(str(pdir.resolve()))
    if not isinstance(rec, dict):
        return False
    return str(rec.get("run_hash") or "") == compute_flow_run_hash(manifest)


def trust_project(projects_dir: Path, project_id: str) -> dict[str, Any]:
    pdir = safe_project_dir(projects_dir, project_id)
    manifest = read_yaml_file(pdir / "project.yaml")
    run_hash = compute_flow_run_hash(manifest)
    path = _trust_store_path()
    with _WRITE_LOCK:
        store = _read_trust_store()
        store[str(pdir.resolve())] = {
            "project_id": project_id,
            "run_hash": run_hash,
            "trusted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        write_text_atomic(path, json.dumps(store, indent=2, sort_keys=True) + "\n")
    return {"ok": True, "project_id": project_id, "trusted": True, "run_hash": run_hash}


def start_flow_step(
    projects_dir: Path,
    project_id: str,
    step_id: str,
    *,
    allow_untrusted: bool = False,
) -> dict[str, Any]:
    """Launch a flow step's `run:` command (shell=False) in a new process group."""
    pdir = safe_project_dir(projects_dir, project_id)
    sid = validate_identifier(step_id, "step_id")
    yp = pdir / "project.yaml"
    with project_lock(pdir):
        manifest = read_yaml_file(yp)
        step = next(
            (s for s in (manifest.get("flow") or []) if isinstance(s, dict) and str(s.get("id")) == sid),
            None,
        )
        if not step:
            raise KeyError(f"Flow step not found: {sid}")
        argv, extra_env, cmd_str = _parse_flow_command(step.get("run"), pdir)
        if not allow_untrusted and not is_project_trusted(pdir, manifest):
            raise ProjectUntrustedError(project_id, sid, cmd_str)
        step_title = str(step.get("title") or sid)
        if RUN_STATES.get((project_id, sid), {}).get("running"):
            return {"ok": True, "already_running": True, "step_id": sid}
        step["status"] = "working"
        write_yaml_atomic(yp, manifest)

    runs_dir = pdir / ".runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = safe_resolve(runs_dir, f"{sid}.log")
    meta_path = safe_resolve(runs_dir, f"{sid}.meta.json")

    run_env = os.environ.copy()
    run_env.update(extra_env)

    RUN_STATES[(project_id, sid)] = {
        "running": True,
        "started_at": time.time(),
        "returncode": None,
        "duration_sec": None,
        "command": cmd_str,
    }
    HUB.broadcast("workspace_changed", {"projects": [project_id]})
    HUB.broadcast("toast", {"project_id": project_id, "message": f"Running {step_title}…", "level": "info"})

    def _worker() -> None:
        t0 = time.time()
        output_lines: list[str] = [f"$ {cmd_str}\n\n"]
        rc = -1
        proc: subprocess.Popen[str] | None = None
        try:
            popen_kwargs: dict[str, Any] = {
                "shell": False,
                "cwd": str(pdir),
                "env": run_env,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(argv, **popen_kwargs)
            out, _ = proc.communicate(timeout=300)
            rc = proc.returncode
            output_lines.append(out or "")
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    if os.name == "nt":
                        proc.kill()
                    else:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass
                try:
                    out, _ = proc.communicate(timeout=5)
                    if out:
                        output_lines.append(out)
                except Exception:
                    pass
            output_lines.append("\n[ERROR] Timed out after 300s (process group killed)\n")
        except Exception as exc:
            output_lines.append(f"\n[ERROR] {exc}\n")

        dur = round(time.time() - t0, 2)
        output_lines.append(f"\n[exit {rc} in {dur}s]\n")
        write_text_atomic(log_path, "".join(output_lines))

        RUN_STATES[(project_id, sid)] = {
            "running": False,
            "started_at": t0,
            "returncode": rc,
            "duration_sec": dur,
            "command": cmd_str,
        }

        with project_lock(pdir):
            m2 = read_yaml_file(yp)
            for s in m2.get("flow") or []:
                if not isinstance(s, dict):
                    continue
                if str(s.get("id")) == sid:
                    s["status"] = "review" if rc == 0 else "todo"
                    if rc == 0:
                        sig = compute_watches_sig(pdir, s.get("watches"), workspace_root=projects_dir)
                        write_text_atomic(
                            meta_path,
                            json.dumps({"sig": sig, "finished_at": time.time(), "duration_sec": dur, "rc": rc}),
                        )
                elif rc == 0 and s.get("kind") == "output" and sid in (s.get("inputs") or []):
                    if s.get("status") == "todo":
                        s["status"] = "review"
            write_yaml_atomic(yp, m2)

        HUB.broadcast("workspace_changed", {"projects": [project_id]})
        if rc == 0:
            HUB.broadcast(
                "toast",
                {"project_id": project_id, "message": f"✓ {step_title} finished ({dur}s)", "level": "success"},
            )
        else:
            HUB.broadcast(
                "toast",
                {"project_id": project_id, "message": f"✕ {step_title} failed — check Log", "level": "warn"},
            )

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "started": True, "step_id": sid, "command": cmd_str}


