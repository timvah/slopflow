#!/usr/bin/env python3
"""
Zero-dependency stdio MCP server for slopflow.

Register in Antigravity / Claude Code / Codex:
  command: python3
  args: ["/abs/path/to/mcp_server.py"]

Tools exposed:
  - list_projects
  - get_board
  - get_feedback
  - update_board
  - attach_asset
  - resolve_feedback
  - notify
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

# Reuse studio helpers
ROOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))

import studio  # noqa: E402

PROJECTS_DIR = Path(studio.DEFAULT_PROJECTS_DIR)

TOOLS = [
    {
        "name": "list_projects",
        "description": "List all slopflow storyboard projects in the workspace.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "register_project",
        "description": "Create or overwrite a slopflow board in projects/<project_id>/ with goal, plan, atomic flow steps, and scenes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "aspect": {"type": "string", "default": "9:16"},
                "goal": {"type": "string", "default": ""},
                "plan": {"type": "array", "items": {"type": "object"}, "default": []},
                "flow": {"type": "array", "items": {"type": "object"}, "default": []},
                "scenes": {"type": "array", "items": {"type": "object"}, "default": []},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["project_id", "title"],
        },
    },
    {
        "name": "get_board",
        "description": "Get the resolved storyboard project (scenes, inline/ref sources, assets, motion metadata, and pin counts).",
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
            "required": ["project_id"],
        },
    },
    {
        "name": "get_feedback",
        "description": "Read user visual pins (image/video crops + audio trimmed clips + notes) from feedback.json.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "include_resolved": {"type": "boolean", "default": False},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "update_board",
        "description": "Patch fields of a scene (title, status, duration_sec, script, notes, prompt, motion) or add a new scene if it does not exist.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "scene_id": {"type": "string"},
                "patch": {"type": "object"},
            },
            "required": ["project_id", "scene_id", "patch"],
        },
    },
    {
        "name": "attach_asset",
        "description": "Copy a local image, voiceover, sfx, or video file into the project assets/ folder and wire it into a scene slot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "scene_id": {"type": "string"},
                "slot": {"type": "string", "enum": ["image", "voiceover", "sfx", "video"]},
                "source_path": {"type": "string", "description": "Absolute path to the media file to attach."},
            },
            "required": ["project_id", "scene_id", "slot", "source_path"],
        },
    },
    {
        "name": "resolve_feedback",
        "description": "Mark a pin as resolved with an optional short resolution note.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "pin_id": {"type": "string"},
                "resolution_note": {"type": "string"},
            },
            "required": ["project_id", "pin_id"],
        },
    },
    {
        "name": "notify",
        "description": "Pop a live toast notification in the open slopflow browser UI.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "message": {"type": "string"},
                "level": {"type": "string", "enum": ["info", "success", "warn"], "default": "info"},
            },
            "required": ["message"],
        },
    },
    {
        "name": "run_step",
        "description": "Execute a flow step's `run:` command (from project.yaml) in the background and save output to .runs/<step_id>.log.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "step_id": {"type": "string"},
            },
            "required": ["project_id", "step_id"],
        },
    },
]


def _update_board(project_id: str, scene_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    allowed = {"title", "status", "duration_sec", "script", "notes", "prompt", "motion", "script_file"}
    filtered = {k: v for k, v in patch.items() if k in allowed}
    pdir = PROJECTS_DIR / project_id
    yp = pdir / "project.yaml"
    manifest = studio.read_yaml_file(yp)
    try:
        idx, entry, ref_path = studio._find_scene_entry(manifest, pdir, scene_id)
        if ref_path and ref_path.exists():
            rdata = studio.read_yaml_file(ref_path)
            rdata.update(filtered)
            studio.write_yaml_atomic(ref_path, rdata)
        else:
            entry.update(filtered)
            manifest["scenes"][idx] = entry
            studio.write_yaml_atomic(yp, manifest)
        action = "updated"
    except KeyError:
        new_scene = {"id": scene_id, "title": scene_id, "status": "draft", "assets": {}, **filtered}
        manifest.setdefault("scenes", []).append(new_scene)
        studio.write_yaml_atomic(yp, manifest)
        action = "created"
    return {"ok": True, "action": action, "scene_id": scene_id, "updated_fields": sorted(filtered.keys())}


def _handle_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "list_projects":
        return {"projects": studio.list_projects(PROJECTS_DIR)}

    if name == "register_project":
        pid = str(args["project_id"]).strip()
        if not studio.PROJECT_ID_RE.match(pid):
            raise ValueError("project_id must match [a-zA-Z0-9][a-zA-Z0-9_-]*")
        pdir = PROJECTS_DIR / pid
        overwrite = bool(args.get("overwrite", False))
        if pdir.exists() and not overwrite:
            raise FileExistsError(f"Project '{pid}' already exists (pass overwrite=true to replace)")
        (pdir / "assets" / "pins").mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema_version": 1,
            "id": pid,
            "title": str(args["title"]).strip() or pid,
            "aspect": str(args.get("aspect") or "9:16"),
            "goal": str(args.get("goal") or ""),
            "plan": args.get("plan") if isinstance(args.get("plan"), list) else [],
            "flow": args.get("flow") if isinstance(args.get("flow"), list) else [],
            "scenes": args.get("scenes") if isinstance(args.get("scenes"), list) else [],
        }
        studio.write_yaml_atomic(pdir / "project.yaml", manifest)
        if not (pdir / "feedback.json").exists():
            studio.write_feedback(pdir, {"project_id": pid, "pins": []})
        (pdir / "AGENTS.md").write_text(studio.project_agents_md(pid), encoding="utf-8")
        return {
            "ok": True,
            "project_id": pid,
            "project_dir": str(pdir.resolve()),
            "assets_dir": str((pdir / "assets").resolve()),
        }

    if name == "get_board":
        proj = studio.load_project_resolved(PROJECTS_DIR, args["project_id"])
        # Keep response compact (omit raw full YAML source blobs)
        proj.pop("sources", None)
        return proj

    if name == "get_feedback":
        pid = args["project_id"]
        include_resolved = bool(args.get("include_resolved", False))
        pdir = PROJECTS_DIR / pid
        fb = studio.read_feedback(pdir)
        pins = fb.get("pins", [])
        if not include_resolved:
            pins = [p for p in pins if p.get("status", "pending") == "pending"]
        # Attach absolute paths so multimodal agents can open crops/clips directly
        for p in pins:
            for k in ("crop_path", "context_path", "clip_path", "asset_path"):
                rel = p.get(k)
                if isinstance(rel, str):
                    p[f"abs_{k}"] = str((pdir / rel).resolve())
        return {"project_id": pid, "pending_count": len(pins), "pins": pins}

    if name == "update_board":
        return _update_board(args["project_id"], args["scene_id"], args.get("patch") or {})

    if name == "attach_asset":
        pid = args["project_id"]
        sid = args["scene_id"]
        slot = args["slot"]
        src = Path(args["source_path"]).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Source file not found: {src}")
        clean = studio.sanitize_filename(src.name)
        rel_dest = f"assets/{sid}_{slot}_{clean}"
        dest = studio.safe_resolve(PROJECTS_DIR / pid, rel_dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        studio.set_scene_asset(PROJECTS_DIR, pid, sid, slot, rel_dest)
        return {"ok": True, "project_id": pid, "scene_id": sid, "slot": slot, "asset_path": rel_dest}

    if name == "resolve_feedback":
        pid = args["project_id"]
        pin_id = args["pin_id"]
        pdir = PROJECTS_DIR / pid
        with studio._WRITE_LOCK:
            fb = studio.read_feedback(pdir)
            found = None
            for p in fb.get("pins", []):
                if p.get("id") == pin_id:
                    p["status"] = "resolved"
                    if args.get("resolution_note"):
                        p["resolution_note"] = str(args["resolution_note"]).strip()
                    p["resolved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    found = p
                    break
            if not found:
                raise KeyError(f"Pin not found: {pin_id}")
            studio.write_feedback(pdir, fb)
        return {"ok": True, "pin": found}

    if name == "run_step":
        return studio.start_flow_step(PROJECTS_DIR, args["project_id"], args["step_id"])

    if name == "notify":
        notify_path = PROJECTS_DIR / studio.NOTIFY_FILE
        notify_path.write_text(
            json.dumps(
                {
                    "project_id": args.get("project_id"),
                    "message": str(args["message"]),
                    "level": str(args.get("level") or "info"),
                    "ts": time.time(),
                }
            ),
            encoding="utf-8",
        )
        return {"ok": True}

    raise ValueError(f"Unknown tool: {name}")


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "slopflow-mcp", "version": "0.1.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            try:
                out = _handle_tool(params["name"], params.get("arguments") or {})
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(out, indent=2, ensure_ascii=False)}],
                        },
                    }
                )
            except Exception as exc:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": f"Error: {exc}"}],
                        },
                    }
                )
        elif req_id is not None:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
