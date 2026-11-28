#!/usr/bin/env python3
"""Run check_track_craft.py on this Linux VM's KiCad Python."""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

import boards  # noqa: E402

if __name__ == "__main__":
    boards.take_argument()

TOOL_ROOT = tool_paths.TOOL_ROOT
ROOT = tool_paths.project_root()
CHECKER_REL = "tools/kicad/check_track_craft.py"


def _local_kicad_python() -> str:
    override = os.environ.get("KICAD_PYTHON")
    if override:
        return override
    sys.path.insert(0, str(TOOL_ROOT / "tools" / "kicad"))
    import kicad_install  # noqa: E402

    return str(kicad_install.KICAD_PYTHON)


def _resolve_project_file(raw: str | None, default_rel: str | None = None) -> pathlib.Path | None:
    if raw:
        candidate = pathlib.Path(raw)
        return candidate if candidate.is_absolute() else (ROOT / candidate)
    if default_rel:
        return ROOT / default_rel
    return None


def _run_local(
    board_path: pathlib.Path,
    checker_path: pathlib.Path,
    output_path: pathlib.Path | None,
    geometry: bool,
    witness_path: pathlib.Path | None,
    timeout: int,
) -> int:
    cmd = [_local_kicad_python(), str(checker_path), str(board_path)]
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd.extend(["--json", str(output_path)])
    if geometry:
        cmd.append("--geometry")
    if witness_path is not None:
        cmd.extend(["--witnesses", str(witness_path)])
    try:
        done = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        print(f"track-craft timed out after {timeout}s", file=sys.stderr)
        return 124
    if done.stdout:
        sys.stdout.write(done.stdout)
    if done.stderr:
        sys.stderr.write(done.stderr)
    return done.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run track-craft check using KiCad Python")
    parser.add_argument("board_path", nargs="?", help="path to .kicad_pcb (defaults to board description pcb)")
    parser.add_argument("--json", "--output", dest="output", help="write JSON report to this path")
    parser.add_argument("--geometry", action="store_true")
    parser.add_argument("--witnesses", help="JSON witness file path")
    parser.add_argument("--timeout", type=int, default=180, help="timeout in seconds (default 180)")
    boards.add_argument(parser, default=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    import board_description  # noqa: E402

    board_path = _resolve_project_file(args.board_path, board_description.load().rel("pcb"))
    if board_path is None or not board_path.is_file():
        print(f"Board file does not exist: {board_path}", file=sys.stderr)
        return 2
    witness_path = _resolve_project_file(args.witnesses)
    if witness_path is not None and not witness_path.is_file():
        print(f"Witness file does not exist: {witness_path}", file=sys.stderr)
        return 2
    output_path = _resolve_project_file(args.output)
    checker_path = TOOL_ROOT / CHECKER_REL
    return _run_local(board_path, checker_path, output_path, args.geometry, witness_path, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
