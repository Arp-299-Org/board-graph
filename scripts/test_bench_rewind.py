#!/usr/bin/env python3
"""Unit tests for docker/bench_rewind.py."""
from __future__ import annotations

import io
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from types import SimpleNamespace
from unittest import mock

import board_review_inputs
import board_verify_prepare
import graph_pack

TOOL_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_ROOT / "docker"))
import bench_rewind  # noqa: E402


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


class BenchRewindTests(unittest.TestCase):
    def _make_repo(self, root: pathlib.Path, *, remote_url: str | None = None) -> tuple[pathlib.Path, pathlib.Path]:
        repo = root / "proj"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.name", "test")
        _git(repo, "config", "user.email", "test@local.invalid")
        (repo / ".gitignore").write_text("logs/\n", encoding="utf-8")
        rec_dir = repo / "tools" / "board_graph_records"
        rec_dir.mkdir(parents=True)
        db_dir = repo / "logs" / "board-graph"
        db_dir.mkdir(parents=True)
        db = db_dir / "state.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.executescript(
            """
            CREATE TABLE transitions (seq INTEGER PRIMARY KEY, at TEXT, track TEXT, node TEXT, outcome TEXT, target TEXT, actor TEXT, note TEXT, evidence_json TEXT, inputs_json TEXT, record_name TEXT);
            CREATE TABLE attempts (run_id TEXT PRIMARY KEY, node TEXT, action TEXT, inputs_json TEXT, started_at TEXT);
            CREATE TABLE upkeep (run_id TEXT PRIMARY KEY, node TEXT, why TEXT, started_at TEXT);
            CREATE TABLE checks (seq INTEGER PRIMARY KEY, at TEXT, commit_sha TEXT, run_id TEXT, event TEXT, passed INTEGER, open INTEGER, checks_json TEXT, note TEXT);
            CREATE TABLE record_exports (destination TEXT PRIMARY KEY, content TEXT);
            CREATE TABLE full_reads (machine TEXT PRIMARY KEY, at TEXT, view_json TEXT);
            """
        )
        rows = [
            (1, "2026-11-30T10:00:00+00:00", "board", "datasheets", "pass", "schematic", "agent:gemini", "ok", "[]", "{}", "01-datasheets-pass.json"),
            (2, "2026-11-30T10:05:00+00:00", "board", "schematic", "pass", "bom", "agent:gemini", "ok", "[]", "{}", "02-schematic-pass.json"),
            (3, "2026-11-30T10:06:00+00:00", "board", "bom", "pass", "models", "script:bom", "ok", "[]", "{}", "03-bom-pass.json"),
        ]
        for row in rows:
            conn.execute("INSERT INTO transitions VALUES (?,?,?,?,?,?,?,?,?,?,?)", row)
            conn.execute("INSERT INTO attempts VALUES (?,?,?,?,?)", (f"a{row[0]}", row[3], "a", "{}", row[1]))
            conn.execute("INSERT INTO record_exports VALUES (?,?)", (f"tools/board_graph_records/{row[10]}", "{}"))
            (rec_dir / row[10]).write_text("{}", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", f"Record {row[0]}")
        conn.commit()
        conn.close()
        if remote_url:
            _git(repo, "remote", "add", "origin", remote_url)
        else:
            bare = root / "origin.git"
            subprocess.check_call(["git", "init", "--bare", str(bare)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _git(repo, "remote", "add", "origin", str(bare))
            _git(repo, "push", "-u", "origin", "main")
        return repo, db

    def test_dry_run_and_rewind_before_card_updates_sqlite_git_and_local_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo, db = self._make_repo(root)
            _git(repo, "checkout", "-b", "feat/schematic")
            (repo / "extra.txt").write_text("temp", encoding="utf-8")
            _git(repo, "checkout", "main")

            dry = bench_rewind.rewind_project(repo, before_card="schematic", dry_run=True, refresh_view=False)
            self.assertEqual(dry["target_seq"], 1)
            self.assertEqual(dry["removed_transitions"], 2)
            self.assertTrue((repo / "extra.txt").is_file())

            res = bench_rewind.rewind_project(repo, before_card="schematic", dry_run=False, refresh_view=False)
            self.assertEqual(res["target_seq"], 1)
            self.assertTrue(res["origin_pushed"])
            self.assertTrue(pathlib.Path(res["backup_db"]).is_file())
            self.assertFalse((repo / "extra.txt").is_file())
            self.assertFalse((repo / "tools" / "board_graph_records" / "02-schematic-pass.json").exists())
            conn = sqlite3.connect(str(db))
            seqs = [r[0] for r in conn.execute("SELECT seq FROM transitions ORDER BY seq")]
            conn.close()
            self.assertEqual(seqs, [1])

    def test_refuses_to_force_push_remote_https_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo, _ = self._make_repo(root, remote_url="https://github.com/example/board.git")
            res = bench_rewind.rewind_project(repo, to_seq=1, dry_run=False, refresh_view=False)
            self.assertFalse(res["origin_pushed"])

    def test_failed_git_reset_leaves_database_and_backup_at_original_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, db = self._make_repo(pathlib.Path(tmp), remote_url="https://github.com/example/board.git")
            original = db.read_bytes()
            head = _git(repo, "rev-parse", "HEAD")
            real_git = bench_rewind._git

            def git_with_reset_failure(repo, *args, **kwargs):
                if args[0] == "reset":
                    raise subprocess.CalledProcessError(1, args)
                return real_git(repo, *args, **kwargs)

            with mock.patch.object(bench_rewind, "_git", side_effect=git_with_reset_failure):
                with self.assertRaises(subprocess.CalledProcessError):
                    bench_rewind.rewind_project(repo, to_seq=1, refresh_view=False)

            self.assertEqual(db.read_bytes(), original)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), head)
            backup, = db.parent.glob("state.sqlite3.pre-rewind-*")
            with closing(sqlite3.connect(backup)) as conn:
                self.assertEqual(conn.execute("SELECT seq FROM transitions ORDER BY seq").fetchall(), [(1,), (2,), (3,)])

    def test_failed_sqlite_write_restores_main_and_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo, db = self._make_repo(root)
            head = _git(repo, "rev-parse", "HEAD")
            target = _git(repo, "rev-parse", "HEAD~2")
            with closing(sqlite3.connect(db)) as conn:
                original = list(conn.iterdump())

            def fail_after_write(db_path, _target, _removed):
                self.assertEqual(_git(repo, "rev-parse", "HEAD"), target)
                with closing(sqlite3.connect(db_path)) as conn, conn:
                    conn.execute("DELETE FROM transitions WHERE seq > 1")
                raise sqlite3.OperationalError("injected SQLite write failure")

            with mock.patch.object(bench_rewind, "_truncate_state", side_effect=fail_after_write):
                with self.assertRaisesRegex(sqlite3.OperationalError, "injected SQLite write failure"):
                    bench_rewind.rewind_project(repo, to_seq=1, refresh_view=False)

            self.assertEqual(_git(repo, "branch", "--show-current"), "main")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), head)
            self.assertEqual(_git(root / "origin.git", "rev-parse", "main"), head)
            self.assertTrue((repo / "tools" / "board_graph_records" / "03-bom-pass.json").is_file())
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(list(conn.iterdump()), original)

    def test_fork_to_cli_rewinds_only_the_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo, db = self._make_repo(root)
            original = db.read_bytes()
            head = _git(repo, "rev-parse", "HEAD")
            fork = root / "fork"
            source_origin = root / "origin.git"
            fork_origin = root / "fork.origin.git"
            _git(repo, "remote", "set-url", "--push", "origin", str(source_origin))
            output = io.StringIO()
            args = ["--project", str(repo), "--fork-to", str(fork), "--to-seq", "1", "--no-view", "--json"]
            with redirect_stdout(output):
                self.assertEqual(bench_rewind.main([*args, "--dry-run"]), 0)
            self.assertFalse(fork.exists())
            self.assertFalse(fork_origin.exists())

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(bench_rewind.main(args), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(pathlib.Path(result["repo"]), fork.resolve())
            self.assertTrue(result["origin_pushed"])
            self.assertEqual(db.read_bytes(), original)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), head)
            self.assertEqual(_git(source_origin, "rev-parse", "main"), head)
            self.assertEqual(pathlib.Path(_git(repo, "remote", "get-url", "origin")), source_origin)
            self.assertEqual(pathlib.Path(_git(fork, "remote", "get-url", "origin")), fork_origin)
            self.assertEqual(pathlib.Path(_git(fork, "remote", "get-url", "--push", "origin")), fork_origin)
            self.assertEqual(_git(fork_origin, "rev-parse", "--is-bare-repository"), "true")
            self.assertEqual(_git(fork_origin, "rev-parse", "HEAD"), result["commit_sha"])
            self.assertEqual(_git(fork, "rev-parse", "HEAD"), result["commit_sha"])
            self.assertNotEqual(result["commit_sha"], head)
            with closing(sqlite3.connect(fork / db.relative_to(repo))) as conn:
                self.assertEqual(conn.execute("SELECT seq FROM transitions ORDER BY seq").fetchall(), [(1,)])
            self.assertEqual(list(db.parent.glob("*pre-rewind*")), [])

    def test_refresh_runs_view_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._make_repo(pathlib.Path(tmp), remote_url="https://github.com/example/board.git")
            run = subprocess.run

            def run_git_only(cmd, **kwargs):
                return run(cmd, **kwargs) if cmd[0] == "git" else subprocess.CompletedProcess(cmd, 0)

            with mock.patch.object(bench_rewind.subprocess, "run", side_effect=run_git_only) as called:
                bench_rewind.rewind_project(repo, to_seq=1)
            view_calls = [call.args[0] for call in called.call_args_list if call.args[0][0] != "git"]
            self.assertEqual(view_calls, [[
                sys.executable, "-B", str(TOOL_ROOT / "scripts" / "board_graph_cli.py"),
                "--project", str(repo.resolve()), "view", "snapshot",
            ]])

    def test_rewind_keeps_custom_state_outside_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, db = self._make_repo(pathlib.Path(tmp), remote_url="https://github.com/example/board.git")
            custom = repo / "custom state" / "state.sqlite3"
            custom.parent.mkdir()
            db.rename(custom)
            (repo / "tools" / "board_graph_site.json").write_text(json.dumps({
                "state_database": custom.relative_to(repo).as_posix(),
            }), encoding="utf-8")
            result = bench_rewind.rewind_project(repo, to_seq=1, refresh_view=False)
            self.assertTrue(pathlib.Path(result["backup_db"]).is_file())
            with closing(sqlite3.connect(custom)) as conn:
                self.assertEqual(conn.execute("SELECT seq FROM transitions ORDER BY seq").fetchall(), [(1,)])


class VerificationInputTests(unittest.TestCase):
    def test_footprints_view_tracks_mask_margin_and_model_link(self) -> None:
        board = '(kicad_pcb (footprint "lib:R" (solder_mask_margin 0.05) (model "old.step")))'
        digest = board_review_inputs.footprints_view(board)
        for before, after in (("0.05", "0.10"), ("old.step", "new.step")):
            with self.subTest(field=before):
                self.assertNotEqual(digest, board_review_inputs.footprints_view(board.replace(before, after)))

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = pathlib.Path(scratch.name)
        self.board = root / "bench.kicad_pcb"
        schematic = root / "bench.kicad_sch"
        self.board.write_text("(kicad_pcb)\n", encoding="utf-8")
        schematic.write_text("(kicad_sch)\n", encoding="utf-8")
        reports = root / "reports"
        self.desc = SimpleNamespace(root=root, path={"reports": reports}.__getitem__)
        self.src = reports / "board_checks"
        self.src.mkdir(parents=True)
        self.dest = reports / "verification" / "checks"
        check = {"check": "DRC", "ok": True, "detail": "zero findings", "report": "drc.json"}
        drc = b'{"violations": []}'
        (self.src / "drc.json").write_bytes(drc)
        val_inputs = board_verify_prepare.kicad_report_freshness.validation_inputs(self.desc, board_path=self.board)
        self.summary = {
            "pass": True,
            "checks": [check],
            "source_hashes": {
                "board_sha256": graph_pack.sha256(self.board.read_bytes()),
                "schematic_sha256": graph_pack.sha256(schematic.read_bytes()),
                "dru_sha256": "absent",
                "project_sha256": "absent",
            },
            "validation_inputs": val_inputs,
            "validation_sha256": board_verify_prepare.kicad_report_freshness.validation_digest(val_inputs),
            "report_sha256s": {"drc.json": graph_pack.sha256(drc)},
        }
        self.card_report = {"findings": []}

    def _reuse(self) -> bool:
        (self.src / "summary.json").write_text(json.dumps(self.summary), encoding="utf-8")
        (self.src / "board_checks.json").write_text(json.dumps(self.card_report), encoding="utf-8")
        with mock.patch.object(board_verify_prepare.run_board_checks, "standing", return_value=("", ["dirty"])):
            return board_verify_prepare._reuse_board_checks(self.desc, self.dest, self.board)

    def test_verify_reuses_reports_with_lowercase_source_hashes(self) -> None:
        self.assertTrue(self._reuse())
        self.assertTrue((self.dest / "drc.json").is_file())

    def test_verify_rejects_failed_or_incomplete_summary(self) -> None:
        valid = self.summary.copy()
        passing = self.summary["checks"]
        without_checks = {key: value for key, value in valid.items() if key != "checks"}
        for summary in (None, {**valid, "pass": None}, {**valid, "pass": False}, without_checks,
                        {**valid, "checks": []}, {**valid, "checks": [{**passing[0], "ok": False}]}):
            with self.subTest(summary=summary):
                self.summary = summary
                self.assertFalse(self._reuse())
                self.assertFalse(self.dest.exists())

    def test_verify_requires_zero_findings_and_all_card_reports(self) -> None:
        self.card_report["findings"] = ["DRC is incomplete"]
        self.assertFalse(self._reuse())
        self.card_report["findings"] = []
        for missing in ("missing.json", "../unrelated.json"):
            with self.subTest(report=missing):
                self.summary["checks"][0]["report"] = missing
                self.assertFalse(self._reuse())
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
