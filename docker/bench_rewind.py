#!/usr/bin/env python3
"""Rewind a one-machine board-graph benchmark repo to right before a card (or to a given seq) for fast in-line testing."""
from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import shutil
import sqlite3
import subprocess
import sys

REMOTE_PREFIXES = ("http://", "https://", "git@", "ssh://", "git://")


def _git(repo: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _sqlite_path(repo: pathlib.Path) -> pathlib.Path:
    site = repo / "tools" / "board_graph_site.json"
    if site.is_file():
        try:
            rel = json.loads(site.read_text(encoding="utf-8")).get("state_database")
            if isinstance(rel, str) and rel:
                return (repo / rel).resolve()
        except (OSError, ValueError):
            pass
    return (repo / "logs" / "board-graph" / "state.sqlite3").resolve()


def _resolve_target(conn: sqlite3.Connection, *, before_card: str | None, to_seq: int | None) -> tuple[dict, list[dict]]:
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT seq, at, node, outcome, target, record_name FROM transitions ORDER BY seq")]
    if not rows:
        raise ValueError("state database has no transitions")
    if to_seq is not None:
        match = next((r for r in rows if int(r["seq"]) == to_seq), None)
        if match is None:
            raise ValueError(f"seq {to_seq} not found in transitions")
        return match, [r for r in rows if int(r["seq"]) > to_seq]
    assert before_card
    match = next((r for r in rows if r["target"] == before_card), None)
    if match is None:
        raise ValueError(f"no transition targeting card {before_card!r} found")
    target_seq = int(match["seq"])
    return match, [r for r in rows if int(r["seq"]) > target_seq]


def _find_record_commit(repo: pathlib.Path, record_name: str | None) -> str:
    if not record_name:
        raise ValueError("target transition has no record_name to match in git history")
    rel = f"tools/board_graph_records/{record_name}"
    done = _git(repo, "log", "main", "--diff-filter=A", "--format=%H", "-n", "1", "--", rel, check=False)
    sha = done.stdout.strip()
    if done.returncode != 0 or not sha:
        raise ValueError(f"could not find git commit adding {rel} on main")
    return sha


def _is_local_remote(url: str) -> bool:
    clean = url.strip()
    if not clean or clean.startswith(REMOTE_PREFIXES):
        return False
    return pathlib.Path(clean).expanduser().exists()


def rewind_project(
    repo: pathlib.Path,
    *,
    before_card: str | None = None,
    to_seq: int | None = None,
    dry_run: bool = False,
    refresh_view: bool = True,
) -> dict:
    """Rewind `repo` (SQLite state, git main, local bare origin, and viewer) to a prior transition."""
    repo = repo.resolve()
    db_path = _sqlite_path(repo)
    if not db_path.is_file():
        raise ValueError(f"state database not found: {db_path}")
    conn = sqlite3.connect(str(db_path))
    try:
        target, removed = _resolve_target(conn, before_card=before_card, to_seq=to_seq)
    finally:
        conn.close()

    commit_sha = _find_record_commit(repo, target.get("record_name"))
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    branches = [
        b.strip()
        for b in _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").stdout.splitlines()
        if b.strip() and b.strip() != "main"
    ]
    stale_branches = [
        b for b in branches
        if _git(repo, "merge-base", "--is-ancestor", b, commit_sha, check=False).returncode != 0
    ]
    origin_res = _git(repo, "remote", "get-url", "origin", check=False)
    origin_url = origin_res.stdout.strip() if origin_res.returncode == 0 else ""
    can_push_origin = _is_local_remote(origin_url)

    plan = {
        "repo": str(repo),
        "target_seq": int(target["seq"]),
        "target_at": target["at"],
        "target_card": target["target"],
        "commit_sha": commit_sha,
        "previous_head": head_sha,
        "removed_transitions": len(removed),
        "stale_branches": stale_branches,
        "origin_pushed": False,
        "dry_run": dry_run,
    }
    if dry_run:
        return plan

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_db = db_path.with_name(f"{db_path.name}.pre-rewind-{ts}")
    shutil.copy2(db_path, backup_db)
    db_path.with_name(f"pre-rewind-{ts}.head").write_text(head_sha + "\n", encoding="utf-8")
    plan["backup_db"] = str(backup_db)

    removed_names = [r["record_name"] for r in removed if r.get("record_name")]
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            conn.execute("DELETE FROM transitions WHERE seq > ?", (int(target["seq"]),))
            conn.execute("DELETE FROM attempts WHERE started_at > ?", (target["at"],))
            conn.execute("DELETE FROM upkeep WHERE started_at > ?", (target["at"],))
            conn.execute("DELETE FROM checks WHERE at > ?", (target["at"],))
            conn.execute("DELETE FROM full_reads")
            for name in removed_names:
                conn.execute("DELETE FROM record_exports WHERE destination LIKE ?", (f"%{name}",))
    finally:
        conn.close()

    _git(repo, "checkout", "main")
    _git(repo, "reset", "--hard", commit_sha)
    _git(repo, "clean", "-fd", "-e", "logs/")
    for b in stale_branches:
        _git(repo, "branch", "-D", b, check=False)
    if can_push_origin:
        _git(repo, "push", "--force", "origin", "main")
        plan["origin_pushed"] = True

    if refresh_view:
        tool_root = pathlib.Path(__file__).resolve().parents[1]
        subprocess.run(
            [sys.executable, "-B", str(tool_root / "scripts" / "board_graph_cli.py"), "--project", str(repo), "view"],
            check=False,
            capture_output=True,
            text=True,
        )
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=pathlib.Path, required=True, help="Path to board-graph project repo")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--before-card", type=str, help="Rewind to the transition right before this card")
    group.add_argument("--to-seq", type=int, help="Rewind to this exact transition seq")
    parser.add_argument("--dry-run", action="store_true", help="Print rewind plan without modifying repo or DB")
    parser.add_argument("--no-view", action="store_true", help="Skip refreshing board-graph view")
    parser.add_argument("--json", action="store_true", help="Print JSON result")
    args = parser.parse_args(argv)
    try:
        result = rewind_project(
            args.project,
            before_card=args.before_card,
            to_seq=args.to_seq,
            dry_run=args.dry_run,
            refresh_view=not args.no_view,
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"bench_rewind: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        mode = "DRY-RUN" if result["dry_run"] else "REWOUND"
        print(
            f"{mode}: seq={result['target_seq']} (next card: {result['target_card']}) "
            f"commit={result['commit_sha'][:10]} removed={result['removed_transitions']} "
            f"origin_pushed={result['origin_pushed']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
