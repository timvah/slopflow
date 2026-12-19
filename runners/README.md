# slopflow Runners

Replace bloated node graphs with **tiny, readable, single-purpose scripts**.
Any `flow:` step in `project.yaml` can declare a `run:` command:

```yaml
- id: motion
  kind: skill
  title: Motion Skill
  model: ffmpeg · ken-burns
  run: python3 {root_dir}/runners/motion.py --project {project_dir} --zoom 1.12
```

Template variables replaced automatically when running from the UI or MCP:
- `{project_dir}` — absolute path to the active project folder
- `{root_dir}` — absolute path to this slopflow workspace
- `{ffmpeg}` — path to the detected `ffmpeg` binary

Drop your own scripts here (e.g. `text.py` for Ollama, `voice.py` for local TTS, `image.py` for `diffusers` or a single cloud GPU API).
Click **`▶ Run`** on a card (or call MCP `run_step(project_id, step_id)`) — logs save to `projects/<id>/.runs/<step_id>.log`.

Included examples (optional):
- `motion.py` — minimal zero-API `ffmpeg` Ken Burns + audio stitcher
- `adapter.example.py` — reference template showing how an external Python pipeline exposes atomic `decompose` / `audio` / `render` steps + `overlays.json`
