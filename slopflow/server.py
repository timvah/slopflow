"""HTTP request handler, live file watcher, and CLI server entrypoint."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import signal
import threading
import time
import urllib.parse
import uuid
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from slopflow.events import HUB
from slopflow.media import (
    FFMPEG,
    create_box_pin,
    create_note_pin,
    create_range_pin,
    delete_pin,
    get_waveform_peaks,
    update_pin,
)
from slopflow.projects import (
    ALLOWED_MEDIA_EXTENSIONS,
    ALLOWED_SLOTS,
    DEFAULT_PROJECTS_DIR,
    MAX_JSON_BYTES,
    MAX_UPLOAD_BYTES,
    NOTIFY_FILE,
    ROOT_DIR,
    WEB_DIR,
    _find_scene_entry,
    create_project,
    discover_projects,
    list_projects,
    load_project_resolved,
    project_lock,
    read_canvas_layout,
    read_yaml_file,
    reorder_scenes,
    safe_project_dir,
    safe_resolve,
    sanitize_filename,
    set_scene_asset,
    update_scene_fields,
    update_scene_motion,
    validate_identifier,
    write_bytes_atomic,
    write_canvas_layout,
    write_yaml_atomic,
)
from slopflow.runner import (
    ProjectUntrustedError,
    RUN_STATES,
    start_flow_step,
    trust_project,
)

SESSION_COOKIE_NAME = "slopflow_session"

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("audio/wav", ".wav")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")

def snapshot_projects(projects_dir: Path) -> dict[str, float]:
    snap: dict[str, float] = {}
    if not projects_dir.exists():
        return snap
    for root, dirs, files in os.walk(projects_dir):
        dirs[:] = [
            d for d in dirs if not d.startswith(".") and d not in {"node_modules", "__pycache__", "venv", ".venv"}
        ]
        for fname in files:
            if fname.endswith(".tmp") or fname == "canvas.json":
                continue
            fpath = Path(root) / fname
            try:
                snap[str(fpath)] = fpath.stat().st_mtime
            except OSError:
                pass
    return snap


def watcher_loop(projects_dir: Path, debounce_sec: float = 0.25) -> None:
    root = projects_dir.resolve()
    prev = snapshot_projects(root)
    pending_projects: set[str] = set()
    last_change_at = 0.0
    last_notify_mtime = 0.0
    notify_path = root / NOTIFY_FILE
    if notify_path.exists():
        last_notify_mtime = notify_path.stat().st_mtime

    while True:
        time.sleep(0.25)
        try:
            curr = snapshot_projects(root)
            if curr != prev:
                discovered = discover_projects(root)
                all_keys = set(curr.keys()) | set(prev.keys())
                for k in all_keys:
                    if curr.get(k) != prev.get(k):
                        changed_path = Path(k).resolve()
                        matched = False
                        for pid, pdir in discovered.items():
                            if changed_path == pdir or pdir in changed_path.parents:
                                pending_projects.add(pid)
                                matched = True
                        if not matched:
                            # Shared file outside any single project changed -> refresh all
                            pending_projects.update(discovered.keys())
                prev = curr
                last_change_at = time.monotonic()

            # Debounce multi-file saves before broadcasting a single reload event
            if pending_projects and (time.monotonic() - last_change_at) >= debounce_sec:
                HUB.broadcast("workspace_changed", {"projects": sorted(pending_projects)})
                pending_projects.clear()

            if notify_path.exists():
                mt = notify_path.stat().st_mtime
                if mt > last_notify_mtime:
                    last_notify_mtime = mt
                    data = json.loads(notify_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("message"):
                        HUB.broadcast("toast", data)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------


def make_handler(
    projects_dir: Path,
    allowed_hosts: set[str] | None = None,
    session_token: str | None = None,
    single_project: bool = False,
):
    token = session_token or secrets.token_urlsafe(32)
    hosts = {h.lower() for h in (allowed_hosts or {"127.0.0.1:4173", "localhost:4173", "[::1]:4173"})}
    allowed_origins = {f"http://{h}" for h in hosts}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Quiet static polling logs; print errors only
            pass

        def _add_security_headers(self, extra_csp: str | None = None) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            if extra_csp:
                self.send_header("Content-Security-Policy", extra_csp)

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if not host or host not in hosts:
                self._send_json({"error": "Forbidden: invalid Host header"}, 403)
                return False
            return True

        def _check_origin(self) -> bool:
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin not in allowed_origins:
                self._send_json({"error": "Forbidden: cross-origin request blocked"}, 403)
                return False
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sfs and sfs not in {"same-origin", "none"}:
                self._send_json({"error": "Forbidden: cross-site request blocked"}, 403)
                return False
            return True

        def _has_valid_header_token(self) -> bool:
            hdr = (self.headers.get("X-Slopflow-Token") or "").strip()
            return bool(hdr) and hmac.compare_digest(hdr, token)

        def _has_valid_cookie(self) -> bool:
            raw_cookie = self.headers.get("Cookie") or ""
            if not raw_cookie:
                return False
            c = SimpleCookie()
            try:
                c.load(raw_cookie)
            except Exception:
                return False
            morsel = c.get(SESSION_COOKIE_NAME)
            return bool(morsel) and hmac.compare_digest(morsel.value, token)

        def _require_read_auth(self) -> bool:
            if not self._check_host() or not self._check_origin():
                return False
            if self._has_valid_header_token() or self._has_valid_cookie():
                return True
            self._send_json({"error": "Unauthorized: missing or invalid session token"}, 401)
            return False

        def _require_mutation_auth(self, require_json: bool = True) -> bool:
            if not self._check_host() or not self._check_origin():
                return False
            if not self._has_valid_header_token():
                self._send_json({"error": "Unauthorized: missing or invalid X-Slopflow-Token"}, 401)
                return False
            if require_json:
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    self._send_json({"error": "Unsupported Media Type: expected application/json"}, 415)
                    return False
            return True

        def _serve_index_html(self) -> None:
            html_path = WEB_DIR / "index.html"
            if not html_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "index.html not found")
                return
            html = html_path.read_text(encoding="utf-8")
            meta_tag = f'<meta name="slopflow-token" content="{token}" />'
            if "</head>" in html:
                html = html.replace("</head>", f"  {meta_tag}\n</head>", 1)
            else:
                html = meta_tag + html
            body = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE_NAME}={token}; HttpOnly; SameSite=Strict; Path=/",
            )
            self._add_security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._add_security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > MAX_JSON_BYTES:
                raise ValueError(f"Request body exceeds {MAX_JSON_BYTES} bytes")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _serve_file(self, path: Path, allow_range: bool = True, extra_csp: str | None = None) -> None:
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return
            mime, _ = mimetypes.guess_type(str(path))
            ctype = mime or "application/octet-stream"
            size = path.stat().st_size

            range_header = self.headers.get("Range") if allow_range else None
            if range_header and range_header.startswith("bytes="):
                m = re.match(r"bytes=(\d*)-(\d*)", range_header)
                if m:
                    start = int(m.group(1)) if m.group(1) else 0
                    end = int(m.group(2)) if m.group(2) else size - 1
                    end = min(end, size - 1)
                    if start <= end:
                        length = end - start + 1
                        self.send_response(HTTPStatus.PARTIAL_CONTENT)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        self.send_header("Content-Length", str(length))
                        self.send_header("Cache-Control", "no-cache")
                        self._add_security_headers(extra_csp=extra_csp)
                        self.end_headers()
                        with open(path, "rb") as f:
                            f.seek(start)
                            self.wfile.write(f.read(length))
                        return

            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self._add_security_headers(extra_csp=extra_csp)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if not self._check_host():
                    return

                if path == "/api/events":
                    if not self._require_read_auth():
                        return
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self._add_security_headers()
                    self.end_headers()
                    q = HUB.subscribe()
                    try:
                        self.wfile.write(b": connected\n\n")
                        self.wfile.flush()
                        heartbeat = 0
                        while True:
                            if q:
                                msg = q.pop(0)
                                self.wfile.write(msg.encode("utf-8"))
                                self.wfile.flush()
                            else:
                                time.sleep(0.15)
                                heartbeat += 1
                                if heartbeat >= 80:
                                    heartbeat = 0
                                    self.wfile.write(b": ping\n\n")
                                    self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        HUB.unsubscribe(q)
                    return

                if path == "/api/status":
                    if not self._require_read_auth():
                        return
                    self._send_json(
                        {
                            "ok": True,
                            "projects_dir": str(projects_dir),
                            "single_project": single_project,
                            "ffmpeg": FFMPEG,
                            "mcp_command": f"python3 {ROOT_DIR / 'mcp_server.py'}",
                        }
                    )
                    return

                if path == "/api/projects":
                    if not self._require_read_auth():
                        return
                    self._send_json({"projects": list_projects(projects_dir)})
                    return

                m = re.match(r"^/api/projects/([^/]+)$", path)
                if m:
                    if not self._require_read_auth():
                        return
                    pid = urllib.parse.unquote(m.group(1))
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/flow/log$", path)
                if m:
                    if not self._require_read_auth():
                        return
                    pid = urllib.parse.unquote(m.group(1))
                    pdir = safe_project_dir(projects_dir, pid)
                    step_id = validate_identifier((qs.get("step_id") or [""])[0], "step_id")
                    log_file = safe_resolve(pdir / ".runs", f"{step_id}.log")
                    text = log_file.read_text(encoding="utf-8") if log_file.is_file() else "(No run log yet)"
                    self._send_json({"step_id": step_id, "log": text, "running": bool(RUN_STATES.get((pid, step_id), {}).get("running"))})
                    return

                m = re.match(r"^/api/projects/([^/]+)/waveform$", path)
                if m:
                    if not self._require_read_auth():
                        return
                    pid = urllib.parse.unquote(m.group(1))
                    rel = (qs.get("path") or [""])[0]
                    bins = int((qs.get("bins") or ["200"])[0])
                    pdir = safe_project_dir(projects_dir, pid)
                    fp = safe_resolve(pdir / "assets", rel[7:] if rel.startswith("assets/") else rel)
                    if not fp.is_file():
                        self._send_json({"error": "File not found"}, 404)
                        return
                    self._send_json(get_waveform_peaks(fp, bins=bins))
                    return

                m = re.match(r"^/media/([^/]+)/(.+)$", path)
                if m:
                    if not self._require_read_auth():
                        return
                    pid = urllib.parse.unquote(m.group(1))
                    rel = urllib.parse.unquote(m.group(2))
                    pdir = safe_project_dir(projects_dir, pid)
                    if not rel.startswith("assets/"):
                        self._send_json({"error": "Forbidden: only assets/ may be served via /media/"}, 403)
                        return
                    fp = safe_resolve(pdir / "assets", rel[len("assets/"):])
                    self._serve_file(fp, allow_range=True, extra_csp="sandbox")
                    return

                # Static web UI
                if path == "/" or path == "/index.html":
                    self._serve_index_html()
                    return
                rel_web = path.lstrip("/")
                target = safe_resolve(WEB_DIR, rel_web)
                if target.is_file():
                    self._serve_file(target, allow_range=False)
                    return
                self._serve_index_html()
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                is_upload = bool(re.match(r"^/api/projects/[^/]+/upload$", path))
                if not self._require_mutation_auth(require_json=not is_upload):
                    return

                if path == "/api/projects":
                    body = self._read_json()
                    pdir = create_project(
                        projects_dir,
                        str(body.get("id") or "").strip(),
                        str(body.get("title") or "").strip(),
                        str(body.get("aspect") or "9:16"),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pdir.name]})
                    self._send_json(load_project_resolved(projects_dir, pdir.name), 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/reorder$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    ordered_ids = body.get("ordered_ids") or []
                    reorder_scenes(projects_dir, pid, [str(x) for x in ordered_ids])
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/motion$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    update_scene_motion(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        body["motion"],
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/upload$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    pdir = safe_project_dir(projects_dir, pid)
                    scene_id = validate_identifier((qs.get("scene_id") or [""])[0], "scene_id")
                    slot = (qs.get("slot") or [""])[0]
                    raw_name = (qs.get("filename") or ["upload.bin"])[0]
                    if slot not in ALLOWED_SLOTS:
                        self._send_json({"error": f"Invalid slot: {slot}"}, 400)
                        return
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0 or length > MAX_UPLOAD_BYTES:
                        self._send_json({"error": "Invalid upload size"}, 400)
                        return
                    clean = sanitize_filename(raw_name)
                    ext = Path(clean).suffix.lower()
                    if ext not in ALLOWED_MEDIA_EXTENSIONS:
                        self._send_json({"error": f"Disallowed file extension: {ext or '(none)'}"}, 400)
                        return
                    content = self.rfile.read(length)
                    rel_dest = f"assets/{scene_id}_{slot}_{clean}"
                    dest = safe_resolve(pdir / "assets", f"{scene_id}_{slot}_{clean}")
                    write_bytes_atomic(dest, content)
                    set_scene_asset(projects_dir, pid, scene_id, slot, rel_dest)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/pins/box$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pin = create_box_pin(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        str(body["slot"]),
                        body["box"],
                        str(body.get("note") or ""),
                        body.get("time_sec"),
                        body.get("scope"),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/plan/toggle$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    idx = int(body.get("index", -1))
                    pdir = safe_project_dir(projects_dir, pid)
                    yp = pdir / "project.yaml"
                    with project_lock(pdir):
                        manifest = read_yaml_file(yp)
                        plan = manifest.get("plan") or []
                        if 0 <= idx < len(plan) and isinstance(plan[idx], dict):
                            plan[idx]["done"] = not bool(plan[idx].get("done"))
                            manifest["plan"] = plan
                            write_yaml_atomic(yp, manifest)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/trust$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    res = trust_project(projects_dir, pid)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(res)
                    return

                m = re.match(r"^/api/projects/([^/]+)/flow/run$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    try:
                        res = start_flow_step(projects_dir, pid, str(body.get("step_id") or ""))
                    except ProjectUntrustedError as exc:
                        self._send_json(
                            {
                                "error": str(exc),
                                "code": "untrusted_project",
                                "project_id": exc.project_id,
                                "step_id": exc.step_id,
                                "command": exc.command,
                            },
                            403,
                        )
                        return
                    self._send_json(res, 202)
                    return

                m = re.match(r"^/api/projects/([^/]+)/flow/update$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    step_id = validate_identifier(str(body.get("step_id") or ""), "step_id")
                    patch = body.get("patch") or {}
                    allowed = {"status", "model", "how", "title"}
                    filtered = {k: v for k, v in patch.items() if k in allowed}
                    pdir = safe_project_dir(projects_dir, pid)
                    yp = pdir / "project.yaml"
                    with project_lock(pdir):
                        manifest = read_yaml_file(yp)
                        for step in manifest.get("flow") or []:
                            if isinstance(step, dict) and str(step.get("id")) == step_id:
                                step.update(filtered)
                                break
                        write_yaml_atomic(yp, manifest)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/layout$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pdir = safe_project_dir(projects_dir, pid)
                    with project_lock(pdir):
                        curr = read_canvas_layout(pdir)
                        if body.get("reset"):
                            curr = {"nodes": {}, "viewport": body.get("viewport")}
                        else:
                            if isinstance(body.get("nodes"), dict):
                                curr["nodes"].update(body["nodes"])
                            if isinstance(body.get("viewport"), dict):
                                curr["viewport"] = body["viewport"]
                        write_canvas_layout(pdir, curr)
                    self._send_json({"ok": True, "layout": curr})
                    return

                m = re.match(r"^/api/projects/([^/]+)/scene/text$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    update_scene_fields(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        body.get("patch") or {},
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json(load_project_resolved(projects_dir, pid))
                    return

                m = re.match(r"^/api/projects/([^/]+)/scenes/new$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pdir = safe_project_dir(projects_dir, pid)
                    yp = pdir / "project.yaml"
                    with project_lock(pdir):
                        manifest = read_yaml_file(yp)
                        scenes = manifest.setdefault("scenes", [])
                        new_id = f"scene-{len(scenes) + 1:02d}-{uuid.uuid4().hex[:4]}"
                        scenes.append(
                            {
                                "id": new_id,
                                "title": str(body.get("title") or f"Scene {len(scenes) + 1}"),
                                "status": "draft",
                                "duration_sec": float(body.get("duration_sec") or 4.0),
                                "script": str(body.get("script") or "Write your idea here..."),
                                "assets": {},
                            }
                        )
                        write_yaml_atomic(yp, manifest)
                    if isinstance(body.get("pos"), dict):
                        with project_lock(pdir):
                            layout = read_canvas_layout(pdir)
                            layout["nodes"][f"scene:{new_id}"] = body["pos"]
                            write_canvas_layout(pdir, layout)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"scene_id": new_id, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/pins/note$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pin = create_note_pin(
                        projects_dir,
                        pid,
                        str(body.get("note") or ""),
                        float(body.get("x") or 0),
                        float(body.get("y") or 0),
                        body.get("scene_id"),
                        body.get("slot"),
                        body.get("scope"),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                m = re.match(r"^/api/projects/([^/]+)/pins/range$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    body = self._read_json()
                    pin = create_range_pin(
                        projects_dir,
                        pid,
                        str(body["scene_id"]),
                        str(body["slot"]),
                        float(body["start_sec"]),
                        float(body["end_sec"]),
                        str(body.get("note") or ""),
                        body.get("scope"),
                    )
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)}, 201)
                    return

                self._send_json({"error": "Not found"}, 404)
            except FileExistsError as exc:
                self._send_json({"error": str(exc)}, 409)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                if not self._require_mutation_auth(require_json=True):
                    return
                m = re.match(r"^/api/projects/([^/]+)/pins/([^/]+)$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    pin_id = validate_identifier(urllib.parse.unquote(m.group(2)), "pin_id")
                    body = self._read_json()
                    pin = update_pin(projects_dir, pid, pin_id, body)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"pin": pin, "project": load_project_resolved(projects_dir, pid)})
                    return
                self._send_json({"error": "Not found"}, 404)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                if not self._require_mutation_auth(require_json=False):
                    return
                m = re.match(r"^/api/projects/([^/]+)/pins/([^/]+)$", path)
                if m:
                    pid = urllib.parse.unquote(m.group(1))
                    pin_id = validate_identifier(urllib.parse.unquote(m.group(2)), "pin_id")
                    delete_pin(projects_dir, pid, pin_id)
                    HUB.broadcast("workspace_changed", {"projects": [pid]})
                    self._send_json({"project": load_project_resolved(projects_dir, pid)})
                    return
                self._send_json({"error": "Not found"}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="slopflow local storyboard studio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to bind (0 = OS picks a free port). Defaults to 0 with --project, 4173 otherwise.",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Open a single project directory (must contain project.yaml) on its own isolated port.",
    )
    parser.add_argument(
        "--open",
        "--projects",
        dest="projects",
        default=str(DEFAULT_PROJECTS_DIR),
        help="Any folder containing one or more project.yaml files (discovered recursively).",
    )
    args = parser.parse_args()

    single_project = False
    if args.project:
        projects_dir = Path(args.project).expanduser().resolve()
        if not (projects_dir / "project.yaml").is_file():
            raise SystemExit(f"Error: {projects_dir / 'project.yaml'} not found.")
        single_project = True
    else:
        projects_dir = Path(args.projects).expanduser().resolve()
        projects_dir.mkdir(parents=True, exist_ok=True)
        if (projects_dir / "project.yaml").is_file():
            single_project = True

    req_port = args.port if args.port is not None else (0 if single_project else 4173)
    session_token = secrets.token_urlsafe(32)

    try:
        server = ThreadingHTTPServer((args.host, req_port), BaseHTTPRequestHandler)
    except OSError as exc:
        raise SystemExit(
            f"Error: could not bind {args.host}:{req_port} ({exc}). "
            "Pass --port 0 for an automatic free port or --project <dir>."
        ) from exc

    bound_port = server.server_address[1]
    allowed_hosts = {
        f"127.0.0.1:{bound_port}",
        f"localhost:{bound_port}",
        f"[::1]:{bound_port}",
    }
    if args.host not in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}:
        allowed_hosts.add(f"{args.host}:{bound_port}")
    server.RequestHandlerClass = make_handler(
        projects_dir,
        allowed_hosts=allowed_hosts,
        session_token=session_token,
        single_project=single_project,
    )

    t = threading.Thread(target=watcher_loop, args=(projects_dir,), daemon=True)
    t.start()

    mode_label = "single project" if single_project else "workspace"
    print(f"slopflow ({mode_label}) running at http://{args.host}:{bound_port}")
    print(f"Directory: {projects_dir}")
    print(f"ffmpeg: {FFMPEG or 'NOT FOUND (audio slicing disabled)'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")


if __name__ == "__main__":
    main()
