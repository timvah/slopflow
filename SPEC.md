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

## 3. Ownership & Feedback (`feedback.json`)

- **Agents & runners** own `project.yaml`, `scenes/*`, `assets/*` (except `assets/pins/`), and `.runs/*`.
- **GUI** owns `feedback.json` (box pins with cropped PNGs, waveform range pins with trimmed WAVs, sticky notes) and `canvas.json` (dragged node positions & camera viewport).
- **MCP (`mcp_server.py`)** exposes the exact same contract over stdio JSON-RPC 2.0: `list_projects`, `get_board`, `get_feedback`, `update_board`, `attach_asset`, `resolve_feedback`, `run_step`, `notify`.
