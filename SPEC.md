# slopflow Standard Spec (`v0.1`)

One tiny plain-text contract so humans and agents can understand, inspect, and run **any** AI/short-form video pipeline — without duplicating tool-specific schemas.

## 1. Universal Envelope (`project.yaml`)

```yaml
schema_version: 1
id: my-short
title: My Short
aspect: "9:16"          # 9:16 | 16:9 | 1:1 | 4:5
goal: One-sentence creative goal.

plan:                   # Optional live checklist (toggled in GUI or by agent)
  - text: Lock script beats
    done: true

flow:                   # Directed graph of atomic steps (auto-laid out left → right)
  - id: decompose
    kind: image         # input | text | image | audio | skill | output
    title: Cutout Layers
    model: shortforge · offline
    how: Extracts clean background plate and transparent RGBA sprites.
    status: done        # todo | working | review | done
    inputs: [source]    # Upstream step IDs (drives arrows + column depth)
    outputs:            # Optional real intermediate artifacts shown inside card
      - path: assets/layers/clean_bg.png
        label: clean_bg
        kind: image
      - path: assets/layers/merchant.png
        label: merchant
        kind: sprite    # Rendered on transparency checkerboard
    watches:            # Optional files hashed on run; edits flag card as Stale
      - assets/courtyard_storyboard.yaml
      - assets/courtyard_scene.jpg
    run: python3 {root_dir}/runners/shortforge_adapter.py decompose --project {project_dir}

scenes:                 # Ordered narrative beats (inline OR src: / script_file: refs)
  - id: beat-01
    title: Arch Hook
    duration_sec: 2.4
    script: Spoken line or caption.
    assets:
      image: assets/courtyard_scene.jpg
      overlays: assets/layers/overlays.json   # Optional SVG inspection guides
      voiceover: assets/vo.wav
      sfx: assets/synth_bed.wav
      video: assets/courtyard_short.mp4
```

## 2. Optional Visual Overlays (`overlays.json`)

Any adapter/pipeline can emit optional pixel-space inspection guides so the lightbox lets humans **see** how framing and cutouts actually work — without bloating `project.yaml`:

```json
{
  "image_size": [1024, 576],
  "polygons": [
    { "id": "merchant", "label": "merchant", "color": "#38bdf8", "points": [[238,186], ...] }
  ],
  "points": [
    { "id": "merchant_pivot", "label": "pivot", "color": "#f5b942", "x": 265, "y": 528 }
  ],
  "boxes": [
    { "id": "arch_hook_start", "label": "01 start", "color": "#a78bfa", "x": 110, "y": 0, "w": 635, "h": 450 }
  ]
}
```

## 3. Ownership, Locking & Hybrid Write Rules

- **Shared-write contract:**
  - **Agents & runners** own `project.yaml` structure, `scenes/*`, `assets/*` (except `assets/pins/`), and `.runs/*`.
  - **GUI** owns `feedback.json` (box/range/note pins) and `canvas.json` (node positions & camera viewport via `/layout`), and also performs light **shared writes** into `project.yaml` / scene files via `/reorder`, `/scene/text`, `/scenes/new`, `/plan/toggle`, and `/flow/update`.
  - **MCP (`mcp_server.py`)** exposes the same contract over stdio JSON-RPC 2.0 (`list_projects`, `get_board`, `get_feedback`, `update_board`, `attach_asset`, `resolve_feedback`, `run_step`, `notify`). `resolve_feedback` writes to `feedback.json`.
  - **Hybrid `src:` / `script_file:` routing (`/scene/text`):** updating `script` writes to `script_file` (preserving YAML frontmatter if present); all other fields write to the external `src:` YAML file if it exists, otherwise inline in `project.yaml`.
- **Locking & atomicity:**
  - Internal writers (`studio.py`, `mcp_server.py`) serialize per-project edits with `fcntl.flock` (**advisory and POSIX-only**; Windows is not currently supported) and commit files atomically via temp file + `fsync` + `os.replace`.
  - Direct agent edits bypass advisory locks; use atomic rename on write if possible.

## 4. `run:` Trust Model

- Commands in `flow[].run` are executed with `shell=False` and per-token `{project_dir}` / `{root_dir}` / `{ffmpeg}` substitution (plus rejection of `$(`, backticks, disallowed shell operators, and dangerous env vars). This prevents shell metacharacter injection, **not** arbitrary executable invocation.
- Executing a flow step (via GUI `Run` or MCP `run_step`) requires **per-project trust**, stored outside the project directory in `~/.config/slopflow/trusted.json` (or `$XDG_CONFIG_HOME/slopflow/trusted.json`, overridable via `SLOPFLOW_TRUST_FILE`).
- Trust is bound to the resolved project path **and** a SHA-256 hash of all `flow[].run` definitions. If a project is cloned to a new path or any `run:` command changes, trust is invalidated and must be re-approved.
