"""Minimal, stdlib-only regression tests for slopflow's core invariants.

Run:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mcp_server
from slopflow.projects import (
    parse_script_markdown,
    read_yaml_file,
    safe_project_dir,
    safe_resolve,
    update_scene_fields,
    write_yaml_atomic,
)
from slopflow.runner import (
    ProjectUntrustedError,
    _parse_flow_command,
    is_project_trusted,
    start_flow_step,
    trust_project,
)


def _make_manifest(project_id: str = "demo", run_cmd: str = "python3 -c 'print(1)'") -> dict:
    return {
        "schema_version": 1,
        "id": project_id,
        "title": "Demo",
        "aspect": "9:16",
        "flow": [
            {"id": "step1", "kind": "skill", "title": "Step 1", "status": "todo", "run": run_cmd},
        ],
        "scenes": [],
    }


class TestRunnerTrustAndParsing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.projects_dir = self.root / "projects"
        self.pdir = self.projects_dir / "demo"
        self.pdir.mkdir(parents=True)
        self.trust_file = self.root / "trusted.json"
        self._env = mock.patch.dict(os.environ, {"SLOPFLOW_TRUST_FILE": str(self.trust_file)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_parse_flow_command_rejects_shell_injection(self) -> None:
        bad_commands = [
            "echo $(id)",
            "echo `whoami`",
            "echo hi; id",
            "echo hi | cat",
            "echo hi && ls",
            "echo hi > out.txt",
            "LD_PRELOAD=/tmp/x.so python3 script.py",
        ]
        for cmd in bad_commands:
            with self.subTest(cmd=cmd):
                with self.assertRaises(ValueError):
                    _parse_flow_command(cmd, self.pdir)

    def test_parse_flow_command_substitutes_vars(self) -> None:
        argv, extra_env, _ = _parse_flow_command(["python3", "{project_dir}/run.py"], self.pdir)
        self.assertEqual(argv, ["python3", str(self.pdir / "run.py")])
        self.assertEqual(extra_env, {})

    def test_trust_gate_binds_to_path_and_run_hash(self) -> None:
        manifest = _make_manifest()
        write_yaml_atomic(self.pdir / "project.yaml", manifest)

        self.assertFalse(is_project_trusted(self.pdir, manifest))
        with self.assertRaises(ProjectUntrustedError):
            start_flow_step(self.projects_dir, "demo", "step1")

        trust_project(self.projects_dir, "demo")
        self.assertTrue(is_project_trusted(self.pdir, manifest))

        # Editing run: invalidates trust
        changed = _make_manifest(run_cmd="python3 -c 'print(2)'")
        self.assertFalse(is_project_trusted(self.pdir, changed))

        # Copying project to a new path invalidates trust
        moved = self.projects_dir / "demo-copy"
        shutil.copytree(self.pdir, moved)
        self.assertFalse(is_project_trusted(moved, manifest))


class TestProjectSafetyAndHybridRouting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.projects_dir = self.root / "projects"
        self.pdir = self.projects_dir / "hybrid"
        (self.pdir / "scenes").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_path_traversal_blocked(self) -> None:
        for bad in ("../secret", "../../etc/passwd", "/etc/passwd"):
            with self.subTest(path=bad):
                with self.assertRaises(ValueError):
                    safe_resolve(self.pdir, bad)

        outside = self.root / "outside.txt"
        outside.write_text("nope", encoding="utf-8")
        link = self.pdir / "escape.txt"
        link.symlink_to(outside)
        with self.assertRaises(ValueError):
            safe_resolve(self.pdir, "escape.txt")

        for bad_id in ("../evil", "a/b", "a\\b", ""):
            with self.subTest(project_id=bad_id):
                with self.assertRaises(ValueError):
                    safe_project_dir(self.projects_dir, bad_id)

    def test_hybrid_scene_write_routing_preserves_frontmatter(self) -> None:
        scene_yaml = self.pdir / "scenes" / "01.yaml"
        script_md = self.pdir / "scenes" / "01.md"
        write_yaml_atomic(scene_yaml, {"id": "s1", "title": "Old Title", "notes": "keep"})
        script_md.write_text("---\nspeaker: narrator\n---\nOld line.\n", encoding="utf-8")

        manifest = {
            "schema_version": 1,
            "id": "hybrid",
            "title": "Hybrid",
            "scenes": [
                {"id": "s1", "src": "scenes/01.yaml", "script_file": "scenes/01.md"},
                {"id": "s2", "title": "Inline", "script": "Before"},
            ],
        }
        write_yaml_atomic(self.pdir / "project.yaml", manifest)

        update_scene_fields(
            self.projects_dir, "hybrid", "s1", {"title": "New Title", "script": "New line."}
        )
        fm, body = parse_script_markdown(script_md.read_text(encoding="utf-8"))
        self.assertEqual(fm, {"speaker": "narrator"})
        self.assertEqual(body, "New line.")
        updated_ref = read_yaml_file(scene_yaml)
        self.assertEqual(updated_ref["title"], "New Title")
        self.assertEqual(updated_ref["notes"], "keep")

        update_scene_fields(self.projects_dir, "hybrid", "s2", {"script": "After"})
        updated_manifest = read_yaml_file(self.pdir / "project.yaml")
        self.assertEqual(updated_manifest["scenes"][1]["script"], "After")


class TestMcpSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.projects_dir = self.root / "projects"
        self.pdir = self.projects_dir / "mcp-demo"
        self.pdir.mkdir(parents=True)
        write_yaml_atomic(self.pdir / "project.yaml", _make_manifest("mcp-demo"))
        self.trust_file = self.root / "trusted.json"
        self._env = mock.patch.dict(os.environ, {"SLOPFLOW_TRUST_FILE": str(self.trust_file)})
        self._env.start()
        self._proj_patch = mock.patch.object(mcp_server, "PROJECTS_DIR", self.projects_dir)
        self._proj_patch.start()

    def tearDown(self) -> None:
        self._proj_patch.stop()
        self._env.stop()
        self._tmp.cleanup()

    def test_mcp_board_roundtrip_and_untrusted_run_rejected(self) -> None:
        listed = mcp_server._handle_tool("list_projects", {})
        self.assertEqual([p["id"] for p in listed["projects"]], ["mcp-demo"])

        mcp_server._handle_tool(
            "update_board", {"project_id": "mcp-demo", "scene_id": "b1", "patch": {"title": "Beat 1"}}
        )
        board = mcp_server._handle_tool("get_board", {"project_id": "mcp-demo"})
        self.assertEqual(board["scenes"][0]["title"], "Beat 1")

        with self.assertRaises(ProjectUntrustedError):
            mcp_server._handle_tool("run_step", {"project_id": "mcp-demo", "step_id": "step1"})


if __name__ == "__main__":
    unittest.main()
