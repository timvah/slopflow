# slopflow Workspace — Agent Guide

slopflow is a **zero-API-key local visual studio** for storyboard & short-form production.
You (Antigravity, Codex, or Claude Code) edit plain-text project files; the browser UI hot-reloads live.

## Running
```bash
# Single isolated project on its own free port (recommended)
python3 studio.py --project ./projects/midnight-alley

# Workspace mode (all projects under ./projects on 4173, or --port 0)
python3 studio.py
```

## Connecting via MCP
Add `mcp_server.py` (stdio JSON-RPC 2.0; imports `studio.py`, so it requires `PyYAML`, `Pillow`, and `numpy`) — see `mcp.example.json`.

Tools:
- `list_projects()`
- `get_board(project_id)`
- `get_feedback(project_id, include_resolved=false)` — returns pending pins with **absolute paths** to cropped PNGs & trimmed WAV clips
- `update_board(project_id, scene_id, patch)` — updates or adds a scene cleanly
- `attach_asset(project_id, scene_id, slot, source_path)` — copies media into `assets/` and wires `project.yaml`
- `resolve_feedback(project_id, pin_id, resolution_note)`
- `notify(project_id, message, level)` — pops a live toast in the open browser

## Hybrid `project.yaml` Format
- **Short-form:** define scenes inline right in `project.yaml`.
- **Long-form:** point scenes to external files via `src: scenes/act2.yaml` or scripts via `script_file: scenes/01.md`.
- Both resolve to the exact same schema inside the GUI and MCP server.

## Ownership & Trust Rules
- **Agents own:** `project.yaml` structure, scripts, prompts, `scenes/*`, and media in `assets/`.
- **GUI owns:** `feedback.json` (visual box pins, waveform range pins, crops/clips under `assets/pins/`) and `canvas.json` (`/layout`).
- **Shared-write paths:** GUI also edits `project.yaml`/scene files via `/reorder`, `/scene/text`, `/scenes/new`, `/plan/toggle`, and `/flow/update`; MCP `resolve_feedback` writes `feedback.json`. See `SPEC.md` for hybrid `src:`/`script_file:` write routing and advisory file locking (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows).
- **`run:` trust gate:** flow step execution (`Run` / MCP `run_step`) requires per-project trust stored in `~/.config/slopflow/trusted.json` (invalidated whenever `run:` commands change).
