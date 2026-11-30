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
            {"BOARD_GRAPH_HEADLESS_IPC": "1", "KICAD_API_SOCKET": "/tmp/kicad/h.sock"},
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
            with mock.patch.dict(os.environ, {"BOARD_GRAPH_HEADLESS_IPC": "1"}, clear=False), \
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

    def test_refuse_and_not_idle_skip_x11_in_headless_mode(self):
        with mock.patch.dict(os.environ, {"BOARD_GRAPH_HEADLESS_IPC": "1"}, clear=False), \
             mock.patch.object(editor_step_kicad.subprocess, "run") as run_mock:
            editor_step_kicad.refuse_if_editor_running()
            run_mock.assert_not_called()

        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_board = mock.MagicMock()
        fake_kipy = mock.MagicMock()
        fake_kipy.KiCad.return_value.get_board.return_value = fake_board
        pcb = pathlib.Path("/tmp/demo.kicad_pcb")
        with mock.patch.dict(os.environ, {"BOARD_GRAPH_HEADLESS_IPC": "1"}, clear=False), \
             mock.patch.dict(sys.modules, {"kipy": fake_kipy}), \
             mock.patch.object(editor_step_kicad, "held_board", return_value=pcb), \
             mock.patch.object(editor_step_kicad, "same_board", return_value=True):
            self.assertEqual(editor_step_kicad.not_idle(fake_proc, "ipc:///tmp/kicad/h.sock", pcb), "")
            fake_board.get_enabled_layers.assert_called_once()
            fake_board.get_active_layer.assert_not_called()

    def test_wait_ready_falls_back_from_get_active_layer_in_headless_mode(self):
        fake_board = mock.MagicMock()
        fake_board.get_active_layer.side_effect = RuntimeError("GetActiveLayer is not available in headless mode")
        kb = object.__new__(kicad_ipc.KipyBoard)
        kb.board = fake_board
        with mock.patch.dict(os.environ, {}, clear=True):
            kb.wait_ready()
        fake_board.get_enabled_layers.assert_called_once()

    def test_lay_and_edit_connect_with_socket_bypass_linux_screen(self):
        fake_route = mock.MagicMock()
        fake_route.board = mock.MagicMock()
        with mock.patch.object(kicad_ipc, "pick_editor", side_effect=AssertionError("should not call pick_editor")), \
             mock.patch.object(kicad_ipc, "KipyBoard", return_value=fake_route) as kb_mock, \
             mock.patch.object(kicad_lay.KipyLayBoard, "_init_caches", return_value=None):
            lay_board = kicad_lay.KipyLayBoard(socket_path="/tmp/kicad/h.sock")
            self.assertIs(lay_board.board, fake_route.board)
            kb_mock.assert_called_once_with(socket_path="ipc:///tmp/kicad/h.sock")

        fake_edit_board = mock.MagicMock()
        with mock.patch.object(kicad_ipc, "pick_editor", side_effect=AssertionError("should not call pick_editor")), \
             mock.patch.object(kicad_edit, "KipyEditBoard", return_value=fake_edit_board) as keb_mock:
            got = kicad_edit.connect(None, socket_path="/tmp/kicad/h.sock")
            self.assertIs(got, fake_edit_board)
            keb_mock.assert_called_once_with(socket_path="ipc:///tmp/kicad/h.sock")


if __name__ == "__main__":
    unittest.main()
