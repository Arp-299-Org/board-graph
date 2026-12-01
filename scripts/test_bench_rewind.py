#!/usr/bin/env python3
"""Unit tests for docker/bench_rewind.py."""
from __future__ import annotations

import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
