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
- `Makefile.example` — GNU Make wrapper (`run: make render`)
- `justfile.example` — `just` recipe wrapper (`run: just render`)
- `dvc.example.yaml` — DVC pipeline wrapper (`run: dvc repro render`)

## Execution Options (pick any, no lock-in)

`slopflow` stays zero-dependency Python and **does not force a build tool**. Any `flow:` step can either run a plain command, delegate to `make` / `just` / `dvc`, or omit `run:` completely (watch-only review mode):

| Option | `run:` in `project.yaml` | Cost / Footprint | Staleness Check | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **Plain script** | `python3 {root_dir}/runners/adapter.example.py render --project {project_dir}` | Free / 0 MB | None (`slopflow` checks `watches:` `size:mtime`) | Simple shorts, single-step demos |
| **Make** | `make render` | Free / preinstalled (Linux/macOS) | File timestamps (`mtime`) | Fast local DAGs with zero extra installs |
| **just** | `just render` | Free / ~4 MB binary | None (command runner only) | Clean, readable, cross-platform commands |
| **DVC** | `dvc repro render` | Free / ~40 MB+ Python pkg | **Content hashes** (skips unchanged stages) | Multi-step media/AI pipelines & big-file versioning |
| **External / watch-only** | *(omit `run:`)* | Free / 0 MB | External tool handles builds; `slopflow` watches files | When an agent runs `make`/`dvc` from its own terminal |

> Whichever tool runs the build, `slopflow`'s core value is the **review & feedback loop** (inspect outputs, pin image boxes or audio ranges, send crops/clips to agents via MCP).

## How to Actually Compare Them

Don't pick based on vibes — run the same 3-step project (`decompose` → `audio` → `render`) through each option and score these 5 checks:

1. **Setup friction:** How long does it take to install & run on a fresh machine (including Windows/macOS/Linux)?
2. **No-op re-run:** Run the pipeline twice without touching any files. Does it skip all 3 steps cleanly (and how fast)?
3. **Single-input edit:** Touch or modify *only* `script.md` (no image change). Does it re-run `audio` + `render` while skipping `decompose`?
4. **False-positive test (`touch` without content change):** Run `touch assets/source_scene.jpg`.
   - `make` will re-run `decompose` (`mtime` changed).
   - `dvc` will **skip** `decompose` (content hash unchanged).
5. **Agent ergonomics:** Ask an agent to read the config file (`Makefile`, `justfile`, `dvc.yaml`, or `project.yaml`) and add a 4th step (e.g., `qa`). Compare how reliably it edits the file without syntax errors (tabs in `Makefile`, YAML structure in `dvc.yaml`).
