#!/usr/bin/env python3
"""
slopflow — Local zero-API-key visual studio server for agent-driven storyboards.

Features:
- Multi-project workspace hub under ./projects/
- Hybrid project.yaml loader (supports inline scenes AND src / script_file refs)
- Live SSE file watcher (auto-reloads browser when agents edit files)
- Image & paused-video box pin cropping (Pillow + ffmpeg)
- Audio / video time-range slicing (ffmpeg) + cached waveform peak extraction (ffmpeg + numpy)
- Light two-way editing (drag-and-drop asset uploads, scene reorder, motion params)
- HTTP Range streaming for smooth audio/video seeking
- Live agent toast notifications via .studio_notify.json

Usage:
  python3 studio.py [--port 4173] [--projects ./projects]
"""

from __future__ import annotations

import argparse
import io
import json
import mimetypes
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from PIL import Image, ImageDraw

ROOT_DIR = Path(__file__).resolve().parent
WEB_DIR = ROOT_DIR / "web"
DEFAULT_PROJECTS_DIR = ROOT_DIR / "projects"

ALLOWED_SLOTS = {"image", "voiceover", "sfx", "video"}
NOTIFY_FILE = ".studio_notify.json"
PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("audio/wav", ".wav")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg") or (
        str(Path.home() / ".local/bin/ffmpeg")
        if (Path.home() / ".local/bin/ffmpeg").exists()
        else None
    )


FFMPEG = find_ffmpeg()

# ---------------------------------------------------------------------------
# SSE Event Hub
# ---------------------------------------------------------------------------


class EventHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[list[str]] = []

    def subscribe(self) -> list[str]:
        q: list[str] = []
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: list[str]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def broadcast(self, event: str, data: dict[str, Any]) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data)}\n\n"
        with self._lock:
            for q in list(self._clients):
                q.append(payload)


HUB = EventHub()
WAVEFORM_CACHE: dict[tuple[str, float, int], dict[str, Any]] = {}
MEDIA_META_CACHE: dict[tuple[str, float], dict[str, Any]] = {}
RUN_STATES: dict[tuple[str, str], dict[str, Any]] = {}
_WRITE_LOCK = threading.Lock()


def compute_watches_sig(pdir: Path, watches: list[str] | None) -> str:
    if not watches:
        return ""
    parts: list[str] = []
    for rel in sorted(str(w) for w in watches):
        try:
            fp = safe_resolve(pdir, rel)
            if fp.is_file():
                st = fp.stat()
                parts.append(f"{rel}:{st.st_size}:{int(st.st_mtime)}")
            else:
                parts.append(f"{rel}:missing")
        except Exception:
            parts.append(f"{rel}:err")
    return "|".join(parts)


def start_flow_step(projects_dir: Path, project_id: str, step_id: str) -> dict[str, Any]:
    """Launch a flow step's `run:` command in the background and stream status via SSE."""
    pdir = (projects_dir / project_id).resolve()
    yp = pdir / "project.yaml"
    with _WRITE_LOCK:
        manifest = read_yaml_file(yp)
        step = next(
            (s for s in (manifest.get("flow") or []) if isinstance(s, dict) and str(s.get("id")) == step_id),
            None,
        )
        if not step:
            raise KeyError(f"Flow step not found: {step_id}")
        cmd_tpl = str(step.get("run") or "").strip()
        if not cmd_tpl:
            raise ValueError(f"Flow step '{step_id}' has no `run:` command")
        step_title = str(step.get("title") or step_id)
        if RUN_STATES.get((project_id, step_id), {}).get("running"):
            return {"ok": True, "already_running": True, "step_id": step_id}
        step["status"] = "working"
        write_yaml_atomic(yp, manifest)

    cmd_str = (
        cmd_tpl.replace("{project_dir}", shlex.quote(str(pdir)))
        .replace("{root_dir}", shlex.quote(str(ROOT_DIR)))
        .replace("{ffmpeg}", shlex.quote(FFMPEG or "ffmpeg"))
    )
    runs_dir = pdir / ".runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = runs_dir / f"{step_id}.log"

    RUN_STATES[(project_id, step_id)] = {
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
        try:
            proc = subprocess.run(
                cmd_str,
                shell=True,
                cwd=str(pdir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=300,
            )
            rc = proc.returncode
            output_lines.append(proc.stdout or "")
        except subprocess.TimeoutExpired:
            output_lines.append("\n[ERROR] Timed out after 300s\n")
        except Exception as exc:
            output_lines.append(f"\n[ERROR] {exc}\n")

        dur = round(time.time() - t0, 2)
        output_lines.append(f"\n[exit {rc} in {dur}s]\n")
        log_path.write_text("".join(output_lines), encoding="utf-8")

        RUN_STATES[(project_id, step_id)] = {
            "running": False,
            "started_at": t0,
            "returncode": rc,
            "duration_sec": dur,
            "command": cmd_str,
        }

        with _WRITE_LOCK:
            m2 = read_yaml_file(yp)
            for s in m2.get("flow") or []:
                if not isinstance(s, dict):
                    continue
                if str(s.get("id")) == step_id:
                    s["status"] = "review" if rc == 0 else "todo"
                    if rc == 0:
                        sig = compute_watches_sig(pdir, s.get("watches"))
                        meta_path = runs_dir / f"{step_id}.meta.json"
                        meta_path.write_text(
                            json.dumps({"sig": sig, "finished_at": time.time(), "duration_sec": dur, "rc": rc}),
                            encoding="utf-8",
                        )
                elif rc == 0 and s.get("kind") == "output" and step_id in (s.get("inputs") or []):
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
    return {"ok": True, "started": True, "step_id": step_id, "command": cmd_str}


# ---------------------------------------------------------------------------
# Path & Project Helpers
# ---------------------------------------------------------------------------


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


def read_yaml_file(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    return data if isinstance(data, dict) else {}


def write_yaml_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def read_canvas_layout(project_dir: Path) -> dict[str, Any]:
    path = project_dir / "canvas.json"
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
    path = project_dir / "canvas.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def create_note_pin(
    projects_dir: Path,
    project_id: str,
    note: str,
    x: float,
    y: float,
    scene_id: str | None = None,
    slot: str | None = None,
) -> dict[str, Any]:
    pdir = projects_dir / project_id
    pin_id = f"pin_{uuid.uuid4().hex[:8]}"
    pin = {
        "id": pin_id,
        "type": "sticky_note",
        "status": "pending",
        "scene_id": scene_id or "",
        "slot": slot or "canvas",
        "pos": {"x": round(float(x), 1), "y": round(float(y), 1)},
        "note": note.strip(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with _WRITE_LOCK:
        fb = read_feedback(pdir)
        fb["pins"].append(pin)
        write_feedback(pdir, fb)
    return pin


def update_scene_fields(
    projects_dir: Path, project_id: str, scene_id: str, patch: dict[str, Any]
) -> None:
    allowed = {"title", "script", "prompt", "notes", "status"}
    filtered = {k: v for k, v in patch.items() if k in allowed}
    if not filtered:
        return
    with _WRITE_LOCK:
        pdir = projects_dir / project_id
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
                    sf_path.write_text(f"{fm_part}\n---\n{filtered['script'].strip()}\n", encoding="utf-8")
                else:
                    sf_path.write_text(filtered["script"].strip() + "\n", encoding="utf-8")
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
    fb_path = project_dir / "feedback.json"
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
    fb_path = project_dir / "feedback.json"
    tmp = fb_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(fb_path)


def parse_script_markdown(text: str) -> tuple[dict[str, Any], str]:
    """Parse optional YAML frontmatter + Markdown body."""
    if text.startswith("---\n"):
        parts = text.split("\n---\n", 1)
        if len(parts) == 2:
            fm_raw, body = parts
            fm = yaml.safe_load(fm_raw[4:])
            return (fm if isinstance(fm, dict) else {}), body.strip()
    return {}, text.strip()


def probe_media_info(file_path: Path) -> dict[str, Any]:
    if not file_path.exists():
        return {}
    stat = file_path.stat()
    key = (str(file_path), stat.st_mtime)
    if key in MEDIA_META_CACHE:
        return MEDIA_META_CACHE[key]

    info: dict[str, Any] = {"size_bytes": stat.st_size}
    ext = file_path.suffix.lower()

    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
        try:
            with Image.open(file_path) as im:
                info["width"], info["height"] = im.size
                info["format"] = im.format
        except Exception:
            pass
    elif FFMPEG and ext in {".wav", ".mp3", ".ogg", ".m4a", ".flac", ".aac", ".mp4", ".webm", ".mov"}:
        try:
            res = subprocess.run(
                [FFMPEG, "-hide_banner", "-i", str(file_path)],
                capture_output=True,
                text=True,
                timeout=8,
            )
            stderr = res.stderr
            m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
            if m_dur:
                h, m, s = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
                info["duration_sec"] = round(h * 3600 + m * 60 + s, 3)
            m_dim = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", stderr)
            if m_dim:
                info["width"] = int(m_dim.group(1))
                info["height"] = int(m_dim.group(2))
        except Exception:
            pass

    MEDIA_META_CACHE[key] = info
    return info


def get_waveform_peaks(file_path: Path, bins: int = 200) -> dict[str, Any]:
    bins = max(32, min(600, bins))
    stat = file_path.stat()
    key = (str(file_path), stat.st_mtime, bins)
    if key in WAVEFORM_CACHE:
        return WAVEFORM_CACHE[key]

    if not FFMPEG:
        return {"duration_sec": 0.0, "peaks": [0.0] * bins, "error": "ffmpeg not found"}

    cmd = [
        FFMPEG,
        "-v",
        "error",
        "-i",
        str(file_path),
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "s16le",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=20)
    if res.returncode != 0 or not res.stdout:
        return {"duration_sec": 0.0, "peaks": [0.0] * bins, "error": "failed to decode audio"}

    samples = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    duration_sec = round(len(samples) / 8000.0, 3)
    if len(samples) == 0:
        return {"duration_sec": 0.0, "peaks": [0.0] * bins}

    chunk_size = max(1, len(samples) // bins)
    trimmed = samples[: chunk_size * bins]
    if len(trimmed) < bins:
        peaks = np.abs(samples).tolist()
        peaks += [0.0] * (bins - len(peaks))
    else:
        matrix = np.abs(trimmed.reshape(bins, chunk_size))
        peaks = matrix.max(axis=1).tolist()

    max_val = max(peaks) if peaks else 1.0
    if max_val > 0.001:
        peaks = [round(p / max_val, 3) for p in peaks]
    else:
        peaks = [0.0 for _ in peaks]

    out = {"duration_sec": duration_sec, "peaks": peaks}
    WAVEFORM_CACHE[key] = out
    return out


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
    if not PROJECT_ID_RE.match(project_id):
        raise ValueError("Invalid project id")
    pdir = (projects_dir / project_id).resolve()
    if not pdir.is_dir() or projects_dir.resolve() not in pdir.parents:
        raise FileNotFoundError(f"Project not found: {project_id}")

    yaml_path = pdir / "project.yaml"
    if not yaml_path.exists():
        raise FileNotFoundError(f"Missing project.yaml in {project_id}")

    raw_yaml_text = yaml_path.read_text(encoding="utf-8")
    manifest = yaml.safe_load(raw_yaml_text)
    if not isinstance(manifest, dict):
        raise ValueError("project.yaml must be a YAML mapping")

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
                curr_sig = compute_watches_sig(pdir, watches)
                if saved.get("sig") and curr_sig != saved.get("sig"):
                    stale = True
            except Exception:
                pass
        sc["stale"] = stale

        flow_out.append(sc)

    return {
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
        "sources": ref_files,
        "capabilities": {
            "ffmpeg": bool(FFMPEG),
            "pillow": True,
        },
    }


def list_projects(projects_dir: Path) -> list[dict[str, Any]]:
    projects_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for child in sorted(projects_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        yp = child / "project.yaml"
        if not yp.exists():
            continue
        try:
            manifest = read_yaml_file(yp)
            fb = read_feedback(child)
            pins = fb.get("pins", [])
            pending = sum(1 for p in pins if p.get("status", "pending") == "pending")
            scenes = manifest.get("scenes") or []
            mode = "hybrid" if any(
                isinstance(s, dict) and (s.get("src") or s.get("script_file")) for s in scenes
            ) else "inline"
            out.append(
                {
                    "id": child.name,
                    "title": str(manifest.get("title") or child.name),
                    "aspect": str(manifest.get("aspect") or "9:16"),
                    "mode": mode,
                    "scene_count": len(scenes),
                    "pending_pins": pending,
                    "total_pins": len(pins),
                }
            )
        except Exception as exc:
            out.append(
                {
                    "id": child.name,
                    "title": child.name,
                    "error": str(exc),
                    "scene_count": 0,
                    "pending_pins": 0,
                    "total_pins": 0,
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
    with _WRITE_LOCK:
        pdir = projects_dir / project_id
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
    with _WRITE_LOCK:
        pdir = projects_dir / project_id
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
    with _WRITE_LOCK:
        pdir = projects_dir / project_id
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


# ---------------------------------------------------------------------------
# Pin Creation (Real Crops via Pillow & Real Clips via ffmpeg!)
# ---------------------------------------------------------------------------


def create_box_pin(
    projects_dir: Path,
    project_id: str,
    scene_id: str,
    slot: str,
    box: dict[str, float],
    note: str,
    time_sec: float | None = None,
) -> dict[str, Any]:
    project = load_project_resolved(projects_dir, project_id)
    scene = next((s for s in project["scenes"] if s["id"] == scene_id), None)
    if not scene:
        raise KeyError(f"Scene not found: {scene_id}")
    asset = scene["assets"].get(slot)
    if not asset or not asset["exists"]:
        raise FileNotFoundError(f"No asset file for {scene_id}.{slot}")

    pdir = projects_dir / project_id
    src_path = safe_resolve(pdir, asset["path"])
    pins_dir = pdir / "assets" / "pins"
    pins_dir.mkdir(parents=True, exist_ok=True)
    pin_id = f"pin_{uuid.uuid4().hex[:8]}"

    # Extract frame if video, else open image directly
    if slot == "video":
        if not FFMPEG:
            raise RuntimeError("ffmpeg is required to extract video frames")
        frame_tmp = pins_dir / f"{pin_id}_frame.png"
        t = max(0.0, float(time_sec or 0.0))
        subprocess.run(
            [FFMPEG, "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(src_path), "-frames:v", "1", str(frame_tmp)],
            check=True,
            timeout=15,
        )
        im = Image.open(frame_tmp).convert("RGB")
        frame_tmp.unlink(missing_ok=True)
    else:
        im = Image.open(src_path).convert("RGB")

    w_img, h_img = im.size
    x = max(0.0, min(1.0, float(box.get("x", 0))))
    y = max(0.0, min(1.0, float(box.get("y", 0))))
    w = max(0.01, min(1.0 - x, float(box.get("w", 0.2))))
    h = max(0.01, min(1.0 - y, float(box.get("h", 0.2))))

    left = int(round(x * w_img))
    top = int(round(y * h_img))
    right = max(left + 4, min(w_img, int(round((x + w) * w_img))))
    bottom = max(top + 4, min(h_img, int(round((y + h) * h_img))))

    crop_rel = f"assets/pins/{pin_id}_crop.png"
    ctx_rel = f"assets/pins/{pin_id}_ctx.png"

    im.crop((left, top, right, bottom)).save(pdir / crop_rel, format="PNG")

    ctx = im.copy()
    draw = ImageDraw.Draw(ctx)
    stroke = max(3, int(min(w_img, h_img) * 0.006))
    draw.rectangle([left, top, right, bottom], outline="#f59e0b", width=stroke)
    ctx.thumbnail((960, 960))
    ctx.save(pdir / ctx_rel, format="PNG")

    pin = {
        "id": pin_id,
        "type": "video_box" if slot == "video" else "image_box",
        "status": "pending",
        "scene_id": scene_id,
        "scene_title": scene["title"],
        "slot": slot,
        "asset_path": asset["path"],
        "box": {"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4)},
        "pixel_box": {"left": left, "top": top, "right": right, "bottom": bottom},
        "time_sec": round(float(time_sec), 3) if slot == "video" and time_sec is not None else None,
        "crop_path": crop_rel,
        "context_path": ctx_rel,
        "note": note.strip(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with _WRITE_LOCK:
        fb = read_feedback(pdir)
        fb["pins"].append(pin)
        write_feedback(pdir, fb)
    return pin


def create_range_pin(
    projects_dir: Path,
    project_id: str,
    scene_id: str,
    slot: str,
    start_sec: float,
    end_sec: float,
    note: str,
) -> dict[str, Any]:
    if not FFMPEG:
        raise RuntimeError("ffmpeg is required to slice audio/video clips")
    project = load_project_resolved(projects_dir, project_id)
    scene = next((s for s in project["scenes"] if s["id"] == scene_id), None)
    if not scene:
        raise KeyError(f"Scene not found: {scene_id}")
    asset = scene["assets"].get(slot)
    if not asset or not asset["exists"]:
        raise FileNotFoundError(f"No asset file for {scene_id}.{slot}")

    start = max(0.0, float(start_sec))
    end = max(start + 0.1, float(end_sec))
    dur = end - start

    pdir = projects_dir / project_id
    src_path = safe_resolve(pdir, asset["path"])
    pins_dir = pdir / "assets" / "pins"
    pins_dir.mkdir(parents=True, exist_ok=True)
    pin_id = f"pin_{uuid.uuid4().hex[:8]}"

    clip_rel = f"assets/pins/{pin_id}_clip.wav"
    cmd = [
        FFMPEG,
        "-y",
        "-v",
        "error",
        "-ss",
        f"{start:.3f}",
        "-t",
        f"{dur:.3f}",
        "-i",
        str(src_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "24000",
        str(pdir / clip_rel),
    ]
    subprocess.run(cmd, check=True, timeout=20)

    pin = {
        "id": pin_id,
        "type": "video_range" if slot == "video" else "audio_range",
        "status": "pending",
        "scene_id": scene_id,
        "scene_title": scene["title"],
        "slot": slot,
        "asset_path": asset["path"],
        "start_sec": round(start, 3),
        "end_sec": round(end, 3),
        "duration_sec": round(dur, 3),
        "clip_path": clip_rel,
        "note": note.strip(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with _WRITE_LOCK:
        fb = read_feedback(pdir)
        fb["pins"].append(pin)
        write_feedback(pdir, fb)
    return pin


def delete_pin(projects_dir: Path, project_id: str, pin_id: str) -> None:
    pdir = projects_dir / project_id
    with _WRITE_LOCK:
        fb = read_feedback(pdir)
        kept = []
        removed = None
        for p in fb.get("pins", []):
            if p.get("id") == pin_id:
                removed = p
            else:
                kept.append(p)
        fb["pins"] = kept
        write_feedback(pdir, fb)
    if removed:
        for key in ("crop_path", "context_path", "clip_path"):
            rel = removed.get(key)
            if isinstance(rel, str):
                try:
                    safe_resolve(pdir, rel).unlink(missing_ok=True)
                except Exception:
                    pass


def update_pin(projects_dir: Path, project_id: str, pin_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    pdir = projects_dir / project_id
    with _WRITE_LOCK:
        fb = read_feedback(pdir)
        found = None
        for p in fb.get("pins", []):
            if p.get("id") == pin_id:
                if "note" in patch and isinstance(patch["note"], str):
                    p["note"] = patch["note"].strip()
                if "status" in patch and patch["status"] in {"pending", "resolved"}:
                    p["status"] = patch["status"]
                if "pos" in patch and isinstance(patch["pos"], dict):
                    p["pos"] = {
                        "x": round(float(patch["pos"].get("x", 0)), 1),
                        "y": round(float(patch["pos"].get("y", 0)), 1),
                    }
                found = p
                break
        if not found:
            raise KeyError(f"Pin not found: {pin_id}")
        write_feedback(pdir, fb)
        return found


# ---------------------------------------------------------------------------
# Background File Watcher
# ---------------------------------------------------------------------------


def snapshot_projects(projects_dir: Path) -> dict[str, float]:
    snap: dict[str, float] = {}
    if not projects_dir.exists():
        return snap
    for root, dirs, files in os.walk(projects_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if fname.endswith(".tmp") or fname == "canvas.json":
                continue
            fpath = Path(root) / fname
            try:
                snap[str(fpath)] = fpath.stat().st_mtime
            except OSError:
                pass
    return snap


def watcher_loop(projects_dir: Path) -> None:
    prev = snapshot_projects(projects_dir)
    last_notify_mtime = 0.0
    notify_path = projects_dir / NOTIFY_FILE
    if notify_path.exists():
        last_notify_mtime = notify_path.stat().st_mtime

    while True:
        time.sleep(0.55)
        try:
            curr = snapshot_projects(projects_dir)
            if curr != prev:
                changed_projects = set()
                all_keys = set(curr.keys()) | set(prev.keys())
                for k in all_keys:
                    if curr.get(k) != prev.get(k):
                        try:
                            rel = Path(k).relative_to(projects_dir)
                            if len(rel.parts) >= 1 and not rel.parts[0].startswith("."):
                                changed_projects.add(rel.parts[0])
                        except ValueError:
                            pass
                prev = curr
                if changed_projects:
                    HUB.broadcast("workspace_changed", {"projects": sorted(changed_projects)})

            if notify_path.exists():
                mt = notify_path.stat().st_mtime
                if mt > last_notify_mtime:
                    last_notify_mtime = mt
                    data = json.loads(notify_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("message"):
                        HUB.broadcast("toast", data)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------


def make_handler(projects_dir: Path):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Quiet static polling logs; print errors only
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def _serve_file(self, path: Path, allow_range: bool = True) -> None:
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return
            mime, _ = mimetypes.guess_type(str(path))
            ctype = mime or "application/octet-stream"
            size = path.stat().st_size

            range_header = self.headers.get("Range") if allow_range else None
            if range_header and range_header.startswith("bytes="):
                m = re.match(r"bytes=(\d*)-(\d*)", range_header)
                if m:
                    start = int(m.group(1)) if m.group(1) else 0
                    end = int(m.group(2)) if m.group(2) else size - 1
                    end = min(end, size - 1)
                    if start <= end:
                        length = end - start + 1
                        self.send_response(HTTPStatus.PARTIAL_CONTENT)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        self.send_header("Content-Length", str(length))
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        with open(path, "rb") as f:
                            f.seek(start)
                            self.wfile.write(f.read(length))
                        return

            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/events":
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    q = HUB.subscribe()
                    try:
                        self.wfile.write(b": connected\n\n")
                        self.wfile.flush()
                        heartbeat = 0
                        while True:
                            if q:
                                msg = q.pop(0)
                                self.wfile.write(msg.encode("utf-8"))
                                self.wfile.flush()
                            else:
                                time.sleep(0.15)
                                heartbeat += 1
                                if heartbeat >= 80:
                                    heartbeat = 0
                                    self.wfile.write(b": ping\n\n")
                                    self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        HUB.unsubscribe(q)
                    return

                if path == "/api/status":
                    self._send_json(
                        {
                            "ok": True,
                            "projects_dir": str(projects_dir),
                            "ffmpeg": FFMPEG,
                            "mcp_command": f"python3 {ROOT_DIR / 'mcp_server.py'}",
                        }
                    )
                    return

                if path == "/api/projects":
                    self._send_json({"projects": list_projects(projects_dir)})
                    return

                m = re.match(r"^/api/projects/([^/]+)$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/flow/log$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    step_id = (qs.get("step_id") or [""])[0]
                    log_file = safe_resolve(projects_dir / pid, f".runs/{step_id}.log")
                    text = log_file.read_text(encoding="utf-8") if log_file.is_file() else "(No run log yet)"
                    self._send_json({"step_id": step_id, "log": text, "running": bool(RUN_STATES.get((pid, step_id), {}).get("running"))})
                    return

                m = re.match(r"^/api/projects/([^/]+)/waveform$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    rel = (qs.get("path") or [""])[0]
                    bins = int((qs.get("bins") or ["200"])[0])
                    pdir = projects_dir / pid
                    fp = safe_resolve(pdir, rel)
                    if not fp.is_file():
                        self._send_json({"error": "File not found"}, 404)
                        return
                    self._send_json(get_waveform_peaks(fp, bins=bins))
                    return

                m = re.match(r"^/media/([^/]+)/(.+)$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    rel = urllib.parse.unquote(m.group(2))
                    pdir = projects_dir / pid
                    fp = safe_resolve(pdir, rel)
                    self._serve_file(fp, allow_range=True)
                    return

                # Static web UI
                if path == "/" or path == "/index.html":
                    self._serve_file(WEB_DIR / "index.html", allow_range=False)
                    return
                rel_web = path.lstrip("/")
                target = safe_resolve(WEB_DIR, rel_web)
                if target.is_file():
                    self._serve_file(target, allow_range=False)
                    return
                self._serve_file(WEB_DIR / "index.html", allow_range=False)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/projects":
                    body = self._read_json()
                    pdir = create_project(
                        projects_dir,
                        str(body.get("id") or "").strip(),
                        str(body.get("title") or "").strip(),
                        str(body.get("aspect") or "9:16"),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pdir.name]})
                    self._send_json(load_project_resolved(projects_dir, pdir.name), 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/reorder$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    ordered_ids = body.get("ordered_ids") or []
                    reorder_scenes(projects_dir, pid, [str(x) for x in ordered_ids])
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/motion$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    update_scene_motion(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        body["motion"],
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/upload$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    scene_id = (qs.get("scene_id") or [""])[0]
                    slot = (qs.get("slot") or [""])[0]
                    raw_name = (qs.get("filename") or ["upload.bin"])[0]
                    if slot not in ALLOWED_SLOTS:
                        self._send_json({"error": f"Invalid slot: {slot}"}, 400)
                        return
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0:
                        self._send_json({"error": "Empty upload"}, 400)
                        return
                    content = self.rfile.read(length)
                    clean = sanitize_filename(raw_name)
                    rel_dest = f"assets/{scene_id}_{slot}_{clean}"
                    pdir = projects_dir / pid
                    dest = safe_resolve(pdir, rel_dest)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(content)
                    set_scene_asset(projects_dir, pid, scene_id, slot, rel_dest)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/pins/box$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pin = create_box_pin(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        str(body["slot"]),
                        body["box"],
                        str(body.get("note") or ""),
                        body.get("time_sec"),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/plan/toggle$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    idx = int(body.get("index", -1))
                    pdir = projects_dir / pid
                    yp = pdir / "project.yaml"
                    with _WRITE_LOCK:
                        manifest = read_yaml_file(yp)
                        plan = manifest.get("plan") or []
                        if 0 <= idx < len(plan) and isinstance(plan[idx], dict):
                            plan[idx]["done"] = not bool(plan[idx].get("done"))
                            manifest["plan"] = plan
                            write_yaml_atomic(yp, manifest)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/flow/run$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    res = start_flow_step(projects_dir, pid, str(body.get("step_id") or ""))
                    self._send_json(res, 202)
                    return

                m = re.match(r"^/api/projects/([^/]+)/flow/update$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    step_id = str(body.get("step_id") or "")
                    patch = body.get("patch") or {}
                    allowed = {"status", "model", "how", "title"}
                    filtered = {k: v for k, v in patch.items() if k in allowed}
                    pdir = projects_dir / pid
                    yp = pdir / "project.yaml"
                    with _WRITE_LOCK:
                        manifest = read_yaml_file(yp)
                        for step in manifest.get("flow") or []:
                            if isinstance(step, dict) and str(step.get("id")) == step_id:
                                step.update(filtered)
                                break
                        write_yaml_atomic(yp, manifest)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/layout$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pdir = projects_dir / pid
                    with _WRITE_LOCK:
                        curr = read_canvas_layout(pdir)
                        if body.get("reset"):
                            curr = {"nodes": {}, "viewport": body.get("viewport")}
                        else:
                            if isinstance(body.get("nodes"), dict):
                                curr["nodes"].update(body["nodes"])
                            if isinstance(body.get("viewport"), dict):
                                curr["viewport"] = body["viewport"]
                        write_canvas_layout(pdir, curr)
                    self._send_json({"ok": True, "layout": curr})
                    return

                m = re.match(r"^/api/projects/([^/]+)/scene/text$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    update_scene_fields(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        body.get("patch") or {},
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/scenes/new$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pdir = projects_dir / pid
                    yp = pdir / "project.yaml"
                    with _WRITE_LOCK:
                        manifest = read_yaml_file(yp)
                        scenes = manifest.setdefault("scenes", [])
                        new_id = f"scene-{len(scenes) + 1:02d}-{uuid.uuid4().hex[:4]}"
                        scenes.append(
                            {
                                "id": new_id,
                                "title": str(body.get("title") or f"Scene {len(scenes) + 1}"),
                                "status": "draft",
                                "duration_sec": float(body.get("duration_sec") or 4.0),
                                "script": str(body.get("script") or "Write your idea here..."),
                                "assets": {},
                            }
                        )
                        write_yaml_atomic(yp, manifest)
                    if isinstance(body.get("pos"), dict):
                        with _WRITE_LOCK:
                            layout = read_canvas_layout(pdir)
                            layout["nodes"][f"scene:{new_id}"] = body["pos"]
                            write_canvas_layout(pdir, layout)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"scene_id": new_id, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/pins/note$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pin = create_note_pin(
                        projects_dir,
                        pid,
                        str(body.get("note") or ""),
                        float(body.get("x") or 0),
                        float(body.get("y") or 0),
                        body.get("scene_id"),
                        body.get("slot"),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/pins/range$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pin = create_range_pin(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        str(body["slot"]),
                        float(body["start_sec"]),
                        float(body["end_sec"]),
                        str(body.get("note") or ""),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                self._send_json({"error": "Not found"}, 404)
            except FileExistsError as exc:
                self._send_json({"error": str(exc)}, 409)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                m = re.match(r"^/api/projects/([^/]+)/pins/([^/]+)$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    pin_id = urllib.parse.unquote(m.group(2))
                    body = self._read_json()
                    pin = update_pin(projects_dir, pid, pin_id, body)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)})
                    return
                self._send_json({"error": "Not found"}, 404)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                m = re.match(r"^/api/projects/([^/]+)/pins/([^/]+)$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    pin_id = urllib.parse.unquote(m.group(2))
                    delete_pin(projects_dir, pid, pin_id)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"project": load_project_resolved(projects_dir, pid)})
                    return
                self._send_json({"error": "Not found"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="slopflow local storyboard studio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4173)
    parser.add_argument("--projects", default=str(DEFAULT_PROJECTS_DIR))
    args = parser.parse_args()

    projects_dir = Path(args.projects).resolve()
    projects_dir.mkdir(parents=True, exist_ok=True)

    t = threading.Thread(target=watcher_loop, args=(projects_dir,), daemon=True)
    t.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(projects_dir))
    print(f"slopflow running at http://{args.host}:{args.port}")
    print(f"Projects directory: {projects_dir}")
    print(f"ffmpeg: {FFMPEG or 'NOT FOUND (audio slicing disabled)'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")


if __name__ == "__main__":
    main()
