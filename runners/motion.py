#!/usr/bin/env python3
"""
Hackable slopflow motion runner (zero AI keys — pure ffmpeg).

Stitches scenes from project.yaml into a single playable MP4 with gentle
Ken Burns zoom-in motion and mixed voiceover + ambience audio.

Usage:
  python3 runners/motion.py --project projects/midnight-alley [--zoom 1.10] [--out assets/final_reel.mp4]
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml


def find_ffmpeg() -> str:
    ff = shutil.which("ffmpeg")
    if ff:
        return ff
    local = Path.home() / ".local/bin/ffmpeg"
    if local.exists():
        return str(local)
    raise RuntimeError("ffmpeg not found in PATH or ~/.local/bin/ffmpeg")


def read_yaml(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def write_yaml(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100), encoding="utf-8")
    tmp.replace(path)


def aspect_dims(aspect: str) -> tuple[int, int]:
    return {
        "9:16": (540, 960),
        "16:9": (960, 540),
        "1:1": (720, 720),
        "4:5": (576, 720),
    }.get(aspect, (540, 960))


def render_scene_clip(
    ffmpeg: str,
    pdir: Path,
    scene: dict[str, Any],
    w: int,
    h: int,
    zoom: float,
    out_mp4: Path,
) -> bool:
    assets = scene.get("assets") or {}
    img_rel = assets.get("image")
    if not img_rel:
        return False
    img_path = pdir / img_rel
    if not img_path.exists():
        return False

    dur = max(1.5, float(scene.get("duration_sec") or 4.0))
    fps = 30
    frames = int(round(dur * fps))
    step = max(0.0002, (zoom - 1.0) / max(1, frames))

    vo_rel = assets.get("voiceover")
    sfx_rel = assets.get("sfx")
    vo_path = (pdir / vo_rel) if vo_rel and (pdir / vo_rel).exists() else None
    sfx_path = (pdir / sfx_rel) if sfx_rel and (pdir / sfx_rel).exists() else None

    # Allow per-scene zoom override from motion.params.zoom
    sc_motion = scene.get("motion") or {}
    sc_params = sc_motion.get("params") or {}
    if isinstance(sc_params.get("zoom"), (int, float)):
        zoom = float(sc_params["zoom"])
        step = max(0.0002, (zoom - 1.0) / max(1, frames))

    vf = (
        f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,"
        f"crop={w * 2}:{h * 2},"
        f"zoompan=z='min(zoom+{step:.6f},{zoom:.3f})':d={frames}:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps},"
        f"fade=t=in:st=0:d=0.25,fade=t=out:st={max(0.2, dur - 0.25):.2f}:d=0.25"
    )

    cmd = [ffmpeg, "-y", "-v", "error", "-loop", "1", "-i", str(img_path)]
    if vo_path and sfx_path:
        cmd += ["-i", str(vo_path), "-i", str(sfx_path)]
        fc = (
            f"[0:v]{vf}[v];"
            f"[1:a]apad=whole_dur={dur:.2f},volume=1.0[a1];"
            f"[2:a]apad=whole_dur={dur:.2f},volume=0.45[a2];"
            f"[a1][a2]amix=inputs=2:duration=first:normalize=0[a]"
        )
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]"]
    elif vo_path or sfx_path:
        ap = vo_path or sfx_path
        vol = "1.0" if vo_path else "0.55"
        cmd += ["-i", str(ap)]
        fc = f"[0:v]{vf}[v];[1:a]apad=whole_dur={dur:.2f},volume={vol}[a]"
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=24000"]
        fc = f"[0:v]{vf}[v]"
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "1:a"]

    cmd += [
        "-t", f"{dur:.2f}",
        "-r", str(fps),
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "24000", "-ac", "1", "-b:a", "128k",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True)
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="Render slopflow scenes into a stitched MP4")
    ap.add_argument("--project", required=True, help="Path to project folder")
    ap.add_argument("--zoom", type=float, default=1.10, help="Default Ken Burns zoom factor")
    ap.add_argument("--out", default="assets/final_reel.mp4", help="Output MP4 path relative to project")
    args = ap.parse_args()

    pdir = Path(args.project).resolve()
    yp = pdir / "project.yaml"
    manifest = read_yaml(yp)
    ffmpeg = find_ffmpeg()
    w, h = aspect_dims(str(manifest.get("aspect") or "9:16"))

    raw_scenes = manifest.get("scenes") or []
    resolved_scenes: list[dict[str, Any]] = []
    for entry in raw_scenes:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("src"), str):
            sp = pdir / entry["src"]
            sc = read_yaml(sp) if sp.exists() else {}
            sc = {**sc, **{k: v for k, v in entry.items() if k != "src"}}
        else:
            sc = entry
        resolved_scenes.append(sc)

    out_path = pdir / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)

    print(f"Rendering {len(resolved_scenes)} scene(s) at {w}x{h} (zoom={args.zoom})...")
    with tempfile.TemporaryDirectory() as tmpdir:
        clips: list[Path] = []
        for idx, sc in enumerate(resolved_scenes):
            clip = Path(tmpdir) / f"seg_{idx:02d}.mp4"
            if render_scene_clip(ffmpeg, pdir, sc, w, h, args.zoom, clip):
                print(f"  ✓ {sc.get('id', f'scene-{idx+1}')} ({sc.get('duration_sec', 4.0)}s)")
                clips.append(clip)
            else:
                print(f"  - skipped {sc.get('id', f'scene-{idx+1}')} (no image)")

        if not clips:
            print("No scenes with images to render.", file=sys.stderr)
            sys.exit(1)

        if len(clips) == 1:
            shutil.copy2(clips[0], out_path)
        else:
            concat_file = Path(tmpdir) / "list.txt"
            concat_file.write_text("\n".join(f"file '{c}'" for c in clips) + "\n", encoding="utf-8")
            subprocess.run(
                [
                    ffmpeg, "-y", "-v", "error",
                    "-f", "concat", "-safe", "0", "-i", str(concat_file),
                    "-c", "copy", "-movflags", "+faststart",
                    str(out_path),
                ],
                check=True,
            )

    # Wire the rendered final video onto the first scene slot so the Flow Final card shows it live
    if raw_scenes and isinstance(raw_scenes[0], dict) and not raw_scenes[0].get("src"):
        raw_scenes[0].setdefault("assets", {})["video"] = args.out
        write_yaml(yp, manifest)

    print(f"Done → {out_path} ({out_path.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
