# slopflow Workspace — Agent Guide

slopflow is a **zero-API-key local visual studio** for storyboard & short-form production.
You (Antigravity, Codex, or Claude Code) edit plain-text project files; the browser UI hot-reloads live.

## Running
```bash
python3 studio.py
# Opens on http://127.0.0.1:4173
```

## Connecting via MCP
Add `mcp_server.py` (stdio JSON-RPC 2.0, zero external dependencies) — see `mcp.example.json`.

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

## Ownership Rule
- **Agents own:** `project.yaml` structure, scripts, prompts, `scenes/*`, and media in `assets/`.
- **GUI owns:** `feedback.json` (visual box pins, waveform range pins, crops/clips under `assets/pins/`), plus light two-way updates for drag-and-drop assets, scene reordering, and `motion.params`.
