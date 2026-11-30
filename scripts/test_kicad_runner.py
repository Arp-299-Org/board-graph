#!/usr/bin/env python3
"""Unit tests for scripts/kicad_runner.py (Linux KiCad 10 preflight and script registry)."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import kicad_runner  # noqa: E402


class ProjectIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.board_dir = self.root / "board"
        self.board_dir.mkdir()
        (self.board_dir / "demo.kicad_pro").write_text("{}", encoding="utf-8")
        (self.board_dir / "demo.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
        (self.board_dir / "demo.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")

    def test_resolves_folder_and_project_file(self):
        by_dir = kicad_runner.resolve_project_identity(self.root, "board")
        by_file = kicad_runner.resolve_project_identity(self.root, "board/demo.kicad_pro")
        self.assertEqual(by_dir["board_file"], self.board_dir / "demo.kicad_pcb")
        self.assertEqual(by_dir["schematic_file"], self.board_dir / "demo.kicad_sch")
        self.assertEqual(by_file["base_name"], "demo")

    def test_blocks_outside_repo_and_historical_v2(self):
        outside = self.root.parent / "other-proj"
        outside.mkdir(exist_ok=True)
        with self.assertRaises(kicad_runner.PreflightError) as caught:
            kicad_runner.resolve_project_identity(self.root, str(outside))
        self.assertEqual(caught.exception.status, "project_outside_repository")

        v2 = self.root / "v2-kicad"
        v2.mkdir()
        (v2 / "old.kicad_pro").write_text("{}", encoding="utf-8")
        (v2 / "old.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
        (v2 / "old.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
        with self.assertRaises(kicad_runner.PreflightError) as caught_v2:
            kicad_runner.resolve_project_identity(self.root, "v2-kicad")
        self.assertEqual(caught_v2.exception.status, "historical_project_blocked")
        allowed = kicad_runner.resolve_project_identity(self.root, "v2-kicad", allow_historical_v2=True)
        self.assertEqual(allowed["base_name"], "old")

    def test_missing_board_fails_unless_schematic_only(self):
        (self.board_dir / "demo.kicad_pcb").unlink()
        with self.assertRaises(kicad_runner.PreflightError) as caught:
            kicad_runner.resolve_project_identity(self.root, "board")
        self.assertEqual(caught.exception.status, "source_missing")
        sch_only = kicad_runner.resolve_project_identity(self.root, "board", schematic_only=True)
        self.assertEqual(sch_only["base_name"], "demo")


class RegistryAndVersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "ok.py").write_text("print('ok')\n", encoding="utf-8")
        (self.root / "scripts" / "unlisted.py").write_text("print('no')\n", encoding="utf-8")
        (self.root / "scripts" / "kicad-script-modes.json").write_text(
            json.dumps({"schema_version": 1, "scripts": {"scripts/ok.py": ["Offline"]}}),
            encoding="utf-8",
        )

    def test_resolve_script_enforces_registry_and_mode(self):
        path = kicad_runner.resolve_script(self.root, self.root, "scripts/ok.py", "Offline")
        self.assertEqual(path, self.root / "scripts" / "ok.py")
        with self.assertRaises(kicad_runner.PreflightError) as wrong_mode:
            kicad_runner.resolve_script(self.root, self.root, "scripts/ok.py", "Live")
        self.assertEqual(wrong_mode.exception.status, "mode_forbidden")
        with self.assertRaises(kicad_runner.PreflightError) as unreviewed:
            kicad_runner.resolve_script(self.root, self.root, "scripts/unlisted.py", "Offline")
        self.assertEqual(unreviewed.exception.status, "script_unreviewed")

    def test_parse_kicad_version(self):
        with mock.patch.dict("os.environ", {"BOARD_GRAPH_HEADLESS_IPC": ""}):
            self.assertEqual(kicad_runner._parse_kicad_version("10.0.8")[0], (10, 0, 8))
            for bad, expected_status in (
                ("10.0.7", "kicad_outdated"),
                ("9.0.4", "kicad_series_mismatch"),
                ("10.0.9-rc1", "offline_version_unreadable"),
            ):
                with self.subTest(bad=bad), self.assertRaises(kicad_runner.PreflightError) as caught:
                    kicad_runner._parse_kicad_version(bad)
                self.assertEqual(caught.exception.status, expected_status)
        with mock.patch.dict("os.environ", {"BOARD_GRAPH_HEADLESS_IPC": "1"}):
            self.assertEqual(kicad_runner._parse_kicad_version("10.99.0")[0], (10, 99, 0))
            with self.assertRaises(kicad_runner.PreflightError) as caught:
                kicad_runner._parse_kicad_version("9.0.4")
            self.assertEqual(caught.exception.status, "kicad_outdated")

    def test_normalize_legacy_flags(self):
        raw = ["-Mode", "Offline", "-Project", "board", "-Script", "scripts/ok.py", "-ScriptArgs", "--apply", "--check"]
        self.assertEqual(
            kicad_runner._normalize_argv(raw),
            ["--mode", "Offline", "--project", "board", "--script", "scripts/ok.py", "--arg", "--apply", "--arg", "--check"],
        )


if __name__ == "__main__":
    unittest.main()
