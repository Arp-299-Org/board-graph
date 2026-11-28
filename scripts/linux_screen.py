#!/usr/bin/env python3
"""Inspect and capture X11/Xvfb windows on the Linux VM for visual board checks."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_OUT_DIR = pathlib.Path(tempfile.gettempdir()) / "board-graph-screen"


class ScreenError(RuntimeError):
    """Raised when X11 window listing or screen capture fails."""


def pcb_window_title(title: str, board_stem: str) -> bool:
    """True when `title` is the PCB Editor window title for `board_stem`."""
    clean = title.lstrip("*")
    return clean in (
        f"{board_stem} \u2014 PCB Editor",
        f"{board_stem} [Read Only] \u2014 PCB Editor",
        f"{board_stem} - PCB Editor",
        f"{board_stem} [Read Only] - PCB Editor",
    )


def _require_x11() -> None:
    if not os.environ.get("DISPLAY"):
        raise ScreenError("DISPLAY is not set")
    if not shutil.which("xdotool"):
        raise ScreenError("xdotool is not installed")


def _app_name(title: str, comm: str) -> str:
    if comm == "pcbnew" or "PCB Editor" in title:
        return "PCB Editor"
    if comm == "eeschema" or "Schematic Editor" in title:
        return "Schematic Editor"
    if comm == "kicad":
        return "KiCad"
    return comm


def windows(every: bool = False, panels: bool = False) -> list[dict]:
    """List visible X11 windows with window ID, app name, PID, title, and bounds."""
    del every, panels  # kept for caller parity; Xvfb runs only the active session's windows
    _require_x11()
    listed = subprocess.run(
        ["xdotool", "search", "--onlyvisible", "--name", ""],
        capture_output=True,
        text=True,
        check=False,
    )
    rows: list[dict] = []
    for raw in listed.stdout.splitlines():
        wid = raw.strip()
        if not wid.isdigit():
            continue
        title = subprocess.run(
            ["xdotool", "getwindowname", wid],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if not title:
            continue
        geom = subprocess.run(
            ["xdotool", "getwindowgeometry", "--shell", wid],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        vals = dict(line.split("=", 1) for line in geom.splitlines() if "=" in line)
        if not {"X", "Y", "WIDTH", "HEIGHT"}.issubset(vals):
            continue
        width, height = int(vals["WIDTH"]), int(vals["HEIGHT"])
        if width < 2 or height < 2:
            continue
        pid_res = subprocess.run(
            ["xdotool", "getwindowpid", wid],
            capture_output=True,
            text=True,
            check=False,
        )
        pid = int(pid_res.stdout.strip()) if pid_res.returncode == 0 and pid_res.stdout.strip().isdigit() else 0
        comm = ""
        if pid:
            comm = subprocess.run(
                ["ps", "-p", str(pid), "-o", "comm="],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
        rows.append(
            {
                "number": int(wid),
                "app": _app_name(title, comm),
                "pid": pid,
                "title": title,
                "bounds": [int(vals["X"]), int(vals["Y"]), width, height],
            }
        )
    return rows


def find_window(target: str) -> dict:
    """Find exactly one window matching `#<number>` or app/title substring."""
    rows = windows()
    if target.startswith("#"):
        hits = [w for w in rows if str(w["number"]) == target[1:]]
    else:
        hits = [w for w in rows if target in w["app"] or target in w["title"]]
    if len(hits) != 1:
        listing = "\n".join(f'  #{w["number"]}  {w["app"]}  {w["title"]}' for w in rows)
        raise ScreenError(f'{len(hits)} windows on screen match "{target}"; name one as #number. On screen:\n{listing}')
    return hits[0]


def _png_dimensions(path: pathlib.Path) -> tuple[int, int]:
    header = path.read_bytes()[:24]
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        raise ScreenError(f"invalid PNG output: {path}")
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    return width, height


def look(target: str | None = None, width: int = 1600, out: pathlib.Path | None = None) -> pathlib.Path:
    """Capture a window (or whole X11 root screen) as a PNG and print its path and dimensions."""
    _require_x11()
    if not shutil.which("import"):
        raise ScreenError("ImageMagick 'import' is not installed")
    if target:
        win = find_window(target)
        win_id = str(win["number"])
        what = f'window #{win["number"]} ({win["app"]}: {win["title"]})'
        subprocess.run(["xdotool", "windowactivate", "--sync", win_id], capture_output=True, check=False)
        time.sleep(0.15)
    else:
        win_id = "root"
        what = "the whole screen"

    DEFAULT_OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = out or (DEFAULT_OUT_DIR / f"look-{datetime.datetime.now():%Y%m%d-%H%M%S}.png")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.unlink(missing_ok=True)

    captured = subprocess.run(["import", "-window", win_id, str(out_path)], capture_output=True, text=True, check=False)
    if captured.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        detail = (captured.stderr or captured.stdout).strip() or "empty output"
        raise ScreenError(f"import failed capturing {what}: {detail}")

    if width and width > 0 and shutil.which("convert"):
        subprocess.run(["convert", str(out_path), "-resize", f"{width}x{width}>", str(out_path)], check=False)

    px_w, px_h = _png_dimensions(out_path)
    print(out_path)
    print(f"{px_w} x {px_h} px of {what}")
    return out_path


def report_routing_handoff() -> None:
    """Emit a soft handoff notice on stderr when ROUTING_HANDOFF_AT has elapsed."""
    deadline = os.environ.get("ROUTING_HANDOFF_AT")
    if deadline and time.time() >= float(deadline):
        print(
            "Routing handoff requested. Finish or cancel the current gesture, leave KiCad idle "
            "and return now for inspection.",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Inspect and capture X11/Xvfb KiCad windows.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("windows", help="list visible X11 windows")
    p_look = sub.add_parser("look", help="capture a window or the whole X11 screen")
    p_look.add_argument("target", nargs="?", help='app/title substring or #number from windows; omit for root')
    p_look.add_argument("--width", type=int, default=1600)
    p_look.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "windows":
            for w in windows():
                x, y, width, height = (round(v) for v in w["bounds"])
                print(f'#{w["number"]}\t{w["app"]}\tpid {w["pid"]}\t{x},{y} {width}x{height}\t{w["title"]}')
        elif args.command == "look":
            look(args.target, args.width, args.out)
    except ScreenError as exc:
        print(f"linux_screen.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        report_routing_handoff()
