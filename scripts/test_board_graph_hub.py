#!/usr/bin/env python3
"""Tests for board-graph Hub multi-run server, SSE updates, and tool_paths.tool_status."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import board_graph_cli  # noqa: E402
import board_graph_hub  # noqa: E402
import board_graph_serve  # noqa: E402
import tool_paths  # noqa: E402


def _open(target, timeout=5):
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(target, timeout=timeout)


class BoardGraphHubTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _make_sample_view(self, name: str, pos: str = "schematic") -> dict:
        return {
            "project": name,
            "tool": {"version": "0.34.0", "branch": f"exp/{name}", "commit": "abc1234", "ahead": 1, "dirty": False,
                     "commits_ahead": [{"sha": "abc1234", "subject": "Fix preflight"}]},
            "graph": {
                "nodes": [
                    {"id": "inventory", "track": "board", "label": "Inventory", "who": "auto", "task": "Read files"},
                    {"id": "schematic", "track": "board", "label": "Schematic", "who": "agent", "task": "Draw sch"},
                ],
            },
            "where": {
                "tracks": [{
                    "id": "board",
                    "position": pos,
                    "transitions": [{"seq": 1, "node": "inventory", "outcome": "pass", "target": pos,
                                     "actor": "script:baseline", "note": "ok", "at": "2026-11-27T12:00:00+00:00"}],
                }],
            },
            "state": {
                "tracks": {"board": {"position": pos}},
                "nodes": {
                    "inventory": {"status": "passed", "last": {"outcome": "pass", "actor": "script:baseline", "note": "ok"}},
                    "schematic": {"status": "current", "attempt": {"by": f"agent:{name}", "since": "now", "note": "working"}},
                },
            },
        }

    def test_hub_serves_http_and_local_project_sources_with_sse(self) -> None:
        remote_dir = self.root / "remote_view"
        remote_dir.mkdir()
        (remote_dir / "index.html").write_text("<p>child</p>", encoding="utf-8")
        (remote_dir / "view.json").write_text(json.dumps(self._make_sample_view("Claude", "schematic")), encoding="utf-8")
        child = board_graph_serve.server("127.0.0.1", 0, remote_dir)
        threading.Thread(target=child.serve_forever, daemon=True).start()
        self.addCleanup(child.server_close)
        self.addCleanup(child.shutdown)
        child_url = f"http://127.0.0.1:{child.server_address[1]}"

        local_proj = self.root / "local_proj"
        (local_proj / "tools" / "board_graph_view").mkdir(parents=True)
        (local_proj / "tools" / "board_graph_view" / "view.json").write_text(
            json.dumps(self._make_sample_view("LocalBoard", "inventory")), encoding="utf-8"
        )

        sources = [
            board_graph_hub.parse_source_spec(f"claude={child_url}"),
            board_graph_hub.parse_source_spec(f"local={local_proj}", is_project=True),
            board_graph_hub.parse_source_spec("down=http://127.0.0.1:9"),
        ]
        listeners = board_graph_hub.HubListeners()
        stop_event = threading.Event()
        board_graph_hub._start_source_watchers(sources, listeners, stop_event)
        hub = board_graph_hub.HubServer(("127.0.0.1", 0), sources, listeners)
        threading.Thread(target=hub.serve_forever, daemon=True).start()
        self.addCleanup(hub.server_close)
        self.addCleanup(hub.shutdown)
        self.addCleanup(stop_event.set)
        hub_url = f"http://127.0.0.1:{hub.server_port}"

        with _open(f"{hub_url}/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("board-graph Hub", resp.read().decode("utf-8"))

        with _open(f"{hub_url}/api/summary", timeout=5) as resp:
            summary = json.loads(resp.read().decode("utf-8"))
        by_name = {row["name"]: row for row in summary["sources"]}
        self.assertTrue(by_name["claude"]["online"])
        self.assertEqual(by_name["claude"]["position"], "schematic")
        self.assertEqual(by_name["claude"]["working"], "agent:Claude")
        self.assertEqual(by_name["claude"]["tool"]["ahead"], 1)
        self.assertTrue(by_name["local"]["online"])
        self.assertEqual(by_name["local"]["position"], "inventory")
        self.assertFalse(by_name["down"]["online"])

        with _open(f"{hub_url}/api/source/claude/view.json", timeout=5) as resp:
            proxied = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(proxied["project"], "Claude")

        stream = _open(f"{hub_url}/events", timeout=5)
        self.addCleanup(stream.close)
        first_line = stream.readline().decode("utf-8")
        self.assertTrue(first_line.startswith("data: "), first_line)

    def test_tool_status_reads_branch_and_ahead_commits(self) -> None:
        repo = self.root / "tool_repo"
        (repo / "tools").mkdir(parents=True)
        (repo / "tools" / "board_graph_tool.json").write_text('{"version": "0.34.0"}\n', encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@local.invalid"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "Base commit"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "-b", "exp/test"], check=True, capture_output=True)
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "Self heal fix"], check=True, capture_output=True)

        st = tool_paths.tool_status(repo)
        self.assertEqual(st["version"], "0.34.0")
        self.assertEqual(st["branch"], "exp/test")
        self.assertEqual(st["ahead"], 1)
        self.assertEqual(st["commits_ahead"][0]["subject"], "Self heal fix")

    def test_hub_subcommand_registered_in_cli(self) -> None:
        self.assertEqual(board_graph_cli.SUBCOMMANDS["hub"], "scripts/board_graph_hub.py")

    def test_hub_models_and_live_pcb_fallback_to_artifact_png(self) -> None:
        from unittest import mock
        proj = self.root / "remote_proj"
        (proj / "board" / "reports").mkdir(parents=True)
        empty_steps = self.root / "empty_steps"
        empty_steps.mkdir()
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        (proj / "board" / "reports" / "front.png").write_bytes(png_bytes)
        view_dir = proj / "tools" / "board_graph_view"
        view_dir.mkdir(parents=True)
        (view_dir / "index.html").write_text("<p>v</p>", encoding="utf-8")
        view = self._make_sample_view("Alpha", "routing_batch")
        view["model"] = "model-from-view"
        view["artifacts"] = {
            "cards": {
                "routing_batch": {
                    "items": [{"path": "board/reports/front.png", "label": "Front copper", "exists": True, "kind": "image"}]
                }
            }
        }
        (view_dir / "view.json").write_text(json.dumps(view), encoding="utf-8")
        patcher = mock.patch.object(board_graph_serve.SITE, "steps", str(empty_steps))
        patcher.start()
        self.addCleanup(patcher.stop)
        child = board_graph_serve.server("127.0.0.1", 0, view_dir, repo_root=proj)
        threading.Thread(target=child.serve_forever, daemon=True).start()
        self.addCleanup(child.server_close)
        self.addCleanup(child.shutdown)
        child_url = f"http://127.0.0.1:{child.server_address[1]}"

        args = board_graph_hub.parse_args(["--source", f"alpha={child_url}", "--model", "alpha=gpt-6.2-sol"])
        sources = board_graph_hub.load_sources(args)
        listeners = board_graph_hub.HubListeners()
        hub = board_graph_hub.HubServer(("127.0.0.1", 0), sources, listeners)
        threading.Thread(target=hub.serve_forever, daemon=True).start()
        self.addCleanup(hub.server_close)
        self.addCleanup(hub.shutdown)
        hub_url = f"http://127.0.0.1:{hub.server_port}"

        with _open(f"{hub_url}/api/summary", timeout=5) as resp:
            summary = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(summary["default_scope"], "auto")
        row = summary["sources"][0]
        self.assertEqual(row["model"], "gpt-6.2-sol")
        self.assertEqual(row["preview_images"][0]["path"], "board/reports/front.png")
        with _open(f"{hub_url}/api/source/alpha/live-pcb.png", timeout=5) as resp:
            self.assertEqual(resp.read(), png_bytes)
        with _open(f"{hub_url}/api/source/alpha/files/board/reports/front.png", timeout=5) as resp:
            self.assertEqual(resp.read(), png_bytes)
        (proj / "board" / "DECISIONS.md").write_bytes(b"# Board decisions\n\n- Keep 32 x 35 mm.\n")
        with _open(f"{hub_url}/api/source/alpha/files/board/DECISIONS.md?raw=1", timeout=5) as resp:
            self.assertEqual(resp.read().decode("utf-8"), "# Board decisions\n\n- Keep 32 x 35 mm.\n")

    def test_seed_exclusions_and_library_findings_when_exclusions_missing(self) -> None:
        import types
        import board_graph_actions
        (self.root / "board").mkdir()
        (self.root / "board" / "board.json").write_text(
            '{"drc_exclusions": "board/reports/documented-drc-exclusions.json"}\n', encoding="utf-8"
        )
        board_graph_cli._seed_exclusions_file(self.root)
        seeded = self.root / "board" / "reports" / "documented-drc-exclusions.json"
        self.assertTrue(seeded.is_file())
        self.assertEqual(json.loads(seeded.read_text(encoding="utf-8")), {"accepted_warning_refs": []})

        other = self.root / "no_excl"
        (other / "board").mkdir(parents=True)
        (other / "board" / "fp-lib-table").write_text("(fp_lib_table)\n", encoding="utf-8")
        proj = types.SimpleNamespace(
            root=other,
            project_file={"board": {"design_settings": {}}},
            fps={},
            library={},
        )
        findings, detail = board_graph_actions.library_findings(proj)
        self.assertFalse(any("documented-drc-exclusions.json" in f for f in findings), findings)
        self.assertEqual(detail["accepted_mismatches"], [])

    def test_hub_timing_and_started_at_override_plus_view_run_timing(self) -> None:
        import types
        import board_graph_view

        view_dir = self.root / "timed_view"
        view_dir.mkdir()
        (view_dir / "index.html").write_text("<p>t</p>", encoding="utf-8")
        v_done = self._make_sample_view("CodexDone", "quote")
        v_done["autonomy"] = {"mode": "delegated", "until": "quote_files"}
        v_done["where"]["tracks"][0]["transitions"] = [
            {"seq": 15, "node": "quote_files", "outcome": "pass", "target": "quote",
             "actor": "agent:codex", "note": "ok", "at": "2026-11-27T20:06:05+00:00"}
        ]
        (view_dir / "view.json").write_text(json.dumps(v_done), encoding="utf-8")
        child = board_graph_serve.server("127.0.0.1", 0, view_dir)
        threading.Thread(target=child.serve_forever, daemon=True).start()
        self.addCleanup(child.server_close)
        self.addCleanup(child.shutdown)

        running_proj = self.root / "running_proj"
        (running_proj / "tools" / "board_graph_view").mkdir(parents=True)
        v_run = self._make_sample_view("ClaudeRun", "routing_batch")
        (running_proj / "tools" / "board_graph_view" / "view.json").write_text(json.dumps(v_run), encoding="utf-8")

        args = board_graph_hub.parse_args([
            "--source", f"codex=http://127.0.0.1:{child.server_address[1]}",
            "--project", f"claude={running_proj}",
            "--started-at", "codex=2026-11-27T19:25:54+00:00",
        ])
        sources = board_graph_hub.load_sources(args)
        hub = board_graph_hub.HubServer(("127.0.0.1", 0), sources, board_graph_hub.HubListeners())
        threading.Thread(target=hub.serve_forever, daemon=True).start()
        self.addCleanup(hub.server_close)
        self.addCleanup(hub.shutdown)
        with _open(f"http://127.0.0.1:{hub.server_port}/api/summary", timeout=5) as resp:
            by_name = {r["name"]: r for r in json.loads(resp.read().decode("utf-8"))["sources"]}
        self.assertEqual(by_name["codex"]["timing"], {
            "started_at": "2026-11-27T19:25:54+00:00",
            "finished_at": "2026-11-27T20:06:05+00:00",
            "running": False,
        })
        self.assertTrue(by_name["claude"]["timing"]["running"])
        self.assertEqual(by_name["claude"]["timing"]["started_at"], "2026-11-27T12:00:00+00:00")

        fake_graph = types.SimpleNamespace(
            data={"autonomy": {"mode": "delegated", "until": "quote_files",
                               "authorized_by": "owner", "reason": "test"}},
            tracks={"board": {}},
        )
        fake_state = types.SimpleNamespace(
            transitions=lambda track: [
                {"node": "inventory", "outcome": "pass", "at": "2026-11-27T19:25:55+00:00"},
                {"node": "quote_files", "outcome": "pass", "at": "2026-11-27T20:05:00+00:00"},
            ],
            attempts=lambda: [{"started_at": "2026-11-27T19:25:54+00:00"}],
            position=lambda g, t: "quote",
        )
        rt = board_graph_view.run_timing(fake_graph, fake_state)
        self.assertEqual(rt, {"started_at": "2026-11-27T19:25:54+00:00",
                              "finished_at": "2026-11-27T20:05:00+00:00", "running": False})

    def test_inline_scripts_pass_js_syntax_check(self) -> None:
        import re
        import shutil

        node = shutil.which("node")
        if not node:
            self.skipTest("node not on PATH")
        index_html = (REPO_ROOT / "tools" / "board_graph_view" / "index.html").read_text(encoding="utf-8")
        for label, html in (("hub", board_graph_hub.HUB_HTML), ("index", index_html)):
            match = re.search(r"<script>(.*?)</script>", html, re.S)
            self.assertIsNotNone(match, f"missing <script> in {label}")
            js_file = self.root / f"{label}.js"
            js_file.write_text(match.group(1), encoding="utf-8")
            done = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 0, f"{label} JS syntax error:\n{done.stderr}")

    def test_preview_images_prioritize_routed_views_and_dedupe_basenames(self) -> None:
        view = {
            "artifacts": {
                "cards": {
                    "placement": {"items": [
                        {"path": "board/reports/placement/render/front_copper.png", "exists": True, "label": "Unrouted front"},
                        {"path": "board/reports/placement/render/3d_top.png", "exists": True, "label": "Unrouted 3d"},
                    ]},
                    "routing_batch": {"items": [
                        {"path": "board/reports/routing_batch/back_copper_only.png", "exists": True, "label": "Back only"},
                        {"path": "board/reports/routing_batch/3d_top.png", "exists": True, "label": "Old routed 3d"},
                    ]},
                    "visual_review": {"items": [
                        {"path": "board/reports/visual_review/front_copper.png", "exists": True, "label": "Final front"},
                        {"path": "board/reports/visual_review/3d_bottom.png", "exists": True, "label": "Final 3d bottom"},
                        {"path": "board/reports/visual_review/3d_top.png", "exists": True, "label": "Final 3d top"},
                    ]},
                }
            }
        }
        items = board_graph_hub._collect_preview_images("src", view)
        paths = [i["path"] for i in items]
        self.assertEqual(paths, [
            "board/reports/visual_review/3d_top.png",
            "board/reports/visual_review/3d_bottom.png",
            "board/reports/visual_review/front_copper.png",
            "board/reports/routing_batch/back_copper_only.png",
        ])
        pre_routing = {"artifacts": {"cards": {"placement": view["artifacts"]["cards"]["placement"]}}}
        self.assertEqual(
            [i["path"] for i in board_graph_hub._collect_preview_images("src", pre_routing)],
            ["board/reports/placement/render/3d_top.png", "board/reports/placement/render/front_copper.png"],
        )

    def test_hub_summary_exposes_tool_heal_and_local_tool_dev(self) -> None:
        fake_heal = {
            "available": True, "version": "fix-demo", "mode": "heal", "from_card": "routing_batch",
            "active": True, "position": "implement", "done": False, "passed_count": 1, "total_count": 6,
            "working": "agent:neon", "blocked_outcome": None, "blocked_node": None,
            "dirty": True, "ahead": 0, "commits_ahead": [], "tool_code_current": False,
            "gate_ok": False, "gate_reason": "uncommitted edits",
            "cards": [{"id": "triage", "label": "Triage", "who": "agent", "status": "passed"}],
        }
        view_dir = self.root / "proj" / "tools" / "board_graph_view"
        view_dir.mkdir(parents=True)
        v = self._make_sample_view("Beta", "routing_batch")
        v["tool_heal"] = fake_heal
        (view_dir / "view.json").write_text(json.dumps(v), encoding="utf-8")
        src = board_graph_hub.parse_source_spec(f"beta={self.root / 'proj'}", is_project=True)
        with mock.patch.object(board_graph_hub.board_heal, "tool_heal_summary", return_value=fake_heal):
            hub = board_graph_hub.HubServer(("127.0.0.1", 0), [src], board_graph_hub.HubListeners(), tool_dev_dir=REPO_ROOT)
            threading.Thread(target=hub.serve_forever, daemon=True).start()
            self.addCleanup(hub.server_close)
            self.addCleanup(hub.shutdown)
            with _open(f"http://127.0.0.1:{hub.server_port}/api/summary", timeout=5) as resp:
                summary = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(summary["local_tool_heal"]["version"], "fix-demo")
        self.assertEqual(summary["sources"][0]["tool_heal"]["passed_count"], 1)

    def test_hub_page_renders_collapsed_verified_heal_and_runner_status(self) -> None:
        html = board_graph_hub.HUB_HTML
        for token in ("isHealInProgress", "runnerPillHtml", "Retrying (", "verified", "6-Card Summary"):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main()
