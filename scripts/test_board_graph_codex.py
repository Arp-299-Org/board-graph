"""Isolated repeat-checkpoint and process-tree tests; no model, board, or network."""
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import board_graph_codex as codex


def completed(command, code):
    return {"type": "item.completed", "item": {"type": "command_execution", "command": command,
                                                 "status": "completed" if code == 0 else "failed", "exit_code": code}}


class RepeatGuardTests(unittest.TestCase):
    def test_failed_command_survives_intervening_inspection_and_resets_on_input_change_or_success(self):
        current = ["one"]
        guard = codex.RepeatGuard(None, 3, fingerprint=lambda root: current[0])
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("inspect", 0)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        current[0] = "two"
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("fail", 0)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("inspect", 0)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIn("3 failures of command sha256", guard.check(completed("fail", 1)))

    def test_change_and_revert_seen_between_failures_resets_the_count(self):
        current = ["one"]
        guard = codex.RepeatGuard(None, 3, fingerprint=lambda root: current[0])
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        current[0] = "two"
        self.assertIsNone(guard.check(completed("edit", 0)))
        current[0] = "one"
        self.assertIsNone(guard.check(completed("revert", 0)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIn("3 failures", guard.check(completed("fail", 1)))

    def test_unknown_command_result_refuses_to_claim_checkpoint_coverage(self):
        guard = codex.RepeatGuard(None, 3, fingerprint=lambda root: "x")
        with self.assertRaisesRegex(ValueError, "exit code"):
            guard.check({"type": "item.completed", "item": {"type": "command_execution", "command": "x"}})


class McpContainmentTests(unittest.TestCase):
    def inspect(self, outputs):
        responses = [subprocess.CompletedProcess([], 0, json.dumps(output).encode(), b"") for output in outputs]
        with mock.patch.object(codex.subprocess, "run", side_effect=responses) as run:
            switches = codex.mcp_restrictions("codex", pathlib.Path("."), {})
        return switches, run.call_args_list

    def test_disables_discovered_servers_and_rechecks(self):
        switches, calls = self.inspect([[{"name": "node_repl", "enabled": True},
                                         {"name": "living-text", "enabled": False}],
                                        [{"name": "node_repl", "enabled": False},
                                         {"name": "living-text", "enabled": False}]])
        self.assertEqual(switches[:6], ["--disable", "plugins", "--disable", "apps", "--disable", "remote_plugin"])
        self.assertIn("mcp_servers.node_repl.enabled=false", switches)
        self.assertIn("mcp_servers.living-text.enabled=false", switches)
        self.assertEqual(calls[1].args[0], ["codex", "mcp", "list", "--json", *switches])

    def test_rejects_enabled_unexpected_or_unsafe_servers(self):
        first = [{"name": "server", "enabled": True}]
        for outputs in ([first, first], [first, [{"name": "new", "enabled": False}]],
                        [[{"name": 'bad.name', "enabled": True}]]):
            with self.subTest(outputs=outputs), self.assertRaises(ValueError):
                self.inspect(outputs)

    def test_provider_never_starts_if_preflight_fails(self):
        with mock.patch.object(codex, "codex_cli", return_value=("codex", "codex-cli 0.167.0")), \
                mock.patch.object(codex, "mcp_restrictions", side_effect=ValueError("fixture")), \
                mock.patch.object(codex, "supervise") as supervise:
            result = codex.run(pathlib.Path("."), "", 1, "attempt")
        self.assertFalse(result["ok"])
        self.assertIn("containment preflight failed", result["reason"])
        supervise.assert_not_called()

    def test_provider_receives_the_verified_restrictions(self):
        switches = ["--disable", "plugins", "-c", "mcp_servers.node_repl.enabled=false"]
        with mock.patch.object(codex, "codex_cli", return_value=("codex", "codex-cli 0.167.0")), \
                mock.patch.object(codex, "mcp_restrictions", return_value=switches), \
                mock.patch.object(codex, "supervise", return_value={"ok": True}) as supervise:
            result = codex.run(pathlib.Path("."), "brief", 1, "attempt")
        self.assertTrue(result["ok"])
        command = supervise.call_args.args[0]
        self.assertEqual(command[:2], ["codex", "exec"])
        self.assertEqual(command[2:2 + len(switches)], switches)
        self.assertIn("--approve-for-me", command)
        self.assertNotIn("--sandbox", command)
        self.assertIn("sandbox_workspace_write.network_access=false", command)
        self.assertEqual(result["cli_version"], "codex-cli 0.167.0")


class FakeProcessTests(unittest.TestCase):
    """A fake provider emits the real JSONL shape and owns a real child process."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="bg-codex-guard-"))
        self.cleanup_allowed = False
        self.env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL="NUL" if os.name == "nt" else "/dev/null",
                        GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        self.git("init", "-q")
        (self.root / "source.txt").write_text("base\n", encoding="utf-8")
        (self.root / "fake_cli.py").write_text(
            'import json, os, pathlib, subprocess, sys, time\n'
            'pathlib.Path("logs").mkdir(exist_ok=True)\n'
            'if sys.argv[1] == "success":\n'
            '    pathlib.Path("logs/prompt.txt").write_bytes(sys.stdin.buffer.read())\n'
            '    print(json.dumps({"type":"thread.started", "thread_id":"fixture-thread"}), flush=True)\n'
            '    print(json.dumps({"type":"turn.completed", "usage":{"input_tokens":42}}), flush=True)\n'
            '    sys.exit(0)\n'
            'if sys.argv[1] == "success_child":\n'
            '    child = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(8)"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)\n'
            '    pathlib.Path("logs/child.pid").write_text(str(child.pid), encoding="ascii")\n'
            '    print(json.dumps({"type":"turn.completed", "usage":{"input_tokens":42}}), flush=True)\n'
            '    sys.exit(0)\n'
            'child = subprocess.Popen([sys.executable, "-B", "fake_child.py"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)\n'
            'pathlib.Path("logs/child.pid").write_text(str(child.pid), encoding="ascii")\n'
            'pathlib.Path("logs/provider.pid").write_text(str(os.getpid()), encoding="ascii")\n'
            'for _ in range(40):\n'
            '    if pathlib.Path("logs/grandchild.pid").exists(): break\n'
            '    time.sleep(.05)\n'
            'print(json.dumps({"type":"thread.started", "thread_id":"fixture-thread"}), flush=True)\n'
            'if sys.argv[1] == "repeat":\n'
            '    for command, code in [("fail",1),("inspect",0),("fail",1),("inspect",0),("fail",1)]:\n'
            '        print(json.dumps({"type":"item.completed","item":{"type":"command_execution","command":command,"exit_code":code,"status":"failed" if code else "completed"}}), flush=True)\n'
            'time.sleep(8)\n', encoding="utf-8")
        (self.root / "fake_child.py").write_text(
            'import os, pathlib, subprocess, sys, time\n'
            'child = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(8)"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
            'pathlib.Path("logs/grandchild.tmp").write_text(str(child.pid), encoding="ascii")\n'
            'pathlib.Path("logs/grandchild.tmp").replace("logs/grandchild.pid")\n'
            'time.sleep(8)\n', encoding="utf-8")
        self.git("add", "source.txt", "fake_cli.py", "fake_child.py")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def tearDown(self):
        if self.cleanup_allowed:
            shutil.rmtree(self.root, ignore_errors=True)

    def git(self, *args):
        result = subprocess.run(["git", *args], cwd=str(self.root), env=self.env, capture_output=True, check=False)
        if result.returncode:
            raise AssertionError(result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def assert_process_gone(self, label):
        pid = int((self.root / "logs" / f"{label}.pid").read_text(encoding="ascii"))
        if os.name == "nt":
            import ctypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = ctypes.c_void_p
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                self.assertEqual(ctypes.get_last_error(), 87)  # process no longer exists
                return
            try:
                code = ctypes.c_ulong()
                self.assertTrue(kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)))
                self.assertNotEqual(code.value, 259)  # STILL_ACTIVE
            finally:
                kernel.CloseHandle(ctypes.c_void_p(handle))
        else:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def assert_tree_gone(self):
        for label in ("provider", "child", "grandchild"):
            self.assert_process_gone(label)

    def shell_write(self, value):
        if os.name == "nt":
            command = ["cmd.exe", "/d", "/c", f"echo {value}>source.txt"]
        else:
            command = ["sh", "-c", f"printf '{value}\\n' > source.txt"]
        subprocess.run(command, cwd=str(self.root), env=self.env, check=True)

    def test_actual_source_content_changes_the_fingerprint_but_reports_do_not(self):
        first = codex.source_fingerprint(self.root)
        (self.root / "source.txt").write_text("first change\n", encoding="utf-8")
        second = codex.source_fingerprint(self.root)
        self.git("add", "source.txt")
        self.assertEqual(codex.source_fingerprint(self.root), second)
        self.shell_write("second change")
        third = codex.source_fingerprint(self.root)
        self.assertEqual(len({first, second, third}), 3)
        report = self.root / "board/reports/example/report.txt"
        report.parent.mkdir(parents=True)
        report.write_text("timestamp 1", encoding="utf-8")
        self.assertEqual(codex.source_fingerprint(self.root), third)
        report.write_text("timestamp 2", encoding="utf-8")
        self.assertEqual(codex.source_fingerprint(self.root), third)
        log = self.root / "logs" / "example.log"
        log.parent.mkdir()
        log.write_text("timestamp 1", encoding="utf-8")
        self.assertEqual(codex.source_fingerprint(self.root), third)
        log.write_text("timestamp 2", encoding="utf-8")
        self.assertEqual(codex.source_fingerprint(self.root), third)
        self.cleanup_allowed = True

    def test_guard_cache_uses_same_sized_shell_edits_and_ignores_staging(self):
        self.shell_write("versionA")
        size = (self.root / "source.txt").stat().st_size
        guard = codex.RepeatGuard(self.root, 3)
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.git("add", "source.txt")
        self.assertIsNone(guard.check(completed("inspect", 0)))
        self.assertIn("3 failures", guard.check(completed("fail", 1)))

        guard = codex.RepeatGuard(self.root, 3)
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.shell_write("versionB")
        self.assertEqual((self.root / "source.txt").stat().st_size, size)
        self.assertIsNone(guard.check(completed("inspect", 0)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIsNone(guard.check(completed("fail", 1)))
        self.assertIn("3 failures", guard.check(completed("fail", 1)))
        self.cleanup_allowed = True

    @unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups required")
    def test_repeat_checkpoint_stops_the_fake_provider_and_its_child(self):
        events = self.root / "logs" / "events.jsonl"
        events.parent.mkdir()
        started = time.monotonic()
        result = codex.supervise([sys.executable, "-B", "fake_cli.py", "repeat"], self.root, "", 0.2,
                                 self.env, event_path=events)
        elapsed = time.monotonic() - started
        self.assertFalse(result["ok"])
        self.assertIn("3 failures of command sha256", result["reason"])
        self.assertFalse(result["termination_unconfirmed"])
        self.assertEqual(result["thread_id"], "fixture-thread")
        self.assertEqual(len([json.loads(line) for line in events.read_text().splitlines()]), 6)
        self.assertLess(elapsed, 8, "fixture processes must be stopped before their eight-second natural exit")
        self.assert_tree_gone()
        self.cleanup_allowed = True

    @unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups required")
    def test_wall_stop_stops_the_fake_provider_and_its_child(self):
        result = codex.supervise([sys.executable, "-B", "fake_cli.py", "timeout"], self.root, "", 0.03, self.env)
        self.assertFalse(result["ok"])
        self.assertIn("wall stop", result["reason"])
        self.assertFalse(result["termination_unconfirmed"])
        self.assert_tree_gone()
        self.cleanup_allowed = True

    @unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups required")
    def test_interruption_stops_the_fake_provider_and_its_child(self):
        with mock.patch.object(codex.RepeatGuard, "check", side_effect=KeyboardInterrupt):
            result = codex.supervise([sys.executable, "-B", "fake_cli.py", "repeat"], self.root, "", 0.2, self.env)
        self.assertFalse(result["ok"])
        self.assertIn("interrupted", result["reason"])
        self.assertFalse(result["termination_unconfirmed"])
        self.assert_tree_gone()
        self.cleanup_allowed = True

    def test_success_preserves_prompt_and_provider_usage(self):
        result = codex.supervise([sys.executable, "-B", "fake_cli.py", "success"], self.root,
                                 "fixture prompt", 0.2, self.env)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["provider_usage"], result["tokens"]), ({"input_tokens": 42}, 42))
        self.assertEqual(codex.tokens_used(codex.usage_sum({"input_tokens": 40, "output_tokens": 1},
                                                           {"input_tokens": 1, "cached_input_tokens": 30})), 42)
        self.assertIsNone(codex.tokens_used(codex.usage_sum(None, None)))
        self.assertEqual((self.root / "logs" / "prompt.txt").read_text(), "fixture prompt")
        self.assertFalse(result["termination_unconfirmed"])
        self.cleanup_allowed = True

    def test_worker_stops_if_stream_thread_cannot_start(self):
        with mock.patch.object(codex.threading.Thread, "start", side_effect=RuntimeError("fixture thread failure")):
            result = codex.supervise([sys.executable, "-B", "fake_cli.py", "repeat"], self.root, "", 0.2, self.env)
        self.assertFalse(result["ok"])
        self.assertIn("fixture thread failure", result["reason"])
        self.assertFalse(result["termination_unconfirmed"])
        self.cleanup_allowed = True


if __name__ == "__main__":
    unittest.main()
