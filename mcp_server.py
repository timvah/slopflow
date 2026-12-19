#!/usr/bin/env python3
"""
Stdio MCP server for slopflow (stdlib JSON-RPC; imports studio.py -> PyYAML, Pillow, numpy).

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
import os
import shutil
import sys
import tempfile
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


def _allowed_asset_roots() -> list[Path]:
    roots = [ROOT_DIR.resolve(), PROJECTS_DIR.resolve()]
    extra = os.environ.get("SLOPFLOW_ALLOW_ASSET_DIRS", "").strip()
    if extra:
        for raw in extra.split(os.pathsep):
            raw = raw.strip()
            if raw:
                roots.append(Path(raw).expanduser().resolve())
    return roots


def _validate_asset_source(raw_path: str) -> Path:
    src = Path(raw_path).expanduser().resolve(strict=True)
    if not src.is_file():
        raise FileNotFoundError(f"Source file not found or not a regular file: {src}")
    if any(part.lower() in studio.FORBIDDEN_ASSET_DIR_PARTS for part in src.parts):
        raise PermissionError(f"Access denied to protected directory in source_path: {src}")
    allowed_roots = _allowed_asset_roots()
    if not any(src == root or root in src.parents for root in allowed_roots):
        raise PermissionError(
            "source_path is outside allowed roots "
            "(workspace/projects, or set SLOPFLOW_ALLOW_ASSET_DIRS)"
        )
    ext = src.suffix.lower()
    if ext not in studio.ALLOWED_MEDIA_EXTENSIONS:
        raise ValueError(f"Disallowed media file extension: {ext or '(none)'}")
    size = src.stat().st_size
    if size <= 0 or size > studio.MAX_UPLOAD_BYTES:
        raise ValueError(f"Source file size out of allowed range (1..{studio.MAX_UPLOAD_BYTES} bytes)")
    return src


def _copy_file_atomic(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as dst_f, open(src, "rb") as src_f:
            shutil.copyfileobj(src_f, dst_f)
            dst_f.flush()
            os.fsync(dst_f.fileno())
        os.replace(str(tmp_path), str(dest))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _update_board(project_id: str, scene_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    allowed = {"title", "status", "duration_sec", "script", "notes", "prompt", "motion", "script_file"}
    filtered = {k: v for k, v in patch.items() if k in allowed}
    pdir = studio.safe_project_dir(PROJECTS_DIR, project_id)
    sid = studio.validate_identifier(scene_id, "scene_id")
    yp = pdir / "project.yaml"
    with studio.project_lock(pdir):
        manifest = studio.read_yaml_file(yp)
        try:
            idx, entry, ref_path = studio._find_scene_entry(manifest, pdir, sid)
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
            new_scene = {"id": sid, "title": sid, "status": "draft", "assets": {}, **filtered}
            manifest.setdefault("scenes", []).append(new_scene)
            studio.write_yaml_atomic(yp, manifest)
            action = "created"
    return {"ok": True, "action": action, "scene_id": sid, "updated_fields": sorted(filtered.keys())}


def _handle_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "list_projects":
        return {"projects": studio.list_projects(PROJECTS_DIR)}

    if name == "register_project":
        pid = str(args["project_id"]).strip()
        pdir = studio.safe_project_dir(PROJECTS_DIR, pid)
        overwrite = bool(args.get("overwrite", False))
        with studio.project_lock(pdir):
            if (pdir / "project.yaml").exists() and not overwrite:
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
            studio.write_text_atomic(pdir / "AGENTS.md", studio.project_agents_md(pid))
        return {
            "ok": True,
            "project_id": pid,
            "project_dir": str(pdir.resolve()),
            "assets_dir": str((pdir / "assets").resolve()),
        }

    if name == "get_board":
        pid = str(args["project_id"])
        studio.safe_project_dir(PROJECTS_DIR, pid)
        proj = studio.load_project_resolved(PROJECTS_DIR, pid)
        # Keep response compact (omit raw full YAML source blobs)
        proj.pop("sources", None)
        return proj

    if name == "get_feedback":
        pid = str(args["project_id"])
        include_resolved = bool(args.get("include_resolved", False))
        scope_filter = str(args.get("scope") or "").strip().lower()
        pdir = studio.safe_project_dir(PROJECTS_DIR, pid)
        fb = studio.read_feedback(pdir)
        pins = fb.get("pins", [])
        if not include_resolved:
            pins = [p for p in pins if p.get("status", "pending") == "pending"]
        if scope_filter in {"instance", "template"}:
            pins = [p for p in pins if studio._normalize_pin_scope(p.get("scope")) == scope_filter]
        # Attach absolute paths so multimodal agents can open crops/clips directly
        for p in pins:
            p["scope"] = studio._normalize_pin_scope(p.get("scope"))
            for k in ("crop_path", "context_path", "clip_path", "asset_path"):
                rel = p.get(k)
                if isinstance(rel, str):
                    try:
                        p[f"abs_{k}"] = str(studio.safe_resolve(pdir, rel))
                    except ValueError:
                        continue
        return {"project_id": pid, "pending_count": len(pins), "pins": pins}

    if name == "update_board":
        return _update_board(args["project_id"], args["scene_id"], args.get("patch") or {})

    if name == "attach_asset":
        pid = str(args["project_id"])
        pdir = studio.safe_project_dir(PROJECTS_DIR, pid)
        sid = studio.validate_identifier(args["scene_id"], "scene_id")
        slot = str(args["slot"]).strip()
        if slot not in studio.ALLOWED_SLOTS:
            raise ValueError(f"Invalid slot: {slot!r}")
        src = _validate_asset_source(str(args["source_path"]))
        clean = studio.sanitize_filename(src.name)
        rel_in_assets = f"{sid}_{slot}_{clean}"
        rel_dest = f"assets/{rel_in_assets}"
        dest = studio.safe_resolve(pdir / "assets", rel_in_assets)
        _copy_file_atomic(src, dest)
        studio.set_scene_asset(PROJECTS_DIR, pid, sid, slot, rel_dest)
        return {"ok": True, "project_id": pid, "scene_id": sid, "slot": slot, "asset_path": rel_dest}

    if name == "resolve_feedback":
        pid = str(args["project_id"])
        pin_id = studio.validate_identifier(args["pin_id"], "pin_id")
        pdir = studio.safe_project_dir(PROJECTS_DIR, pid)
        with studio.project_lock(pdir):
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
        return studio.start_flow_step(PROJECTS_DIR, str(args["project_id"]), str(args["step_id"]))

    if name == "notify":
        pid = args.get("project_id")
        if pid:
            studio.safe_project_dir(PROJECTS_DIR, str(pid))
        notify_path = PROJECTS_DIR / studio.NOTIFY_FILE
        studio.write_text_atomic(
            notify_path,
            json.dumps(
                {
                    "project_id": pid,
                    "message": str(args["message"]),
                    "level": str(args.get("level") or "info"),
                    "ts": time.time(),
                }
            ),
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
