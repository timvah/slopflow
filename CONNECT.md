# Connect Any Project to slopflow — Agent Playbook

You are connecting an external project/pipeline to **slopflow**, a lightweight local visual studio
at `<slopflow-dir>`.

Your job is to make this project's pipeline **understandable, inspectable, and runnable step-by-step**
inside slopflow — **without adding any dependency on slopflow** inside this repo.

## 1. Connect via MCP (once)
Add this server to Antigravity / Codex / Claude Code (also in `mcp.example.json`):

```json
{
  "mcpServers": {
    "slopflow": {
      "command": "python3",
      "args": ["<slopflow-dir>/mcp_server.py"]
    }
  }
}
```

Available tools:
- `list_projects()`
- `register_project(project_id, title, aspect, goal, plan, flow, scenes)` — creates a ready-to-use board in `slopflow/projects/<project_id>/`
- `get_board(project_id)`
- `update_board(project_id, scene_id, patch)`
- `attach_asset(project_id, scene_id, slot, source_path)`
- `get_feedback(project_id, include_resolved=false)` — returns pending pins + **absolute paths** to cropped PNGs & trimmed WAV clips
- `resolve_feedback(project_id, pin_id, resolution_note)`
- `run_step(project_id, step_id)` — runs a flow step's `run:` command in the background (requires per-project trust approved once in the GUI; invalidated if `run:` commands change)
- `notify(project_id, message, level)` — pops a toast in the open browser

## 2. Refactor this repo into atomic CLI steps (light touch)
If this repo runs as one giant black-box script, split its CLI into 2–4 clean, independent steps
(so you can re-run just what changed and inspect real intermediate outputs):

| Stage | Typical outputs |
|---|---|
| `ingest` / `script` | `.md` / `.json` beats, prompts, transcript |
| `decompose` / `visuals` | `clean_bg.png`, transparent RGBA sprites (`kind: sprite`), frames, optional `overlays.json` |
| `audio` | `vo.wav`, `sfx.wav`, or `synth_bed.wav` |
| `render` | final `.mp4` / `.webm` |

Rules:
- Keep outputs as normal files on disk (prefer absolute `--out` / `--out-dir` flags pointing into the slopflow project's `assets/` folder).
- Optional **X-ray guides**: emit `overlays.json` (`image_size`, `polygons`, `points`, `boxes`) — see `SPEC.md` — so slopflow renders toggleable SVG guides directly over source frames.
- Never hide useful intermediate PNGs/WAVs inside throwaway temp/cache folders if a human might want to inspect them.

## 3. Register the board in slopflow
Call `register_project(...)` with:
- `project_id`: short kebab-case slug (e.g. `my-video-project`)
- `aspect`: `"9:16"` | `"16:9"` | `"1:1"` | `"4:5"`
- `goal`: 1 plain-English sentence
- `plan`: 3–6 `{ "text": "...", "done": bool }` checklist items
- `flow`: array of atomic step objects:
  - `id`, `kind` (`input` | `text` | `image` | `audio` | `skill` | `output`), `title`, `model`, `how` (1 plain-English sentence), `status` (`todo` | `working` | `review` | `done`), `inputs` (`[upstream_ids]`)
  - `outputs`: real files (`[{ "path": "assets/layers/sprite.png", "label": "sprite", "kind": "sprite" }]`)
  - `watches`: files whose changes should automatically flag the card **`Stale`**
  - `run`: exact shell command using `{project_dir}`, `{root_dir}`, `{ffmpeg}`
- `scenes`: ordered beats with `id`, `title`, `duration_sec`, `script`, and `assets` (`image`, `overlays`, `voiceover`, `sfx`, `video`)

## 4. Verify & loop with the user
1. Attach existing outputs with `attach_asset(...)` or trigger one step with `run_step(project_id, step_id)`.
2. Call `notify(project_id, "Connected <project_id> to slopflow", "success")`.
3. When the user drops box pins, waveform clip pins, or sticky notes on the canvas, call `get_feedback(project_id)`, inspect the **cropped PNGs / trimmed WAVs**, fix only the affected stage, re-run only stale steps, and mark pins resolved via `resolve_feedback(...)`.

See full schema details in `<slopflow-dir>/SPEC.md`.
