"""Project discovery, locking, atomic I/O, schema loading, and scene mutations."""

from __future__ import annotations

import contextlib
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterator

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"
DEFAULT_PROJECTS_DIR = ROOT_DIR / "projects"

ALLOWED_SLOTS = {"image", "voiceover", "sfx", "video"}
ALLOWED_MEDIA_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
    ".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac",
    ".mp4", ".webm", ".mov", ".mkv",
}
FORBIDDEN_ASSET_DIR_PARTS = {
    ".ssh", ".gnupg", ".gpg", ".aws", ".azure", ".kube",
    ".docker", ".config", ".npm", ".netrc", ".git",
}

MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_JSON_BYTES = 4 * 1024 * 1024      # 4 MiB
NOTIFY_FILE = ".studio_notify.json"
PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

_LAST_GOOD_PROJECTS: dict[str, dict[str, Any]] = {}
_WRITE_LOCK = threading.Lock()

SKIP_DISCOVERY_DIRS = {"node_modules", "__pycache__", "venv", ".venv", "assets"}


def _normalize_pin_scope(scope: str | None) -> str:
    return "template" if str(scope or "").strip().lower() == "template" else "instance"


def _state_file_read(project_dir: Path, filename: str) -> Path:
    """Prefer root state file for backward compat, else .slopflow/<filename> sidecar."""
    root_path = project_dir / filename
    if root_path.exists():
        return root_path
    sidecar = project_dir / ".slopflow" / filename
    if sidecar.exists():
        return sidecar
    return root_path


def _state_file_write(project_dir: Path, filename: str) -> Path:
    """Write into .slopflow/<filename> if sidecar exists and root file doesn't."""
    root_path = project_dir / filename
    if root_path.exists():
        return root_path
    sidecar_dir = project_dir / ".slopflow"
    if sidecar_dir.is_dir():
        return sidecar_dir / filename
    return root_path



def discover_projects(projects_dir: Path) -> dict[str, Path]:
    """Recursively discover project.yaml files under projects_dir.

    Flat projects/<id>/project.yaml keep ID '<id>'.
    Nested paths like shows/noir/ep-01/project.yaml get ID 'shows__noir__ep-01'.
    If projects_dir itself contains project.yaml, register it as projects_dir.name.
    """
    root = projects_dir.resolve()
    found: dict[str, Path] = {}
    if not root.exists():
        return found

    if (root / "project.yaml").is_file():
        pid = re.sub(r"[^a-zA-Z0-9_-]", "_", root.name) or "project"
        found[pid] = root

    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and d not in SKIP_DISCOVERY_DIRS
        )
        cur_path = Path(cur)
        if cur_path == root:
            continue
        if "project.yaml" in files:
            rel = cur_path.relative_to(root)
            raw_id = "__".join(rel.parts)
            pid = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id)
            if not pid or pid in found:
                suffix = hashlib.sha1(raw_id.encode("utf-8")).hexdigest()[:6]
                pid = f"{(pid or 'proj')[:54]}_{suffix}"
            found[pid] = cur_path
    return found


def validate_identifier(value: str, label: str = "identifier") -> str:
    s = str(value or "").strip()
    if not s or ".." in s or "/" in s or "\\" in s or not SAFE_ID_RE.match(s):
        raise ValueError(f"Invalid {label}: {value!r}")
    return s


def safe_project_dir(projects_dir: Path, project_id: str) -> Path:
    pid = str(project_id or "").strip()
    if not pid or ".." in pid or "/" in pid or "\\" in pid:
        raise ValueError(f"Invalid project_id: {project_id!r}")
    root = projects_dir.resolve()
    discovered = discover_projects(root)
    if pid in discovered:
        return discovered[pid]
    if not PROJECT_ID_RE.match(pid):
        raise ValueError(f"Invalid project_id: {project_id!r}")
    pdir = (root / pid).resolve()
    if pdir.parent != root:
        raise ValueError(f"Project path escapes workspace: {project_id!r}")
    return pdir


@contextlib.contextmanager
def project_lock(project_dir: Path) -> Iterator[None]:
    """Cross-process AND cross-thread exclusive lock for a project directory."""
    pdir = project_dir.resolve()
    pdir.mkdir(parents=True, exist_ok=True)
    lock_path = pdir / ".slopflow.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        elif msvcrt is not None:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.05)
        yield
    finally:
        try:
            if locked:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)



def safe_resolve(base: Path, rel: str) -> Path:
    base_resolved = base.resolve()
    target = (base_resolved / rel).resolve()
    if target != base_resolved and base_resolved not in target.parents:
        raise ValueError(f"Path escapes project root: {rel}")
    return target


def sanitize_filename(name: str) -> str:
    stem = Path(name).stem
    suffix = Path(name).suffix.lower()
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-") or "file"
    suffix = re.sub(r"[^a-zA-Z0-9.]", "", suffix)[:12]
    return f"{stem[:64]}{suffix}"


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp_path), str(path))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp_path), str(path))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def read_yaml_file(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    return data if isinstance(data, dict) else {}


def write_yaml_atomic(path: Path, data: dict[str, Any]) -> None:
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    write_text_atomic(path, text)


def read_canvas_layout(project_dir: Path) -> dict[str, Any]:
    path = _state_file_read(project_dir, "canvas.json")
    if not path.exists():
        return {"nodes": {}, "viewport": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"nodes": {}, "viewport": None}
        data.setdefault("nodes", {})
        data.setdefault("viewport", None)
        return data
    except Exception:
        return {"nodes": {}, "viewport": None}


def write_canvas_layout(project_dir: Path, data: dict[str, Any]) -> None:
    path = _state_file_write(project_dir, "canvas.json")
    write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")



def update_scene_fields(
    projects_dir: Path, project_id: str, scene_id: str, patch: dict[str, Any]
) -> None:
    allowed = {"title", "script", "prompt", "notes", "status"}
    filtered = {k: v for k, v in patch.items() if k in allowed}
    if not filtered:
        return
    pdir = safe_project_dir(projects_dir, project_id)
    with project_lock(pdir):
        yp = pdir / "project.yaml"
        manifest = read_yaml_file(yp)
        idx, entry, ref_path = _find_scene_entry(manifest, pdir, scene_id)
        if "script" in filtered and isinstance(entry.get("script_file"), str):
            # Update markdown body while keeping frontmatter intact
            sf_path = safe_resolve(pdir, entry["script_file"])
            if sf_path.exists():
                raw = sf_path.read_text(encoding="utf-8")
                if raw.startswith("---\n") and "\n---\n" in raw:
                    fm_part = raw.split("\n---\n", 1)[0]
                    write_text_atomic(sf_path, f"{fm_part}\n---\n{filtered['script'].strip()}\n")
                else:
                    write_text_atomic(sf_path, filtered["script"].strip() + "\n")
                filtered = {k: v for k, v in filtered.items() if k != "script"}
        if filtered:
            if ref_path is not None and ref_path.exists():
                rdata = read_yaml_file(ref_path)
                rdata.update(filtered)
                write_yaml_atomic(ref_path, rdata)
            else:
                entry.update(filtered)
                manifest["scenes"][idx] = entry
                write_yaml_atomic(yp, manifest)


def read_feedback(project_dir: Path) -> dict[str, Any]:
    fb_path = _state_file_read(project_dir, "feedback.json")
    if not fb_path.exists():
        return {"project_id": project_dir.name, "pins": []}
    try:
        data = json.loads(fb_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"project_id": project_dir.name, "pins": []}
        data.setdefault("project_id", project_dir.name)
        data.setdefault("pins", [])
        return data
    except Exception:
        return {"project_id": project_dir.name, "pins": []}


def write_feedback(project_dir: Path, data: dict[str, Any]) -> None:
    fb_path = _state_file_write(project_dir, "feedback.json")
    write_text_atomic(fb_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def parse_script_markdown(text: str) -> tuple[dict[str, Any], str]:
    """Parse optional YAML frontmatter + Markdown body."""
    if text.startswith("---\n"):
        parts = text.split("\n---\n", 1)
        if len(parts) == 2:
            fm_raw, body = parts
            fm = yaml.safe_load(fm_raw[4:])
            return (fm if isinstance(fm, dict) else {}), body.strip()
    return {}, text.strip()



def project_agents_md(project_id: str) -> str:
    return f"""# slopflow Project — `{project_id}`

This folder is a **slopflow** storyboard workspace controlled by plain-text files.
No LLM API keys are used inside the GUI — you (the agent) edit files here and the browser hot-reloads live.

## Layout
- `project.yaml` — Hybrid storyboard manifest. Scenes can be defined **inline** (best for short-form) OR point to external files via `src: scenes/01.yaml` or `script_file: scenes/01.md` (best for long-form).
- `feedback.json` — Pending user pins created visually in the GUI:
  - Image/video box pins include **real cropped PNGs** (`crop_path`) + context box images (`context_path`) + normalized `box` coordinates + `note`.
  - Audio/video range pins include **real trimmed clips** (`clip_path`) + `start_sec` / `end_sec` + `note`.
- `assets/` — Images, voiceovers, SFX, and rendered video clips.
- `assets/pins/` — Auto-generated pin crops and audio slices.

## Ownership Rule
- **You own**: `project.yaml` (structure, scripts, prompts, attaching new assets), `scenes/*`, and `assets/*` (except `assets/pins/`).
- **The GUI owns**: `feedback.json` (plus light two-way updates to asset slots, scene order, and motion params).

## Optional MCP Tools (via `mcp_server.py`)
`list_projects`, `get_board`, `get_feedback`, `update_board`, `attach_asset`, `resolve_feedback`, `notify`

## Scene Schema (per entry in `scenes:`)
```yaml
- id: scene-01
  title: Opening Beat
  status: draft | review | approved
  duration_sec: 4.5
  script: "..."                 # OR script_file: scenes/01.md
  notes: "Visual / tone notes"
  prompt: "Image prompt..."
  assets:
    image: assets/scene01.png   # optional
    voiceover: assets/vo01.wav  # optional
    sfx: assets/sfx01.wav       # optional
    video: assets/clip01.mp4    # optional (future motion skill output)
  motion:                       # optional dynamic template metadata
    skill: ken-burns
    params:
      zoom: 1.12
      direction: in
```
"""


def create_project(projects_dir: Path, project_id: str, title: str, aspect: str = "9:16") -> Path:
    if not PROJECT_ID_RE.match(project_id):
        raise ValueError("Project ID must match [a-zA-Z0-9][a-zA-Z0-9_-]*")
    pdir = projects_dir / project_id
    if pdir.exists():
        raise FileExistsError(f"Project '{project_id}' already exists")
    (pdir / "assets" / "pins").mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 1,
        "id": project_id,
        "title": title.strip() or project_id,
        "aspect": aspect,
        "style": "cinematic",
        "scenes": [
            {
                "id": "scene-01",
                "title": "Opening Hook",
                "status": "draft",
                "duration_sec": 4.0,
                "script": "Drop your first script line here, or ask your agent to populate this storyboard.",
                "prompt": "Atmospheric establishing shot, moody lighting, crisp composition.",
                "assets": {},
                "motion": {"skill": "ken-burns", "params": {"zoom": 1.08, "pan": "center"}},
            }
        ],
    }
    write_yaml_atomic(pdir / "project.yaml", manifest)
    write_feedback(pdir, {"project_id": project_id, "pins": []})
    (pdir / "AGENTS.md").write_text(project_agents_md(project_id), encoding="utf-8")
    return pdir


def load_project_resolved(projects_dir: Path, project_id: str) -> dict[str, Any]:
    from slopflow.media import FFMPEG, probe_media_info
    from slopflow.runner import RUN_STATES, compute_watches_sig, is_project_trusted
    root = projects_dir.resolve()
    pdir = safe_project_dir(root, project_id)
    if not pdir.is_dir() or (pdir != root and root not in pdir.parents):
        raise FileNotFoundError(f"Project not found: {project_id}")

    yaml_path = pdir / "project.yaml"
    if not yaml_path.exists():
        raise FileNotFoundError(f"Missing project.yaml in {project_id}")

    raw_yaml_text = yaml_path.read_text(encoding="utf-8")
    cache_key = str(pdir.resolve())
    try:
        manifest = yaml.safe_load(raw_yaml_text)
        if not isinstance(manifest, dict):
            raise ValueError("project.yaml must be a YAML mapping")
    except (yaml.YAMLError, ValueError) as exc:
        cached = _LAST_GOOD_PROJECTS.get(cache_key)
        if cached is not None:
            stale_copy = dict(cached)
            stale_copy["parse_warning"] = f"project.yaml parse error (showing last good state): {exc}"
            return stale_copy
        raise

    raw_scenes = manifest.get("scenes") or []
    resolved_scenes: list[dict[str, Any]] = []
    ref_files: dict[str, str] = {"project.yaml": raw_yaml_text}

    for idx, entry in enumerate(raw_scenes):
        if not isinstance(entry, dict):
            continue
        scene_source = "project.yaml"
        scene_is_ref = False
        scene_data = dict(entry)

        if "src" in entry and isinstance(entry["src"], str):
            ref_path = safe_resolve(pdir, entry["src"])
            scene_source = entry["src"]
            scene_is_ref = True
            if ref_path.exists():
                ref_text = ref_path.read_text(encoding="utf-8")
                ref_files[entry["src"]] = ref_text
                loaded = yaml.safe_load(ref_text) or {}
                if isinstance(loaded, dict):
                    merged = dict(loaded)
                    for k, v in entry.items():
                        if k != "src":
                            merged[k] = v
                    scene_data = merged
            else:
                scene_data["_missing_ref"] = entry["src"]

        script_source = scene_source
        if "script_file" in scene_data and isinstance(scene_data["script_file"], str):
            sf_rel = scene_data["script_file"]
            sf_path = safe_resolve(pdir, sf_rel)
            script_source = sf_rel
            if sf_path.exists():
                sf_text = sf_path.read_text(encoding="utf-8")
                ref_files[sf_rel] = sf_text
                fm, body = parse_script_markdown(sf_text)
                if not scene_data.get("title") and fm.get("title"):
                    scene_data["title"] = fm["title"]
                if not scene_data.get("duration_sec") and fm.get("duration_sec"):
                    scene_data["duration_sec"] = fm["duration_sec"]
                if not scene_data.get("prompt") and fm.get("prompt"):
                    scene_data["prompt"] = fm["prompt"]
                scene_data["script"] = body
            else:
                scene_data["_missing_script_file"] = sf_rel

        scene_id = str(scene_data.get("id") or f"scene-{idx + 1:02d}")
        assets_raw = scene_data.get("assets") if isinstance(scene_data.get("assets"), dict) else {}
        assets_resolved: dict[str, Any] = {}
        for slot in ALLOWED_SLOTS:
            rel = assets_raw.get(slot)
            if isinstance(rel, str) and rel.strip():
                try:
                    ap = safe_resolve(pdir, rel)
                    exists = ap.is_file()
                    info = probe_media_info(ap) if exists else {}
                except ValueError:
                    exists = False
                    info = {}
                assets_resolved[slot] = {
                    "path": rel,
                    "exists": exists,
                    "url": f"/media/{urllib.parse.quote(project_id)}/{urllib.parse.quote(rel)}",
                    "meta": info,
                }
            else:
                assets_resolved[slot] = None

        ov_rel = assets_raw.get("overlays")
        if isinstance(ov_rel, str) and ov_rel.strip():
            try:
                ov_path = safe_resolve(pdir, ov_rel)
                assets_resolved["overlays"] = {
                    "path": ov_rel,
                    "exists": ov_path.is_file(),
                    "url": f"/media/{urllib.parse.quote(project_id)}/{urllib.parse.quote(ov_rel)}",
                }
            except ValueError:
                assets_resolved["overlays"] = None

        resolved_scenes.append(
            {
                "id": scene_id,
                "index": idx,
                "title": str(scene_data.get("title") or scene_id),
                "status": str(scene_data.get("status") or "draft"),
                "duration_sec": float(scene_data.get("duration_sec") or 0.0),
                "script": str(scene_data.get("script") or ""),
                "notes": str(scene_data.get("notes") or ""),
                "prompt": str(scene_data.get("prompt") or ""),
                "assets": assets_resolved,
                "motion": scene_data.get("motion") if isinstance(scene_data.get("motion"), dict) else None,
                "_source": scene_source,
                "_is_ref": scene_is_ref,
                "_script_source": script_source,
                "_has_script_ref": bool(scene_data.get("script_file")),
                "_missing_ref": scene_data.get("_missing_ref"),
                "_missing_script_file": scene_data.get("_missing_script_file"),
            }
        )

    feedback = read_feedback(pdir)
    pins = feedback.get("pins", [])
    for pin in pins:
        if pin.get("crop_path"):
            pin["crop_url"] = f"/media/{urllib.parse.quote(project_id)}/{urllib.parse.quote(pin['crop_path'])}"
        if pin.get("context_path"):
            pin["context_url"] = f"/media/{urllib.parse.quote(project_id)}/{urllib.parse.quote(pin['context_path'])}"
        if pin.get("clip_path"):
            pin["clip_url"] = f"/media/{urllib.parse.quote(project_id)}/{urllib.parse.quote(pin['clip_path'])}"

    flow_out: list[dict[str, Any]] = []
    for step in (manifest.get("flow") if isinstance(manifest.get("flow"), list) else []):
        if not isinstance(step, dict):
            continue
        sc = dict(step)
        sid = str(sc.get("id") or "")
        sc["has_log"] = (pdir / ".runs" / f"{sid}.log").exists()
        rs = RUN_STATES.get((project_id, sid))
        if rs:
            sc["run_state"] = rs

        # Resolve declared real intermediate outputs
        resolved_outputs = []
        for out_item in (sc.get("outputs") if isinstance(sc.get("outputs"), list) else []):
            if not isinstance(out_item, dict) or not isinstance(out_item.get("path"), str):
                continue
            orel = out_item["path"]
            try:
                op = safe_resolve(pdir, orel)
                exists = op.is_file()
            except ValueError:
                exists = False
            resolved_outputs.append(
                {
                    **out_item,
                    "exists": exists,
                    "url": f"/media/{urllib.parse.quote(project_id)}/{urllib.parse.quote(orel)}",
                }
            )
        if resolved_outputs:
            sc["outputs"] = resolved_outputs

        # Lightweight input-hash staleness check
        stale = False
        watches = sc.get("watches")
        meta_path = pdir / ".runs" / f"{sid}.meta.json"
        if isinstance(watches, list) and watches and meta_path.is_file():
            try:
                saved = json.loads(meta_path.read_text(encoding="utf-8"))
                curr_sig = compute_watches_sig(pdir, watches, workspace_root=projects_dir)
                if saved.get("sig") and curr_sig != saved.get("sig"):
                    stale = True
            except Exception:
                pass
        sc["stale"] = stale

        flow_out.append(sc)

    result = {
        "id": project_id,
        "title": str(manifest.get("title") or project_id),
        "aspect": str(manifest.get("aspect") or "9:16"),
        "style": str(manifest.get("style") or ""),
        "goal": str(manifest.get("goal") or ""),
        "mode": "hybrid" if any(s["_is_ref"] or s["_has_script_ref"] for s in resolved_scenes) else "inline",
        "path": str(pdir),
        "plan": manifest.get("plan") if isinstance(manifest.get("plan"), list) else [],
        "flow": flow_out,
        "scenes": resolved_scenes,
        "pins": pins,
        "layout": read_canvas_layout(pdir),
        "trusted": is_project_trusted(pdir, manifest),
        "sources": ref_files,
        "capabilities": {
            "ffmpeg": bool(FFMPEG),
            "pillow": True,
        },
    }
    _LAST_GOOD_PROJECTS[cache_key] = dict(result)
    return result


def list_projects(projects_dir: Path) -> list[dict[str, Any]]:
    from slopflow.runner import compute_watches_sig
    root = projects_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    discovered = discover_projects(root)
    out = []
    for pid, child in sorted(discovered.items(), key=lambda kv: kv[0]):
        yp = child / "project.yaml"
        try:
            rel_path = "." if child == root else child.relative_to(root).as_posix()
        except ValueError:
            rel_path = child.name
        try:
            manifest = read_yaml_file(yp)
            fb = read_feedback(child)
            pins = fb.get("pins", [])
            pending = sum(1 for p in pins if p.get("status", "pending") == "pending")
            scenes = manifest.get("scenes") or []
            mode = "hybrid" if any(
                isinstance(s, dict) and (s.get("src") or s.get("script_file")) for s in scenes
            ) else "inline"

            # Compute lightweight overview stats (duration, stale steps, thumbnail)
            total_dur = 0.0
            thumb_url = None
            for s in scenes:
                if not isinstance(s, dict):
                    continue
                if s.get("duration_sec") is not None:
                    try:
                        total_dur += float(s["duration_sec"])
                    except (TypeError, ValueError):
                        pass
                if thumb_url is None:
                    assets = s.get("assets") if isinstance(s.get("assets"), dict) else {}
                    img = assets.get("image")
                    if isinstance(img, str) and img.strip():
                        try:
                            ip = safe_resolve(child, img)
                            if ip.is_file():
                                enc_pid = urllib.parse.quote(pid, safe="")
                                enc_img = urllib.parse.quote(img, safe="/")
                                thumb_url = f"/api/projects/{enc_pid}/asset?path={enc_img}"
                        except Exception:
                            pass

            stale_steps = 0
            for step in manifest.get("flow") or []:
                if not isinstance(step, dict):
                    continue
                watches = step.get("watches")
                if not watches:
                    continue
                sid = str(step.get("id") or "")
                meta_path = child / ".runs" / f"{sid}.meta.json"
                if not meta_path.is_file():
                    continue
                try:
                    last = json.loads(meta_path.read_text(encoding="utf-8"))
                    last_sig = str(last.get("sig") or "")
                    curr_sig = compute_watches_sig(child, watches, workspace_root=root)
                    if last_sig and curr_sig and last_sig != curr_sig:
                        stale_steps += 1
                except Exception:
                    pass

            out.append(
                {
                    "id": pid,
                    "rel_path": rel_path,
                    "title": str(manifest.get("title") or pid),
                    "aspect": str(manifest.get("aspect") or "9:16"),
                    "mode": mode,
                    "scene_count": len(scenes),
                    "pending_pins": pending,
                    "total_pins": len(pins),
                    "stale_steps": stale_steps,
                    "total_duration_sec": round(total_dur, 1),
                    "thumbnail": thumb_url,
                }
            )
        except Exception as exc:
            out.append(
                {
                    "id": pid,
                    "rel_path": rel_path,
                    "title": pid,
                    "error": str(exc),
                    "scene_count": 0,
                    "pending_pins": 0,
                    "total_pins": 0,
                    "stale_steps": 0,
                    "total_duration_sec": 0.0,
                    "thumbnail": None,
                }
            )
    return out


# ---------------------------------------------------------------------------
# Light Two-Way Mutations (preserving src / script_file refs!)
# ---------------------------------------------------------------------------


def _find_scene_entry(manifest: dict[str, Any], pdir: Path, scene_id: str) -> tuple[int, dict[str, Any], Path | None]:
    scenes = manifest.get("scenes") or []
    for idx, entry in enumerate(scenes):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("id") or "") == scene_id:
            if isinstance(entry.get("src"), str):
                return idx, entry, safe_resolve(pdir, entry["src"])
            return idx, entry, None
        if isinstance(entry.get("src"), str):
            try:
                rp = safe_resolve(pdir, entry["src"])
                if rp.exists():
                    rdata = read_yaml_file(rp)
                    if str(rdata.get("id") or "") == scene_id:
                        return idx, entry, rp
            except Exception:
                pass
    raise KeyError(f"Scene not found: {scene_id}")


def set_scene_asset(projects_dir: Path, project_id: str, scene_id: str, slot: str, rel_asset: str) -> None:
    if slot not in ALLOWED_SLOTS:
        raise ValueError(f"Invalid slot: {slot}")
    pdir = safe_project_dir(projects_dir, project_id)
    with project_lock(pdir):
        yp = pdir / "project.yaml"
        manifest = read_yaml_file(yp)
        idx, entry, ref_path = _find_scene_entry(manifest, pdir, scene_id)
        if ref_path is not None and ref_path.exists():
            rdata = read_yaml_file(ref_path)
            rdata.setdefault("assets", {})[slot] = rel_asset
            write_yaml_atomic(ref_path, rdata)
        else:
            entry.setdefault("assets", {})[slot] = rel_asset
            manifest["scenes"][idx] = entry
            write_yaml_atomic(yp, manifest)


def reorder_scenes(projects_dir: Path, project_id: str, ordered_ids: list[str]) -> None:
    pdir = safe_project_dir(projects_dir, project_id)
    with project_lock(pdir):
        yp = pdir / "project.yaml"
        manifest = read_yaml_file(yp)
        scenes = manifest.get("scenes") or []
        by_id: dict[str, dict[str, Any]] = {}
        order_fallback: list[dict[str, Any]] = []
        for idx, entry in enumerate(scenes):
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("id") or "")
            if not sid and isinstance(entry.get("src"), str):
                try:
                    rdata = read_yaml_file(safe_resolve(pdir, entry["src"]))
                    sid = str(rdata.get("id") or f"scene-{idx + 1:02d}")
                except Exception:
                    sid = f"scene-{idx + 1:02d}"
            elif not sid:
                sid = f"scene-{idx + 1:02d}"
            by_id[sid] = entry
            order_fallback.append(entry)

        new_scenes: list[dict[str, Any]] = []
        seen = set()
        for sid in ordered_ids:
            if sid in by_id and sid not in seen:
                new_scenes.append(by_id[sid])
                seen.add(sid)
        for entry in order_fallback:
            # append any unmentioned entries so nothing is ever lost
            if entry not in new_scenes:
                new_scenes.append(entry)

        manifest["scenes"] = new_scenes
        write_yaml_atomic(yp, manifest)


def update_scene_motion(
    projects_dir: Path, project_id: str, scene_id: str, motion: dict[str, Any]
) -> None:
    pdir = safe_project_dir(projects_dir, project_id)
    with project_lock(pdir):
        yp = pdir / "project.yaml"
        manifest = read_yaml_file(yp)
        idx, entry, ref_path = _find_scene_entry(manifest, pdir, scene_id)
        if ref_path is not None and ref_path.exists():
            rdata = read_yaml_file(ref_path)
            rdata["motion"] = motion
            write_yaml_atomic(ref_path, rdata)
        else:
            entry["motion"] = motion
            manifest["scenes"][idx] = entry
            write_yaml_atomic(yp, manifest)


