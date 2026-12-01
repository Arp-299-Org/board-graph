#!/usr/bin/env python3
"""Record and notify outer benchmark agent runner lifecycle for a board project."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import sys
import threading
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import tool_paths  # noqa: E402

RUNNER_REL = pathlib.PurePosixPath("logs/board-graph/runner.json")
VALID_STATES = ("running", "exited", "unknown")


def runner_status_path(project_root: pathlib.Path) -> pathlib.Path:
    """Return the path to `logs/board-graph/runner.json` inside `project_root`."""
    return pathlib.Path(project_root).joinpath(*RUNNER_REL.parts)


def read_runner_status(project_root: pathlib.Path) -> dict:
    """Read `logs/board-graph/runner.json`, returning `{}` when missing or invalid."""
    path = runner_status_path(project_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _best_effort_notify(notify_url: str | None = None) -> None:
    if notify_url:
        import urllib.parse  # noqa: E402
        target = f"{notify_url.rstrip('/')}/changed"
        req = urllib.request.Request(target, data=b"", method="POST")
        host = (urllib.parse.urlsplit(target).hostname or "").lower()
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open
            if host in ("127.0.0.1", "localhost", "::1")
            else urllib.request.urlopen
        )
        try:
            with opener(req, timeout=2.0):
                return
        except (OSError, urllib.error.URLError):
            return
    import board_graph_serve  # noqa: E402

    board_graph_serve.notify()


def write_runner_status(
    project_root: pathlib.Path,
    *,
    state: str,
    provider: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    pid: int | None = None,
    exit_code: int | None = None,
    note: str = "",
    notify_url: str | None = None,
) -> dict:
    """Atomically write runner lifecycle JSON and nudge `board-graph serve`."""
    if state not in VALID_STATES:
        raise ValueError(f"unsupported runner state {state!r}; expected one of {VALID_STATES}")
    root = pathlib.Path(project_root).resolve()
    path = runner_status_path(root)
    existing = read_runner_status(root)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    resolved_provider = provider if provider is not None else existing.get("provider")
    resolved_model = model if model is not None else existing.get("model")
    resolved_thinking = thinking if thinking is not None else existing.get("thinking")
    resolved_pid = pid if pid is not None else existing.get("pid")
    payload = {
        "state": state,
        "provider": resolved_provider,
        "model": resolved_model,
        "thinking": resolved_thinking,
        "pid": resolved_pid,
        "started_at": now if state == "running" else existing.get("started_at"),
        "ended_at": now if state == "exited" else None,
        "exit_code": exit_code if state == "exited" else None,
        "note": note or "",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".runner.json.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    _best_effort_notify(notify_url)
    return payload


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=None, help="Target board project directory")
    parser.add_argument("--state", required=True, choices=VALID_STATES, help="Runner lifecycle state")
    parser.add_argument("--provider", default=None, help="Runner provider (claude, codex, gemini)")
    parser.add_argument("--model", default=None, help="Agent model name (e.g. gemini-2.5-pro, claude-opus-4-6)")
    parser.add_argument("--thinking", default=None, help="Agent thinking/effort level (e.g. low, medium, high)")
    parser.add_argument("--pid", type=int, default=None, help="Runner process PID")
    parser.add_argument("--exit-code", type=int, default=None, help="Process exit code when state=exited")
    parser.add_argument("--note", default="", help="Optional status note")
    parser.add_argument("--notify-url", default=None, help="Optional serve base URL (defaults to local serve)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.project:
        project_root = pathlib.Path(args.project).expanduser().resolve()
    else:
        project_root = tool_paths.find_project_root() or pathlib.Path.cwd()
    payload = write_runner_status(
        project_root,
        state=args.state,
        provider=args.provider,
        model=args.model,
        thinking=args.thinking,
        pid=args.pid,
        exit_code=args.exit_code,
        note=args.note,
        notify_url=args.notify_url,
    )
    print(json.dumps(payload), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
