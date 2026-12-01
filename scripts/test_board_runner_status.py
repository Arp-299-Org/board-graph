#!/usr/bin/env python3
"""Tests for scripts/board_runner_status.py and serve /runner.json + SSE stamp."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_graph_hub  # noqa: E402
import board_graph_serve  # noqa: E402
import board_runner_status  # noqa: E402


class RunnerStatusTests(unittest.TestCase):
    def test_write_and_read_preserves_started_at_across_running_to_exited(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            with mock.patch.object(board_graph_serve, "notify", return_value=None) as notify_mock:
                running = board_runner_status.write_runner_status(
                    root, state="running", provider="claude", model="claude-opus-4-6", thinking="high", pid=4242, note="started",
                )
                self.assertEqual(running["state"], "running")
                self.assertEqual(running["provider"], "claude")
                self.assertEqual(running["model"], "claude-opus-4-6")
                self.assertEqual(running["thinking"], "high")
                self.assertEqual(running["pid"], 4242)
                self.assertIsNone(running["exit_code"])
                self.assertIsNotNone(running["started_at"])
                exited = board_runner_status.write_runner_status(
                    root, state="exited", exit_code=0, note="done",
                )
                self.assertEqual(notify_mock.call_count, 2)
            self.assertEqual(exited["state"], "exited")
            self.assertEqual(exited["provider"], "claude")
            self.assertEqual(exited["model"], "claude-opus-4-6")
            self.assertEqual(exited["thinking"], "high")
            self.assertEqual(exited["pid"], 4242)
            self.assertEqual(exited["started_at"], running["started_at"])
            self.assertEqual(exited["exit_code"], 0)
            self.assertIsNotNone(exited["ended_at"])
            disk = json.loads((root / "logs" / "board-graph" / "runner.json").read_text(encoding="utf-8"))
            self.assertEqual(disk, exited)

    def test_cli_writes_runner_json_and_stamps_detects_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            folder = root / "logs" / "board-graph"
            folder.mkdir(parents=True, exist_ok=True)
            runner_path = folder / "runner.json"
            before = board_graph_serve.stamps(folder, runner=runner_path)
            self.assertNotIn("runner", before)
            with mock.patch.object(board_graph_serve, "notify", return_value=None):
                rc = board_runner_status.main([
                    "--project", str(root), "--state", "exited",
                    "--provider", "codex", "--model", "gpt-5.4", "--thinking", "medium",
                    "--pid", "77", "--exit-code", "1", "--note", "oops",
                ])
            self.assertEqual(rc, 0)
            after = board_graph_serve.stamps(folder, runner=runner_path)
            self.assertGreater(after["runner"], 0)
            fetched = board_graph_hub._fetch_source_runner({"name": "vm1", "project": str(root)})
            self.assertEqual(fetched["state"], "exited")
            self.assertEqual(fetched["model"], "gpt-5.4")
            self.assertEqual(fetched["thinking"], "medium")
            self.assertEqual(fetched["exit_code"], 1)

    def test_live_serve_exposes_runner_json_and_emits_sse_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            folder = root / "logs" / "board-graph"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "view.json").write_text('{"project":"live-test"}\n', encoding="utf-8")
            httpd = board_graph_serve.server("127.0.0.1", 0, folder, repo_root=root)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{httpd.server_port}"
            try:
                open_local = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
                with open_local(f"{base_url}/runner.json", timeout=5) as resp:
                    self.assertEqual(json.loads(resp.read().decode("utf-8")), {"state": "unknown"})
                with open_local(f"{base_url}/events", timeout=5) as stream:
                    first_line = stream.readline().decode("utf-8").strip()
                    self.assertTrue(first_line.startswith("data: "))
                    initial_stamps = json.loads(first_line[len("data: "):])
                    self.assertNotIn("runner", initial_stamps)
                    stream.readline()
                    board_runner_status.write_runner_status(
                        root, state="exited", provider="claude", pid=99, exit_code=0,
                        note="finished", notify_url=base_url,
                    )
                    next_line = stream.readline().decode("utf-8").strip()
                    self.assertTrue(next_line.startswith("data: "))
                    updated_stamps = json.loads(next_line[len("data: "):])
                    self.assertIn("runner", updated_stamps)
                    self.assertGreater(updated_stamps["runner"], 0)
                with open_local(f"{base_url}/runner.json", timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload["state"], "exited")
                self.assertEqual(payload["provider"], "claude")
                self.assertEqual(payload["exit_code"], 0)
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
