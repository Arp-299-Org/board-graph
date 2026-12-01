#!/usr/bin/env python3
"""Unit tests for KiCad 11+ headless IPC socket, open_editor, not_idle, and CLI flags."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
TOOLS_KICAD = HERE.parent / "tools" / "kicad"
for _p in (str(HERE), str(TOOLS_KICAD)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import editor_step_kicad  # noqa: E402
import kicad_edit  # noqa: E402
import kicad_ipc  # noqa: E402
import kicad_lay  # noqa: E402


class HeadlessIpcTests(unittest.TestCase):
    def test_socket_uri_and_env_resolution(self):
        self.assertEqual(kicad_ipc.normalize_socket_uri("/tmp/kicad/a.sock"), "ipc:///tmp/kicad/a.sock")
        self.assertEqual(kicad_ipc.normalize_socket_uri("ipc:///tmp/kicad/a.sock"), "ipc:///tmp/kicad/a.sock")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(kicad_ipc.resolve_explicit_socket())
            self.assertEqual(
                kicad_ipc.resolve_explicit_socket("/tmp/kicad/x.sock"),
                "ipc:///tmp/kicad/x.sock",
            )
        with mock.patch.dict(
            os.environ,
            {"KICAD_API_SOCKET": "/tmp/kicad/h.sock"},
            clear=True,
        ):
            self.assertEqual(kicad_ipc.resolve_explicit_socket(), "ipc:///tmp/kicad/h.sock")

    def test_parse_args_accepts_socket(self):
        lay_args = kicad_lay.parse_args(["--socket", "/tmp/kicad/h.sock", "zones"])
        self.assertEqual(lay_args.socket, "/tmp/kicad/h.sock")
        edit_args = kicad_edit.parse_args(["--socket", "/tmp/kicad/h.sock", "list", "--net", "GND"])
        self.assertEqual(edit_args.socket, "/tmp/kicad/h.sock")

    def test_open_editor_headless_spawns_api_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            pcb = pathlib.Path(tmp) / "demo.kicad_pcb"
            pcb.write_text("(kicad_pcb)\n", encoding="utf-8")
            fake_proc = mock.MagicMock()
            fake_proc.pid = 4321
            fake_proc.poll.return_value = None
            with mock.patch.object(editor_step_kicad, "_facade", return_value=editor_step_kicad), \
                 mock.patch.object(editor_step_kicad, "KICAD_CLI", pathlib.Path("/usr/bin/kicad-cli-nightly")), \
                 mock.patch.object(editor_step_kicad.subprocess, "Popen", return_value=fake_proc) as popen_mock, \
                 mock.patch.object(editor_step_kicad.time, "sleep", return_value=None), \
                 mock.patch.object(editor_step_kicad, "editor_board", return_value=pcb), \
                 mock.patch.object(editor_step_kicad, "same_board", return_value=True):
                proc, socket = editor_step_kicad.open_editor(pcb)
            self.assertIs(proc, fake_proc)
            self.assertTrue(socket.startswith("ipc://"))
            cmd = popen_mock.call_args.args[0]
            self.assertEqual(cmd[:3], [str(pathlib.Path("/usr/bin/kicad-cli-nightly")), "api-server", "--socket"])
            self.assertEqual(cmd[4], str(pcb))

    def test_not_idle_uses_get_enabled_layers(self):
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_board = mock.MagicMock()
        fake_kipy = mock.MagicMock()
        fake_kipy.KiCad.return_value.get_board.return_value = fake_board
        pcb = pathlib.Path("/tmp/demo.kicad_pcb")
        with mock.patch.dict(sys.modules, {"kipy": fake_kipy}), \
             mock.patch.object(editor_step_kicad, "_facade", return_value=editor_step_kicad), \
             mock.patch.object(editor_step_kicad, "held_board", return_value=pcb), \
             mock.patch.object(editor_step_kicad, "same_board", return_value=True):
            self.assertEqual(editor_step_kicad.not_idle(fake_proc, "ipc:///tmp/kicad/h.sock", pcb), "")
            fake_board.get_enabled_layers.assert_called_once()
            fake_board.get_active_layer.assert_not_called()

    def test_wait_ready_uses_get_enabled_layers(self):
        fake_board = mock.MagicMock()
        kb = object.__new__(kicad_ipc.KipyBoard)
        kb.board = fake_board
        kb.wait_ready()
        fake_board.get_enabled_layers.assert_called_once()

    def test_lay_and_edit_connect_with_socket_and_require_socket(self):
        fake_route = mock.MagicMock()
        fake_route.board = mock.MagicMock()
        with mock.patch.object(kicad_ipc, "KipyBoard", return_value=fake_route) as kb_mock, \
             mock.patch.object(kicad_lay.KipyLayBoard, "_init_caches", return_value=None):
            lay_board = kicad_lay.KipyLayBoard(socket_path="/tmp/kicad/h.sock")
            self.assertIs(lay_board.board, fake_route.board)
            kb_mock.assert_called_once_with(socket_path="ipc:///tmp/kicad/h.sock")

        fake_edit_board = mock.MagicMock()
        with mock.patch.object(kicad_edit, "KipyEditBoard", return_value=fake_edit_board) as keb_mock:
            got = kicad_edit.connect(socket_path="/tmp/kicad/h.sock")
            self.assertIs(got, fake_edit_board)
            keb_mock.assert_called_once_with(socket_path="ipc:///tmp/kicad/h.sock")

        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(kicad_lay.LayFailure) as lay_err:
                kicad_lay.KipyLayBoard()
            self.assertEqual(lay_err.exception.status, "which_editor")
            with self.assertRaises(kicad_edit.EditFailure) as edit_err:
                kicad_edit.connect()
            self.assertEqual(edit_err.exception.status, "which_editor")

    def test_strip_zones_pure_python_preserves_keepout(self):
        import render_board_views
        sample = (
            "(kicad_pcb\n"
            "  (segment (start 1 2) (end 3 4))\n"
            "  (zone (net 1) (net_name \"GND\") (layer \"F.Cu\") (polygon (pts (xy 0 0) (xy 10 0) (xy 10 10))))\n"
            "  (zone (net 0) (net_name \"\") (layer \"F.Cu\") (keepout (tracks not_allowed)) (polygon (pts (xy 1 1))))\n"
            ")\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = pathlib.Path(tmp) / "in.kicad_pcb"
            dst = pathlib.Path(tmp) / "out.kicad_pcb"
            src.write_text(sample, encoding="utf-8")
            self.assertTrue(render_board_views.strip_zones(src, dst))
            out = dst.read_text(encoding="utf-8")
            self.assertIn("(segment (start 1 2) (end 3 4))", out)
            self.assertNotIn('(net_name "GND")', out)
            self.assertIn("(keepout (tracks not_allowed))", out)

    def test_routing_codex_recognizes_kicad_render_look(self):
        import json
        import routing_codex
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "transcript.jsonl"
            events = [
                {"type": "item.completed", "item": {
                    "type": "command_execution",
                    "command": "python3 scripts/kicad_lay.py --socket ipc:///tmp/h.sock route R1.1 R2.1",
                    "output": json.dumps({"ok": True, "verb": "route", "status": "laid"}),
                    "exit_code": 0, "status": "completed",
                }},
                {"type": "item.completed", "item": {
                    "type": "command_execution",
                    "command": "python3 scripts/kicad_render_look.py --socket ipc:///tmp/h.sock",
                    "output": "/tmp/bg-look-1/look-top.png\n/tmp/bg-look-1/look-bottom.png\n",
                    "exit_code": 0, "status": "completed",
                }},
            ]
            log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            counts = routing_codex.calls(log)
            self.assertEqual(counts["look"], 1)
            self.assertTrue(counts["looked_after_edit"])

    def test_headless_operator_prompt_uses_socket_and_render_look(self):
        import editor_step_prompts
        sock = "ipc:///tmp/kicad/headless-1.sock"
        with mock.patch.dict(os.environ, {"BOARD_GRAPH_HEADLESS_IPC": "1"}, clear=False):
            tools = editor_step_prompts.mode_guidance("ipc", "python3", "scripts", 999, socket=sock)
            gui_line, leg_line = editor_step_prompts._screen_prompt_lines("ipc", "python3", "scripts", socket=sock)
            prompt = editor_step_prompts.format_operator_prompt(
                "codex", board=pathlib.Path("/tmp/b.kicad_pcb"), pid=999, python="python3", scripts_prefix="scripts",
                copper_tools=tools, screen_gui_line=gui_line, screen_legacy_line=leg_line,
                task="Route R1.1 R2.1", now_str="00:00:00", deadline_str="00:05:00", minutes=5,
                board_ctx_block="", start_pictures=[], recipe_str="", socket=sock,
            )
        self.assertIn(f"--socket {sock}", prompt)
        self.assertIn(f"kicad_render_look.py --socket {sock}", prompt)
        self.assertNotIn("--pid 999", prompt)
        self.assertNotIn("linux_screen.py look", prompt)

    def test_track_craft_parses_copper_drawings_fp_graphics_and_blind_via_layers(self):
        import importlib.util
        repo_root = pathlib.Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("check_track_craft_direct", repo_root / "tools" / "kicad" / "check_track_craft.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sample = (
            '(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (gr_poly (pts (xy 0 0) (xy 4 0) (xy 4 4) (xy 0 4)) (layer "F.Cu") (net "GND"))\n'
            '  (via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "In1.Cu") (net "GND"))\n'
            '  (footprint "Lib:FP" (layer "F.Cu") (at 20 20)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_poly (pts (xy -1 -1) (xy 1 -1) (xy 1 1) (xy -1 1)) (layer "F.Cu"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            pcb = pathlib.Path(tmp) / "b.kicad_pcb"
            pcb.write_text(sample, encoding="utf-8")
            board = mod.load(pcb)
            drawings = board.GetDrawings()
            self.assertEqual(len(drawings), 1)
            self.assertTrue(drawings[0].HitTest(mod.pcbnew.VECTOR2I(mod.pcbnew.FromMM(2), mod.pcbnew.FromMM(2)), 0))
            self.assertFalse(drawings[0].HitTest(mod.pcbnew.VECTOR2I(mod.pcbnew.FromMM(6), mod.pcbnew.FromMM(2)), 0))
            via = board.Tracks()[0]
            self.assertTrue(via.IsOnLayer(0))
            self.assertTrue(via.IsOnLayer(1))
            self.assertFalse(via.IsOnLayer(31))
            fp_gfx = board.GetFootprints()[0].GraphicalItems()
            self.assertEqual(len(fp_gfx), 1)
            self.assertTrue(fp_gfx[0].HitTest(mod.pcbnew.VECTOR2I(mod.pcbnew.FromMM(20), mod.pcbnew.FromMM(20)), 0))

    def test_thermal_relief_string_net_and_inner_drill_fallback(self):
        import kicad_report_thermal_relief as tr
        sample = (
            '(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (footprint "Lib:J1" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu") (remove_unused_layers yes) (net "GND"))\n'
            '  )\n'
            '  (zone (net "GND") (layer "In1.Cu") (connect_pads yes (clearance 0.2))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20)))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            pcb = pathlib.Path(tmp) / "b.kicad_pcb"
            pcb.write_text(sample, encoding="utf-8")
            rep = tr.thermal_report(pcb)
            self.assertEqual(rep["through_hole_pads_checked"], 1)
            self.assertEqual(len(rep["findings"]), 1)

    def test_check_connection_zone_rim_segment_crossing_and_arc(self):
        import kicad_check_connection as kc
        sample = (
            '(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SIG")\n'
            '  (footprint "Lib:R1" (layer "F.Cu") (at 0 0)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net "GND"))\n'
            '    (pad "2" smd rect (at 0 10) (size 1 1) (layers "F.Cu") (net "SIG"))\n'
            '  )\n'
            '  (footprint "Lib:R2" (layer "F.Cu") (at 10 0)\n'
            '    (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net "GND"))\n'
            '    (pad "2" smd rect (at 0 10) (size 1 1) (layers "F.Cu") (net "SIG"))\n'
            '  )\n'
            '  (zone (net "GND") (layer "F.Cu")\n'
            '    (filled_polygon (layer "F.Cu") (pts (xy 0.9 -0.2) (xy 9.1 -0.2) (xy 9.1 0.2) (xy 0.9 0.2)))\n'
            '  )\n'
            '  (arc (start 0 10) (mid 5 15) (end 10 10) (width 0.25) (layer "F.Cu") (net "SIG"))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            pcb = pathlib.Path(tmp) / "b.kicad_pcb"
            pcb.write_text(sample, encoding="utf-8")
            board = kc.load_board(pcb)
            self.assertTrue(kc.connected(board, "R1.1", "R2.1", "GND"))
            self.assertTrue(kc.connected(board, "R1.2", "R2.2", "SIG"))

    def test_footprints_to_library_normalizes_rotated_and_back_side_footprints(self):
        import kicad_footprints_to_library as fl
        import kicad_sexp as sexp
        lib_fp = sexp.parse(
            '(footprint "R_0603" (version 20241229) (generator "board-graph") (layer "F.Cu")\n'
            '  (property "Reference" "REF**" (at 0 -1) (layer "F.SilkS") (effects (font (size 1 1))))\n'
            '  (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '  (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            ')\n'
        )
        back_fp = sexp.parse(
            '(footprint "Lib:R_0603" (layer "B.Cu") (at 50 40 90)\n'
            '  (property "Reference" "R1" (at 0 1 90) (layer "B.SilkS") (effects (font (size 1 1)) (justify mirror)))\n'
            '  (pad "1" smd rect (at -0.8 0 90) (size 0.8 0.9) (layers "B.Cu" "B.Paste" "B.Mask") (net 1 "GND"))\n'
            '  (pad "2" smd rect (at 0.8 0 90) (size 0.8 0.9) (layers "B.Cu" "B.Paste" "B.Mask") (net 2 "SIG"))\n'
            ')\n'
        )
        self.assertEqual(fl._normalize_for_library(back_fp, "R_0603"), fl._normalize_for_library(lib_fp, "R_0603"))

    def test_board_view_renders_tool_heal_banner_and_pill(self):
        repo_root = pathlib.Path(__file__).resolve().parents[1]
        html = (repo_root / "tools" / "board_graph_view" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="heal-pill"', html)
        self.assertIn('id="heal-banner"', html)
        self.assertIn("renderHealBanner", html)
        self.assertIn("view.tool_heal", html)
        self.assertIn("heal_count", html)
        self.assertIn("self-heals:", html)

    def test_close_editor_signals_process_group_and_unlinks_socket(self):
        import signal
        with tempfile.TemporaryDirectory() as tmp:
            sock = pathlib.Path(tmp) / "headless-1.sock"
            sock.write_text("", encoding="utf-8")
            fake_proc = mock.MagicMock()
            fake_proc.pid = 7777
            fake_proc.poll.return_value = None
            fake_proc._bg_socket_path = sock
            with mock.patch.object(editor_step_kicad.os, "killpg", create=True) as killpg_mock:
                editor_step_kicad.close_editor(fake_proc)
            killpg_mock.assert_called_once_with(7777, signal.SIGTERM)
            self.assertFalse(sock.exists())


if __name__ == "__main__":
    unittest.main()
