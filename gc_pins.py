#!/usr/bin/env python3
"""
Standalone, opt-in pin cleanup helper for slopflow projects.

Keeps pin lifecycle out of the studio hot path. Dry-run by default:

  python3 gc_pins.py projects/midnight-alley          # report only
  python3 gc_pins.py projects/midnight-alley --apply  # delete orphans

What it checks:
  1. Orphaned files under assets/pins/ not referenced by any pin in feedback.json.
  2. Pins referencing a scene_id that no longer exists in the resolved project.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))

import studio  # noqa: E402

PIN_FILE_KEYS = ("crop_path", "context_path", "clip_path")


def find_pin_orphans(project_dir: Path) -> tuple[list[Path], list[dict]]:
    pdir = project_dir.resolve()
    if not (pdir / "project.yaml").is_file():
        raise FileNotFoundError(f"Missing project.yaml in {pdir}")

    proj = studio.load_project_resolved(pdir, pdir.name)
    valid_scene_ids = {str(s.get("id")) for s in proj.get("scenes") or [] if s.get("id") is not None}

    fb = studio.read_feedback(pdir)
    pins = fb.get("pins") or []

    # Collect every file under assets/pins/ referenced by a surviving pin
    referenced: set[Path] = set()
    stale_pins: list[dict] = []
    for p in pins:
        sid = p.get("scene_id")
        if sid is not None and str(sid) not in valid_scene_ids:
            stale_pins.append(p)
            continue
        for key in PIN_FILE_KEYS:
            rel = p.get(key)
            if isinstance(rel, str):
                try:
                    referenced.add(studio.safe_resolve(pdir, rel))
                except ValueError:
                    continue

    orphan_files: list[Path] = []
    pins_dir = pdir / "assets" / "pins"
    if pins_dir.is_dir():
        for fp in sorted(pins_dir.iterdir()):
            if fp.is_file() and fp.resolve() not in referenced:
                orphan_files.append(fp)

    return orphan_files, stale_pins


def main() -> None:
    parser = argparse.ArgumentParser(description="Find or remove orphaned slopflow pin files and stale pins.")
    parser.add_argument("project_dir", help="Path to a slopflow project folder containing project.yaml")
    parser.add_argument("--apply", action="store_true", help="Actually delete orphaned files and stale pins")
    args = parser.parse_args()

    pdir = Path(args.project_dir).expanduser().resolve()
    orphan_files, stale_pins = find_pin_orphans(pdir)

    print(f"Project: {pdir}")
    print(f"Orphaned files in assets/pins/: {len(orphan_files)}")
    for fp in orphan_files:
        print(f"  - {fp.relative_to(pdir)}")
    print(f"Pins referencing deleted scenes: {len(stale_pins)}")
    for p in stale_pins:
        print(f"  - {p.get('id')} (scene_id={p.get('scene_id')!r})")

    if not args.apply:
        if orphan_files or stale_pins:
            print("\nDry run only. Re-run with --apply to clean up.")
        return

    with studio.project_lock(pdir):
        if stale_pins:
            stale_ids = {p.get("id") for p in stale_pins}
            fb = studio.read_feedback(pdir)
            fb["pins"] = [p for p in fb.get("pins") or [] if p.get("id") not in stale_ids]
            studio.write_feedback(pdir, fb)
        for fp in orphan_files:
            fp.unlink(missing_ok=True)
    print("\nCleanup complete.")


if __name__ == "__main__":
    main()
