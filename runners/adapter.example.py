#!/usr/bin/env python3
"""
EXAMPLE ADAPTER — Reference template showing how to bridge an external Python
video pipeline into slopflow with atomic steps + overlays.json.

Not required by slopflow itself. Copy and adapt this pattern inside your own
external repo (see CONNECT.md) instead of putting repo-specific adapters here.

Demonstrates 3 atomic, inspectable subcommands:
  - decompose : exports clean_bg.png, transparent RGBA sprites, and overlays.json
  - audio     : synthesizes/prepares synth_bed.wav
  - render    : renders final 9:16 MP4 using the external pipeline's renderer

Example usage (with your external repo's Python env):
  PYTHONPATH=/path/to/external-repo/src \\
    /path/to/python adapter.example.py \\
    decompose --project projects/my-project
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PIL import Image

from shortforge.audio_engine import synthesize_eastern_bed
from shortforge.image_engine import ImageEngine
from shortforge.motion_engine import MotionRenderer
from shortforge.schema import Storyboard


def load_sb(project_dir: Path, storyboard_rel: str) -> tuple[Storyboard, Path]:
    sb_path = (project_dir / storyboard_rel).resolve()
    return Storyboard.from_yaml(sb_path), sb_path.parent


def build_overlays(sb: Storyboard, source_img_path: Path) -> dict:
    with Image.open(source_img_path) as im:
        img_w, img_h = im.size

    # ShortForge coordinates live in crop_box space if crop_box is set
    cb = sb.scene.crop_box
    ox, oy = (int(cb[0]), int(cb[1])) if cb else (0, 0)

    polygons = []
    points = []
    for c in sb.scene.characters:
        if c.polygon:
            polygons.append(
                {
                    "id": c.id,
                    "label": c.id,
                    "color": "#38bdf8" if c.id == "merchant" else "#34d399",
                    "points": [[int(x) + ox, int(y) + oy] for x, y in c.polygon],
                }
            )
        points.append(
            {
                "id": f"{c.id}_pivot",
                "label": f"{c.id} pivot",
                "color": "#f5b942",
                "x": round(float(c.pivot_xy[0]) + ox, 1),
                "y": round(float(c.pivot_xy[1]) + oy, 1),
            }
        )
        for sp in c.sub_parts:
            if sp.polygon:
                polygons.append(
                    {
                        "id": f"{c.id}.{sp.id}",
                        "label": sp.id,
                        "color": "#f472b6",
                        "points": [[int(x) + ox, int(y) + oy] for x, y in sp.polygon],
                    }
                )
            points.append(
                {
                    "id": f"{c.id}.{sp.id}_pivot",
                    "label": sp.id,
                    "color": "#f472b6",
                    "x": round(float(sp.pivot_xy[0]) + ox, 1),
                    "y": round(float(sp.pivot_xy[1]) + oy, 1),
                }
            )

    # Approximate 9:16 vertical camera crop boxes in source image coordinates
    boxes = []
    cam_colors = ["#a78bfa", "#60a5fa", "#fbbf24", "#fb7185"]
    aspect = sb.render.width / max(1, sb.render.height)
    for idx, beat in enumerate(sb.beats):
        col = cam_colors[idx % len(cam_colors)]
        cam = beat.camera
        for phase, cx, cy, ch in [
            ("start", cam.cx_start, cam.cy_start, cam.crop_h_start),
            ("end", cam.cx_end, cam.cy_end, cam.crop_h_end),
        ]:
            cw = ch * aspect
            boxes.append(
                {
                    "id": f"{beat.id}_{phase}",
                    "label": f"{idx + 1:02d} {beat.id} ({phase})",
                    "color": col,
                    "x": round(cx - cw / 2 + ox, 1),
                    "y": round(cy - ch / 2 + oy, 1),
                    "w": round(cw, 1),
                    "h": round(ch, 1),
                    "dashed": phase == "end",
                }
            )

    return {
        "image_size": [img_w, img_h],
        "polygons": polygons,
        "points": points,
        "boxes": boxes,
    }


def cmd_decompose(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    sb, base_dir = load_sb(pdir, args.storyboard)
    if args.provider:
        sb.image_backend.provider = args.provider  # type: ignore[assignment]

    layers_dir = pdir / "assets" / "layers"
    layers_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = pdir / ".runs" / "sf_img_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    engine = ImageEngine(sb.image_backend, cache_dir=cache_dir)
    clean_bg, char_sprites, sub_sprites = engine.decompose_scene(sb.scene, base_dir)

    clean_bg.save(layers_dir / "clean_bg.png", format="PNG")
    print(f"Saved clean plate -> {layers_dir / 'clean_bg.png'}")

    for cid, sp in char_sprites.items():
        img = sp[0] if isinstance(sp, tuple) else sp
        if hasattr(img, "save"):
            out = layers_dir / f"{cid}.png"
            img.save(out, format="PNG")
            print(f"Saved sprite      -> {out}")

    for key, sp in sub_sprites.items():
        img = sp[0] if isinstance(sp, tuple) else sp
        safe = str(key).replace("/", "_").replace(":", "_").replace(".", "_")
        if hasattr(img, "save"):
            out = layers_dir / f"{safe}.png"
            img.save(out, format="PNG")
            print(f"Saved sub-part    -> {out}")

    src_img_path = base_dir / sb.scene.source_image
    overlays = build_overlays(sb, src_img_path)
    ov_path = layers_dir / "overlays.json"
    ov_path.write_text(json.dumps(overlays, indent=2) + "\n", encoding="utf-8")
    print(
        f"Saved overlays    -> {ov_path} "
        f"({len(overlays['polygons'])} polygons, {len(overlays['points'])} pivots, {len(overlays['boxes'])} camera boxes)"
    )


def cmd_audio(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    sb, _ = load_sb(pdir, args.storyboard)
    total_dur = sum(b.duration for b in sb.beats)
    transitions: list[float] = []
    acc = 0.0
    for b in sb.beats[:-1]:
        acc += b.duration
        transitions.append(max(0.05, acc - 0.05))
    reveal_t = transitions[-1] if sb.beats[-1].shot_type == "split_panel" and transitions else None
    out = pdir / "assets" / "synth_bed.wav"
    out.parent.mkdir(parents=True, exist_ok=True)
    synthesize_eastern_bed(out, duration=total_dur, transition_times=transitions, reveal_time=reveal_t)
    print(f"Saved audio bed   -> {out} ({total_dur:.1f}s)")


def cmd_render(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    sb, base_dir = load_sb(pdir, args.storyboard)
    if args.provider:
        sb.image_backend.provider = args.provider  # type: ignore[assignment]
    if args.fps:
        sb.render.fps = args.fps

    cache_dir = pdir / ".runs" / "sf_img_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    engine = ImageEngine(sb.image_backend, cache_dir=cache_dir)
    clean_bg, char_sprites, sub_sprites = engine.decompose_scene(sb.scene, base_dir)
    char_specs = {c.id: c for c in sb.scene.characters}

    audio_wav = pdir / "assets" / "synth_bed.wav"
    out_mp4 = pdir / args.out
    renderer = MotionRenderer(
        storyboard=sb,
        base_bg=clean_bg,
        char_sprites=char_sprites,
        sub_sprites=sub_sprites,
        char_specs=char_specs,
        beat_bgs={},
    )
    out_path = renderer.render(out_mp4, audio_wav=audio_wav if audio_wav.exists() else None)
    print(f"Rendered Short    -> {out_path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Atomic ShortForge adapter for slopflow")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name in ("decompose", "audio", "render"):
        sp = sub.add_parser(name)
        sp.add_argument("--project", required=True)
        sp.add_argument("--storyboard", default="assets/courtyard_storyboard.yaml")
        sp.add_argument("--provider", choices=["offline", "gemini", "hf_flux"], default=None)
        if name == "render":
            sp.add_argument("--fps", type=int, default=15)
            sp.add_argument("--out", default="assets/courtyard_short.mp4")

    args = ap.parse_args()
    if args.cmd == "decompose":
        cmd_decompose(args)
    elif args.cmd == "audio":
        cmd_audio(args)
    else:
        cmd_render(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
