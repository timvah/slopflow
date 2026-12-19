"""Media probing, waveform extraction, and feedback pin creation/editing."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from slopflow.projects import (
    _normalize_pin_scope,
    load_project_resolved,
    project_lock,
    read_feedback,
    safe_project_dir,
    safe_resolve,
    validate_identifier,
    write_feedback,
)

def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg") or (
        str(Path.home() / ".local/bin/ffmpeg")
        if (Path.home() / ".local/bin/ffmpeg").exists()
        else None
    )


FFMPEG = find_ffmpeg()


WAVEFORM_CACHE: dict[tuple[str, float, int], dict[str, Any]] = {}
MEDIA_META_CACHE: dict[tuple[str, float], dict[str, Any]] = {}

def create_note_pin(
    projects_dir: Path,
    project_id: str,
    note: str,
    x: float,
    y: float,
    scene_id: str | None = None,
    slot: str | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    pdir = safe_project_dir(projects_dir, project_id)
    pin_id = f"pin_{uuid.uuid4().hex[:8]}"
    pin = {
        "id": pin_id,
        "type": "sticky_note",
        "status": "pending",
        "scope": _normalize_pin_scope(scope),
        "scene_id": scene_id or "",
        "slot": slot or "canvas",
        "pos": {"x": round(float(x), 1), "y": round(float(y), 1)},
        "note": note.strip(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with project_lock(pdir):
        fb = read_feedback(pdir)
        fb["pins"].append(pin)
        write_feedback(pdir, fb)
    return pin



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



def create_box_pin(
    projects_dir: Path,
    project_id: str,
    scene_id: str,
    slot: str,
    box: dict[str, float],
    note: str,
    time_sec: float | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    project = load_project_resolved(projects_dir, project_id)
    scene = next((s for s in project["scenes"] if s["id"] == scene_id), None)
    if not scene:
        raise KeyError(f"Scene not found: {scene_id}")
    asset = scene["assets"].get(slot)
    if not asset or not asset["exists"]:
        raise FileNotFoundError(f"No asset file for {scene_id}.{slot}")

    pdir = safe_project_dir(projects_dir, project_id)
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
        "scope": _normalize_pin_scope(scope),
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
    with project_lock(pdir):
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
    scope: str | None = None,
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

    pdir = safe_project_dir(projects_dir, project_id)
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
        "scope": _normalize_pin_scope(scope),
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
    with project_lock(pdir):
        fb = read_feedback(pdir)
        fb["pins"].append(pin)
        write_feedback(pdir, fb)
    return pin


def delete_pin(projects_dir: Path, project_id: str, pin_id: str) -> None:
    pdir = safe_project_dir(projects_dir, project_id)
    with project_lock(pdir):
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
    pdir = safe_project_dir(projects_dir, project_id)
    with project_lock(pdir):
        fb = read_feedback(pdir)
        found = None
        for p in fb.get("pins", []):
            if p.get("id") == pin_id:
                if "note" in patch and isinstance(patch["note"], str):
                    p["note"] = patch["note"].strip()
                if "status" in patch and patch["status"] in {"pending", "resolved"}:
                    p["status"] = patch["status"]
                if "scope" in patch and patch["scope"] in {"instance", "template"}:
                    p["scope"] = patch["scope"]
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


