#!/usr/bin/env python3
"""Headless visual inspection for KiCad 11+ IPC (`kicad-cli api-server`), replacing X11 `linux_screen.py look`."""
from __future__ import annotations

import argparse
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import editor_step_kicad  # noqa: E402
import kicad_ipc  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", help="explicit KiCad IPC socket path (or KICAD_API_SOCKET env)")
    parser.add_argument("--out", type=pathlib.Path, help="output folder for PNG renders")
    parser.add_argument("--layer", action="append", default=[], help="extra copper layer to render")
    args = parser.parse_args(argv)

    socket = kicad_ipc.resolve_explicit_socket(args.socket)
    if not socket:
        print("error: no KiCad IPC socket specified (pass --socket or set KICAD_API_SOCKET)", file=sys.stderr)
        return 1
    out_dir = args.out or pathlib.Path(tempfile.mkdtemp(prefix="bg-look-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    pics = editor_step_kicad._cli_layer_pictures(socket, out_dir, "look", extra_layers=tuple(args.layer))
    for pic in pics:
        print(str(pic.resolve()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
