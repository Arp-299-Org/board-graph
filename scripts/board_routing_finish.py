#!/usr/bin/env python3
"""Post-routing finish: clean temp files, run copper diff, render views, and check track craft."""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_copper_diff  # noqa: E402
import board_description  # noqa: E402
import routing_evidence  # noqa: E402
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

TOOL_ROOT = tool_paths.TOOL_ROOT


def clean_review_temps(board_dir: pathlib.Path) -> list[str]:
    """Remove leftover .review-*.kicad_pcb / .review-*.kicad_pro temp files in board_dir."""
    removed: list[str] = []
    for pattern in (".review-*.kicad_pcb", ".review-*.kicad_pro"):
        for path in sorted(board_dir.glob(pattern)):
            if path.is_file():
                path.unlink()
                removed.append(path.name)
    return removed


def infer_nets_from_tasks(task_dir: pathlib.Path) -> list[str]:
    """Extract sorted unique net names declared in a routing task folder."""
    nets: set[str] = set()
    for path in sorted(task_dir.glob("*.txt")):
        text = path.read_text(encoding="utf-8")
        for _, _, net in routing_evidence.parse_task_connections(text):
            nets.add(net.lstrip("/"))
        for pour in routing_evidence.parse_task_pours(text):
            nets.add(pour["net"].lstrip("/"))
    return sorted(nets)


def infer_added_nets(base_ref: str, board_path: pathlib.Path) -> list[str]:
    """Infer nets that gained copper relative to base_ref."""
    old_items = board_copper_diff.items(board_copper_diff.read_board(base_ref))
    new_items = board_copper_diff.items(board_path.read_text(encoding="utf-8"))
    added = []
    for key, vals in new_items.items():
        if key[0] == "net" and key[1] and (vals - old_items.get(key, set())):
            added.append(key[1])
    return sorted(set(added))


def resolve_base_ref(base_ref: str, board_path: pathlib.Path, root: pathlib.Path) -> str:
    """Resolve --base, falling back from origin/main to the pre-routing commit on single-branch builds."""
    if pathlib.Path(base_ref).is_file():
        return base_ref
    try:
        board_rel = board_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return base_ref
    has_base = subprocess.run(
        ["git", "cat-file", "-e", f"{base_ref}:{board_rel}"],
        cwd=str(root), capture_output=True, text=True, check=False,
    )
    if has_base.returncode == 0:
        return base_ref
    if base_ref != "origin/main":
        return base_ref
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", board_rel],
        cwd=str(root), capture_output=True, text=True, check=False,
    )
    fallback: str | None = None
    if status.returncode == 0 and status.stdout.strip():
        has_head = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{board_rel}"],
            cwd=str(root), capture_output=True, text=True, check=False,
        )
        if has_head.returncode == 0:
            fallback = "HEAD"
    if fallback is None:
        rev = subprocess.run(
            ["git", "rev-list", "--max-count=2", "HEAD", "--", board_rel],
            cwd=str(root), capture_output=True, text=True, check=False,
        )
        commits = [line.strip() for line in rev.stdout.splitlines() if line.strip()] if rev.returncode == 0 else []
        if len(commits) >= 2:
            fallback = commits[1]
        elif commits:
            fallback = commits[0]
    if fallback:
        print(
            f"routing-finish: {base_ref} does not contain {board_rel}; using {fallback[:12]} as --base",
            file=sys.stderr,
        )
        return fallback
    return base_ref


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", type=pathlib.Path, help="Input .kicad_pcb file")
    parser.add_argument("--base", default="origin/main", help="Git ref or board file for copper diff (default: origin/main)")
    parser.add_argument("--nets", help="Comma-separated batch nets for board_copper_diff.py")
    parser.add_argument("--tasks", type=pathlib.Path, help="Routing task folder to infer batch nets from")
    parser.add_argument("--fix", action="append", default=[], help="Declared repair net/part=reason (forwarded to board_copper_diff.py)")
    parser.add_argument("--render-dir", type=pathlib.Path, help="Output folder for post-route renders")
    parser.add_argument("--diff-json", type=pathlib.Path, help="Output JSON path for copper diff")
    parser.add_argument("--quality", choices=("basic", "high"), default="basic")
    parser.add_argument("--no-render", action="store_true", help="Skip 2D/3D board view rendering")
    parser.add_argument("--no-track-craft", action="store_true", help="Skip board_track_craft.py check")
    board_description.add_argument(parser)
    args = parser.parse_args(argv)

    root = tool_paths.project_root()
    desc = board_description.load(args.board_description, root=root) if args.board_description else board_description.load(root=root)
    board = (args.board or desc.path("pcb")).resolve()
    base_ref = resolve_base_ref(args.base, board, root)
    render_dir = (args.render_dir or (desc.path("reports") / "routing")).resolve()
    diff_json = (args.diff_json or (render_dir / "copper_diff.json")).resolve()

    cleaned = clean_review_temps(board.parent)

    nets_arg = args.nets
    if not nets_arg and args.tasks:
        nets_arg = ",".join(infer_nets_from_tasks(args.tasks.resolve()))
    if not nets_arg:
        try:
            nets_arg = ",".join(infer_added_nets(base_ref, board))
        except Exception as exc:
            print(f"error: could not infer --nets from {base_ref}: {exc}", file=sys.stderr)
            return 1

    diff_json.parent.mkdir(parents=True, exist_ok=True)
    diff_cmd = [
        sys.executable, "-B", str(TOOL_ROOT / "scripts" / "board_copper_diff.py"),
        "--base", base_ref, "--nets", nets_arg, "--board", str(board), "--json", str(diff_json),
    ]
    for fix in args.fix:
        diff_cmd.extend(["--fix", fix])
    diff_done = subprocess.run(diff_cmd, cwd=str(root), check=False)
    if diff_done.returncode != 0:
        return diff_done.returncode

    if not args.no_render:
        render_cmd = [
            sys.executable, "-B", str(TOOL_ROOT / "tools" / "kicad" / "render_board_views.py"),
            "--board", str(board), "--out", str(render_dir), "--quality", args.quality,
        ]
        render_done = subprocess.run(render_cmd, cwd=str(root), check=False)
        if render_done.returncode != 0:
            return render_done.returncode

    craft_rc = 0
    if not args.no_track_craft:
        craft_cmd = [sys.executable, "-B", str(TOOL_ROOT / "scripts" / "board_track_craft.py")]
        craft_done = subprocess.run(craft_cmd, cwd=str(root), check=False)
        craft_rc = craft_done.returncode

    summary = {
        "cleaned_temps": cleaned,
        "base": base_ref,
        "nets": [n for n in nets_arg.split(",") if n],
        "diff_json": str(diff_json),
        "render_dir": None if args.no_render else str(render_dir),
        "track_craft_rc": None if args.no_track_craft else craft_rc,
    }
    print(json.dumps(summary))
    return craft_rc


if __name__ == "__main__":
    raise SystemExit(main())
