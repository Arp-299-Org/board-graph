#!/usr/bin/env python3
"""Unit tests for Linux headless Mode: ipc runner support across kicad_install, editor_step_kicad, routing providers, and routing_run."""
from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import pathlib
import sqlite3
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parent
KICAD_TOOLS_DIR = ROOT / "tools" / "kicad"
for _p in (SCRIPTS_DIR, KICAD_TOOLS_DIR, ROOT / "docker"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

sys.modules.setdefault("kipy", SimpleNamespace(KiCad=object))

import editor_step_kicad  # noqa: E402
import benchmark_report  # noqa: E402
import board_heal  # noqa: E402
import kicad_install  # noqa: E402
import kicad_ipc  # noqa: E402
import routing_run  # noqa: E402


class KicadInstallLinuxTests(unittest.TestCase):
    def test_linux_paths_and_env_overrides(self):
        with mock.patch.object(sys, "platform", "linux"):
            with mock.patch.dict(os.environ, {}, clear=False):
                for key in ("KICAD_CLI", "KICAD_PYTHON", "KICAD_SHARE"):
                    os.environ.pop(key, None)
                with mock.patch("shutil.which", return_value=None), mock.patch.object(pathlib.Path, "is_dir", return_value=False):
                    reloaded = importlib.reload(kicad_install)
                    self.assertEqual(reloaded.KICAD_CLI.as_posix(), "/usr/bin/kicad-cli")
                    self.assertEqual(reloaded.KICAD_PYTHON.as_posix(), "/usr/bin/python3")
                    self.assertEqual(reloaded.KICAD_SHARE.as_posix(), "/usr/share/kicad")
            with mock.patch.dict(
                os.environ,
                {
                    "KICAD_CLI": "/opt/kicad/bin/kicad-cli",
                    "KICAD_PYTHON": "/opt/kicad/bin/python3",
                },
                clear=False,
            ):
                reloaded = importlib.reload(kicad_install)
                self.assertEqual(reloaded.KICAD_CLI.as_posix(), "/opt/kicad/bin/kicad-cli")
                self.assertEqual(reloaded.KICAD_PYTHON.as_posix(), "/opt/kicad/bin/python3")
        importlib.reload(kicad_install)


class EditorStepKicadLinuxTests(unittest.TestCase):
    def test_lock_and_is_locked_toggle_write_bits_on_linux(self):
        with tempfile.TemporaryDirectory() as td:
            board = pathlib.Path(td) / "demo.kicad_pcb"
            board.write_text("(kicad_pcb)\n", encoding="utf-8")
            os.chmod(board, stat.S_IRUSR | stat.S_IWUSR)
            with mock.patch.object(editor_step_kicad.sys, "platform", "linux"):
                self.assertFalse(editor_step_kicad.is_locked(board))
                editor_step_kicad.lock(board, True)
                self.assertTrue(editor_step_kicad.is_locked(board))
                editor_step_kicad.lock(board, False)
                self.assertFalse(editor_step_kicad.is_locked(board))


class DrcCacheTests(unittest.TestCase):
    def test_cli_version_probes_the_launcher_binary_once_and_handles_errors(self):
        kicad_ipc._cli_version.cache_clear()
        self.addCleanup(kicad_ipc._cli_version.cache_clear)
        launcher = kicad_ipc.invoke_kicad_cli_path()
        executable = pathlib.Path("kicad-cli-nightly")
        with (
            mock.patch.object(kicad_install, "KICAD_CLI", executable),
            mock.patch.object(kicad_ipc.subprocess, "run", return_value=SimpleNamespace(stdout="10.99.0\n")) as probe,
        ):
            self.assertEqual(kicad_ipc._cli_version(launcher), "10.99.0")
            self.assertEqual(kicad_ipc._cli_version(launcher), "10.99.0")
            probe.assert_called_once_with([str(executable), "--version"], capture_output=True, text=True, check=True, timeout=10)
            probe.side_effect = FileNotFoundError
            self.assertEqual(kicad_ipc._cli_version(pathlib.Path("missing-cli")), "unknown")

    def test_cached_drc_report_separates_versions_at_the_same_cli_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cache_dir = root / "cache"
            cli_path = kicad_ipc.invoke_kicad_cli_path()
            report = {"violations": [], "unconnected_items": []}

            def write_report(command, **_kwargs):
                self.assertEqual(command[:2], [sys.executable, str(cli_path)])
                output = pathlib.Path(command[command.index("--output") + 1])
                output.write_text(json.dumps(report), encoding="utf-8")

            with (
                mock.patch.object(kicad_ipc, "_cli_version", return_value="10.99.0-first") as version,
                mock.patch.object(kicad_ipc.subprocess, "run", side_effect=write_report) as drc,
            ):
                args = (root, "demo", "(kicad_pcb)", cli_path)
                self.assertEqual(kicad_ipc.cached_drc_report(*args, cache_dir=cache_dir), report)
                first_keys = {entry.name for entry in cache_dir.glob("*.json")}
                self.assertEqual(len(first_keys), 1)

                version.return_value = "10.99.0-second"
                self.assertEqual(kicad_ipc.cached_drc_report(*args, cache_dir=cache_dir), report)
                second_keys = {entry.name for entry in cache_dir.glob("*.json")}
                self.assertEqual(len(second_keys - first_keys), 1)
                self.assertEqual(kicad_ipc.cached_drc_report(*args, cache_dir=cache_dir), report)

            self.assertEqual(version.call_args_list, [mock.call(cli_path)] * 3)
            self.assertEqual(drc.call_count, 2)

    def test_cached_drc_report_separates_nightly_binaries_with_the_same_version(self):
        kicad_ipc._cli_version.cache_clear()
        kicad_ipc._hash_cli_binary.cache_clear()
        self.addCleanup(kicad_ipc._cli_version.cache_clear)
        self.addCleanup(kicad_ipc._hash_cli_binary.cache_clear)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            binary = root / "kicad-cli-nightly"
            binary.write_bytes(b"first nightly")
            cache_dir = root / "cache"
            report = {"violations": [], "unconnected_items": []}
            args = (root, "demo", "(kicad_pcb)", kicad_ipc.invoke_kicad_cli_path())

            def run_cli(command, **_kwargs):
                if command == [str(binary), "--version"]:
                    return SimpleNamespace(stdout="10.99.0\n")
                output = pathlib.Path(command[command.index("--output") + 1])
                output.write_text(json.dumps(report), encoding="utf-8")

            with (
                mock.patch.object(kicad_install, "KICAD_CLI", binary),
                mock.patch.object(kicad_ipc.subprocess, "run", side_effect=run_cli) as run,
            ):
                self.assertEqual(kicad_ipc.cached_drc_report(*args, cache_dir=cache_dir), report)
                first_keys = set(cache_dir.glob("*.json"))
                self.assertEqual(len(first_keys), 1)
                binary.write_bytes(b"different nightly at the same path")
                self.assertEqual(kicad_ipc.cached_drc_report(*args, cache_dir=cache_dir), report)
                self.assertEqual(len(set(cache_dir.glob("*.json")) - first_keys), 1)
                self.assertEqual(kicad_ipc.cached_drc_report(*args, cache_dir=cache_dir), report)

            self.assertEqual(run.call_count, 3)  # One version probe and two DRC runs.
            self.assertEqual(kicad_ipc._hash_cli_binary.cache_info().hits, 1)
            self.assertEqual(kicad_ipc._cli_fingerprint(root / "missing-cli"), "unknown")


class RoutingLinuxTests(unittest.TestCase):
    def test_wrapper_and_prepare_host_support_linux_vm_and_kicad_ipc_python(self):
        args = argparse.Namespace(
            steps="~/steps",
            minutes=3,
            model=None,
            effort="low",
            provider=None,
            review_model=None,
            agent='eval "$TASK"',
        )
        with (
            mock.patch.object(routing_run.tool_paths, "is_external", return_value=True),
            mock.patch.object(routing_run, "TOOL_ROOT", pathlib.PurePosixPath("/opt/board-graph")),
        ):
            text = routing_run.wrapper(args, "abc", "/repo", "board/tasks", "c0ffee", tool_commit=None)
            self.assertIn("tool_tree=/opt/board-graph", text)
            self.assertIn("default_ipc_py=/opt/board-graph/.venv-kicad-ipc/bin/python", text)
            self.assertIn('ipc_python="${KICAD_IPC_PYTHON:-$default_ipc_py}"', text)
            self.assertIn('"$ipc_python" /opt/board-graph/scripts/editor_step.py', text)

        with (
            mock.patch.object(routing_run, "_external_tool_mode", return_value=False),
            mock.patch.object(routing_run.board_graph_tool, "load", return_value={"version": "0.43.0"}),
            mock.patch.object(routing_run.board_graph_tool, "differences", return_value=[]),
            mock.patch.object(routing_run, "git_in", side_effect=["abc123\n", ""]),
            mock.patch.object(routing_run.kicad_runner, "ensure_ipc_venv", return_value="/tmp/py") as ensure_mock,
        ):
            res = routing_run.prepare_host("abc123", "/tmp/tree")
        ensure_mock.assert_called_once()
        self.assertEqual(res["runner_commit"], "abc123")

    def test_default_claude_bin_and_poll_seconds_and_linux_vm_tools(self):
        import editor_step
        with mock.patch.dict(os.environ, {"BOARD_GRAPH_CLAUDE_BIN": "/opt/claude/bin/claude"}, clear=False):
            self.assertEqual(editor_step._default_claude_bin(), "/opt/claude/bin/claude")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOARD_GRAPH_CLAUDE_BIN", None)
            with mock.patch.object(editor_step.shutil, "which", return_value="/usr/local/bin/claude"):
                self.assertEqual(editor_step._default_claude_bin(), "/usr/local/bin/claude")
            with mock.patch.object(editor_step.shutil, "which", return_value=None):
                self.assertTrue(editor_step._default_claude_bin().endswith("claude"))

        self.assertEqual(routing_run.poll_seconds(), routing_run.POLL)

        bootstrap = ROOT / "docker" / "bootstrap_linux_vm.sh"
        self.assertTrue(bootstrap.is_file())
        self.assertNotIn(b"\r\n", bootstrap.read_bytes())
        self.assertIn("scripts/kicad-ipc-requirements.txt", bootstrap.read_text(encoding="utf-8"))
        runner_sh = ROOT / "docker" / "run_benchmark_agent.sh"
        self.assertTrue(runner_sh.is_file())
        self.assertNotIn(b"\r\n", runner_sh.read_bytes())
        runner_text = runner_sh.read_text(encoding="utf-8")
        self.assertIn("--model", runner_text)
        self.assertIn("--thinking", runner_text)

        base_df = ROOT / "docker" / "Dockerfile.kicad-nightly-base"
        app_df = ROOT / "docker" / "Dockerfile.nightly"
        pin_ref = ROOT / "docker" / "kicad-nightly-base.ref"
        smoke_wf = ROOT / ".github" / "workflows" / "linux-kicad-smoke.yml"
        refresh_wf = ROOT / ".github" / "workflows" / "refresh-kicad-nightly.yml"
        for p in (base_df, app_df, pin_ref, smoke_wf, refresh_wf):
            self.assertTrue(p.is_file(), f"missing {p}")
        self.assertIn("scripts/kicad-ipc-requirements.txt", base_df.read_text(encoding="utf-8"))
        app_text = app_df.read_text(encoding="utf-8")
        self.assertIn("ARG BASE_IMAGE=", app_text)
        self.assertIn("FROM ${BASE_IMAGE}", app_text)
        smoke_text = smoke_wf.read_text(encoding="utf-8")
        self.assertIn("docker/kicad-nightly-base.ref", smoke_text)
        self.assertIn("docker/Dockerfile.kicad-nightly-base", smoke_text)
        refresh_text = refresh_wf.read_text(encoding="utf-8")
        smoke_pos = refresh_text.find("docker run --rm board-graph-linux-nightly:candidate")
        push_pos = refresh_text.find("docker push")
        self.assertGreater(smoke_pos, 0)
        self.assertGreater(push_pos, smoke_pos, "refresh workflow must smoke-test before pushing to GHCR")

class BenchmarkReportTests(unittest.TestCase):
    def test_benchmark_summary_reports_return_loop_recovery_time(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "run"
            rec_dir = repo / "tools" / "board_graph_records"
            rec_dir.mkdir(parents=True)
            (rec_dir / "01.json").write_text(json.dumps({
                "at": "2026-11-27T10:00:00+00:00", "track": "board", "node": "inventory",
                "outcome": "pass", "target": "decisions", "actor": "script:baseline", "note": "ok",
                "evidence": [], "inputs": {},
            }), encoding="utf-8")
            (rec_dir / "02.json").write_text(json.dumps({
                "at": "2026-11-27T10:01:30+00:00", "track": "board", "node": "routing_batch",
                "outcome": "needs_lead", "target": "routing_batch", "actor": "agent:codex", "note": "blocked",
                "evidence": [], "inputs": {},
            }), encoding="utf-8")
            (rec_dir / "03.json").write_text(json.dumps({
                "at": "2026-11-27T10:01:40+00:00", "node": "routing_batch", "outcome": "returned",
                "target": "placement", "note": "revise placement",
            }), encoding="utf-8")
            (rec_dir / "04.json").write_text(json.dumps({
                "at": "2026-11-27T10:02:00+00:00", "node": "routing_batch", "outcome": "pass",
            }), encoding="utf-8")
            db_path = repo / "logs" / "board-graph" / "state.sqlite3"
            db_path.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("CREATE TABLE upkeep(run_id TEXT, node TEXT, why TEXT, started_at TEXT, finished_at TEXT)")
                conn.execute("CREATE TABLE attempts(started_at TEXT, finished_at TEXT, tokens INTEGER)")
                conn.execute("INSERT INTO upkeep VALUES('u1','inventory','start','2026-11-27T10:00:00+00:00','2026-11-27T10:00:05+00:00')")
                conn.execute("INSERT INTO attempts VALUES('2026-11-27T10:00:10+00:00','2026-11-27T10:01:10+00:00', 1200)")
                conn.commit()
            rdir = repo / "board" / "routing"
            rdir.mkdir(parents=True)
            (rdir / "run-12345678.jsonl").write_text(json.dumps({
                "summary": True,
                "timing": {"total_s": 20.0, "llm_s": 12.0, "tool_s": 3.0, "review_s": 4.0, "harness_s": 1.0, "refusal_s": 0.5, "thinking_tokens": 500},
                "tokens_total": {"input": 100, "output": 50, "cache_read": 0, "cache_write": 0},
                "refusals": {"by_reason": {"kicad_lay: drc_failed": {"count": 2}}},
            }) + "\n", encoding="utf-8")
            summary = benchmark_report.summarize_run("codex", repo)
            self.assertEqual(summary["wall_s"], 120.0)
            self.assertEqual(summary["needs_lead"], 1)
            self.assertEqual(summary["sqlite"]["upkeep_s"], 5.0)
            self.assertEqual(summary["routing"]["timing"]["llm_s"], 12.0)
            md = benchmark_report.format_markdown([summary])
            self.assertIn("12 / 3 / 4 / 0", md)
            self.assertIn("| codex |", md)
            self.assertIn("### codex friction and recovery", md)
            self.assertIn("(30.0s recovery time)", md)
            self.assertEqual(len(summary["friction"]["needs_lead"]), 1)
            loop, = summary["friction"]["return_loops"]
            self.assertEqual(loop["recovery_s"], 30.0)
            self.assertNotIn("wasted_s", loop)

    def test_benchmark_report_scans_root_routing_dir(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "run"
            rdir = repo / "routing" / "batch1"
            rdir.mkdir(parents=True)
            (rdir / "run-abcdef01.jsonl").write_text(json.dumps({
                "summary": True,
                "timing": {"total_s": 10.0, "llm_s": 6.0, "tool_s": 2.0, "review_s": 1.0, "harness_s": 1.0, "refusal_s": 0.0, "thinking_tokens": 100},
                "tokens_total": {"input": 50, "output": 25, "cache_read": 0, "cache_write": 0},
            }) + "\n", encoding="utf-8")
            summary = benchmark_report.summarize_run("r6", repo)
            self.assertEqual(summary["routing"]["timing"]["llm_s"], 6.0)

    def test_benchmark_self_heals_are_scoped_to_project_and_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "run"
            tool = root / "tool"
            rec_dir = repo / "tools" / "board_graph_records"
            rec_dir.mkdir(parents=True)
            started = "2026-11-27T10:00:00+00:00"
            (rec_dir / "01.json").write_text(json.dumps({"at": started, "node": "inventory"}), encoding="utf-8")
            dev = tool / "dev"
            dev.mkdir(parents=True)
            (dev / "tool_dev.py").touch()
            (dev / "tool_graph.json").write_text('{"nodes": []}', encoding="utf-8")
            for name, project, at in (
                ("current-heal", repo, "2026-11-27T10:05:00+00:00"),
                ("older-heal", repo, "2026-11-27T09:59:00+00:00"),
                ("other-project-heal", root / "other-run", "2026-11-27T10:04:00+00:00"),
            ):
                release = tool / "logs" / "tool-dev" / "releases" / name
                release.mkdir(parents=True)
                (release / "meta.json").write_text(json.dumps({
                    "mode": "heal", "board_project": str(project), "started_at": at,
                }), encoding="utf-8")
            for name, project in (("archived-heal", repo), ("unrelated-heal", root / "other-run")):
                release = root / "tool-dev" / "releases" / name
                release.mkdir(parents=True)
                (release / "meta.json").write_text(json.dumps({
                    "mode": "heal", "board_project": str(project), "started_at": "2026-11-27T10:20:00+00:00",
                }), encoding="utf-8")
            (root / "tool-dev" / "releases" / "unattributed-heal").mkdir()

            with mock.patch.object(board_heal.tool_paths, "TOOL_ROOT", tool):
                summary = benchmark_report.summarize_run("codex", repo)
                self.assertEqual(benchmark_report._self_heals(repo, "2026-11-27T10:10:00+00:00"), [])
            self.assertEqual(summary["friction"]["self_heals"], ["current-heal"])
            self.assertIn("- Self-heals: current-heal", benchmark_report.format_markdown([summary]))

            with mock.patch.object(benchmark_report, "tool_heal_summary", None):
                summary = benchmark_report.summarize_run("archive", repo)
            self.assertEqual(summary["friction"]["self_heals"], ["archived-heal"])

    def test_benchmark_parses_agent_log(self):
        with tempfile.TemporaryDirectory() as td:
            log = pathlib.Path(td) / "agy.log"
            log.write_text(
                json.dumps({"event": "step_update", "step_update": {"step_index": 4, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "duration_seconds": 42.5, "tool_info": {"parameters": {"CommandLine": "board-graph sync-pcb"}}}}) + "\n"
                + json.dumps({"event": "step_update", "step_update": {"step_index": 5, "state": "DONE", "step_type": "agent_response", "duration_seconds": 12.0}}) + "\n",
                encoding="utf-8",
            )
            parsed = benchmark_report.parse_agy_log(log)
            self.assertEqual(parsed["total_steps"], 2)
            self.assertEqual(parsed["slowest"][0]["step_index"], 4)
            self.assertEqual(parsed["slowest"][0]["seconds"], 42.5)


if __name__ == "__main__":
    unittest.main()
