#!/usr/bin/env python3
"""Subscribe to board-graph SSE /events streams and exit immediately when any benchmark target blocks or finishes."""
from __future__ import annotations

import argparse
import datetime
import json
import queue
import sys
import threading
import time
import urllib.error
import urllib.request


def _now_hms() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


def _fetch_view(base_url: str) -> dict:
    url = f"{base_url.rstrip('/')}/view.json"
    last_err: Exception | None = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError) as exc:
            last_err = exc
            time.sleep(0.2)
    raise RuntimeError(f"failed to fetch {url}: {last_err}")


def _fetch_runner(base_url: str) -> dict:
    url = f"{base_url.rstrip('/')}/runner.json"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, urllib.error.URLError, ValueError):
        return {}


def _board_state(view: dict, runner: dict | None = None) -> dict:
    tracks = (view.get("where") or {}).get("tracks") or []
    board_track = next((t for t in tracks if t.get("id") == "board"), None) or {}
    transitions = board_track.get("transitions") or []
    last = transitions[-1] if transitions else {}
    heal = view.get("tool_heal") or {}
    runner_info = runner or {}
    return {
        "project": view.get("project"),
        "position": board_track.get("position"),
        "seq": int(last.get("seq") or 0),
        "node": last.get("node"),
        "outcome": last.get("outcome"),
        "target": last.get("target"),
        "actor": last.get("actor"),
        "note": last.get("note") or "",
        "passed_nodes": sorted({t["node"] for t in transitions if t.get("outcome") == "pass" and t.get("node")}),
        "heal_version": heal.get("version"),
        "heal_position": heal.get("position"),
        "heal_done": bool(heal.get("done")) if heal else False,
        "heal_blocked_outcome": heal.get("blocked_outcome"),
        "heal_blocked_node": heal.get("blocked_node"),
        "heal_gate_ok": heal.get("gate_ok"),
        "heal_gate_reason": heal.get("gate_reason"),
        "runner_state": runner_info.get("state"),
        "runner_provider": runner_info.get("provider"),
        "runner_exit_code": runner_info.get("exit_code"),
        "runner_ended_at": runner_info.get("ended_at") or "",
        "runner_note": runner_info.get("note") or "",
    }


def _snapshot_all(targets: dict[str, str]) -> dict[str, dict]:
    out = {}
    for name, url in targets.items():
        try:
            out[name] = _board_state(_fetch_view(url), _fetch_runner(url))
        except Exception as exc:  # noqa: BLE001
            out[name] = {"error": str(exc)}
    return out


def _inspect_target_state(
    name: str,
    base_url: str,
    until_node: str,
    stop_outcomes: set[str],
    min_stop_seq: int,
    wait_all: bool,
    events_q: queue.Queue,
    state_lock: threading.Lock,
    reached: set[str],
    last_seq: dict[str, int],
    last_heal: dict[str, tuple],
    *,
    wake_on_heal_done: bool = False,
    min_runner_exit: str = "",
    last_runner: dict[str, tuple] | None = None,
) -> bool:
    st = _board_state(_fetch_view(base_url), _fetch_runner(base_url))
    seq = st["seq"]
    emit = False
    emit_heal = False
    emit_runner = False
    heal_key = (st["heal_version"], st["heal_position"], st["heal_blocked_outcome"], st["heal_blocked_node"], st["heal_gate_ok"], st["heal_done"])
    runner_key = (st["runner_state"], st["runner_exit_code"], st["runner_ended_at"])
    has_passed_until = until_node in (st.get("passed_nodes") or []) or (st["node"] == until_node and st["outcome"] == "pass")
    trigger_kind: str | None = None
    trigger_code = 0
    with state_lock:
        if seq != last_seq.get(name, -1):
            last_seq[name] = seq
            emit = True
        if heal_key != last_heal.get(name):
            last_heal[name] = heal_key
            if st["heal_version"] or st["heal_gate_ok"] is False:
                emit_heal = True
        if last_runner is not None and runner_key != last_runner.get(name):
            last_runner[name] = runner_key
            if st["runner_state"] and st["runner_state"] != "unknown":
                emit_runner = True
        if st["heal_blocked_outcome"] in stop_outcomes:
            trigger_kind, trigger_code = "heal_blocked", 12
        elif wake_on_heal_done and st["heal_version"] and st["heal_done"]:
            trigger_kind, trigger_code = "heal_done", 14
        elif st["outcome"] in stop_outcomes and seq > min_stop_seq:
            trigger_kind, trigger_code = "blocked", 10
        elif st["runner_state"] == "exited" and not has_passed_until and (not min_runner_exit or st["runner_ended_at"] > min_runner_exit):
            trigger_kind, trigger_code = "runner_exited", 13
        elif has_passed_until:
            reached.add(name)
            if not wait_all or len(reached) >= len(targets_global):
                trigger_kind, trigger_code = "reached", 0
    if emit:
        summary = f"{st['node']} {st['outcome']} -> {st['target']}" if st["node"] else f"pos={st['position']}"
        print(f"[{_now_hms()}] {name} ({st['project']}): seq={seq} {summary} ({st['actor']})", flush=True)
    if emit_heal:
        heal_msg = (
            f"heal={st['heal_version'] or 'none'} pos={st['heal_position'] or 'none'} "
            f"done={st['heal_done']} gate_ok={st['heal_gate_ok']}"
            + (f" blocked={st['heal_blocked_node']}:{st['heal_blocked_outcome']}" if st["heal_blocked_outcome"] else "")
        )
        print(f"[{_now_hms()}] {name} ({st['project']}): {heal_msg}", flush=True)
    if emit_runner:
        rc_part = f" rc={st['runner_exit_code']}" if st["runner_exit_code"] is not None else ""
        print(f"[{_now_hms()}] {name} ({st['project']}): runner={st['runner_state']} provider={st['runner_provider']}{rc_part}", flush=True)
    if trigger_kind is not None:
        events_q.put((trigger_kind, trigger_code, name, st))
        return True
    return False


def _watch_target(
    name: str,
    base_url: str,
    until_node: str,
    stop_outcomes: set[str],
    min_stop_seq: int,
    wait_all: bool,
    events_q: queue.Queue,
    state_lock: threading.Lock,
    reached: set[str],
    last_seq: dict[str, int],
    max_retries: int = 10,
    last_heal: dict[str, tuple] | None = None,
    *,
    wake_on_heal_done: bool = False,
    min_runner_exit: str = "",
    last_runner: dict[str, tuple] | None = None,
) -> None:
    heal_seen = last_heal if last_heal is not None else {}
    runner_seen = last_runner if last_runner is not None else {}
    sse_url = f"{base_url.rstrip('/')}/events"
    consecutive_errors = 0
    while True:
        try:
            req = urllib.request.Request(sse_url, headers={"Accept": "text/event-stream"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                if _inspect_target_state(
                    name, base_url, until_node, stop_outcomes, min_stop_seq,
                    wait_all, events_q, state_lock, reached, last_seq, heal_seen,
                    wake_on_heal_done=wake_on_heal_done, min_runner_exit=min_runner_exit, last_runner=runner_seen,
                ):
                    return
                consecutive_errors = 0
                while True:
                    raw = resp.readline()
                    if not raw:
                        raise ConnectionError(f"SSE stream closed for {name}")
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line.startswith("data:"):
                        if _inspect_target_state(
                            name, base_url, until_node, stop_outcomes, min_stop_seq,
                            wait_all, events_q, state_lock, reached, last_seq, heal_seen,
                            wake_on_heal_done=wake_on_heal_done, min_runner_exit=min_runner_exit, last_runner=runner_seen,
                        ):
                            return
        except Exception as exc:  # noqa: BLE001
            consecutive_errors += 1
            if consecutive_errors > max_retries:
                events_q.put(("stream_error", 11, name, {"error": str(exc), "retries": consecutive_errors - 1}))
                return
            backoff = min(30, 2 ** min(consecutive_errors, 4))
            print(
                f"[{_now_hms()}] {name}: SSE stream interrupted ({exc}); "
                f"reconnecting in {backoff}s ({consecutive_errors}/{max_retries})...",
                flush=True,
            )
            time.sleep(backoff)


targets_global: dict[str, str] = {}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append", required=True, help="NAME=URL pair (repeatable)")
    parser.add_argument("--after-seq", action="append", default=[],
                        help="NAME=SEQ pair; ignore stop outcomes at or below SEQ (repeatable)")
    parser.add_argument("--until", default="quote_files", help="Completion node id (default: quote_files)")
    parser.add_argument("--stop-outcomes", default="needs_owner,needs_lead,needs_skill",
                        help="Comma-separated outcomes that trigger immediate exit 10")
    parser.add_argument("--max-retries", type=int, default=10,
                        help="Consecutive SSE reconnect errors before exit 11 (default: 10)")
    parser.add_argument("--wait-all", action="store_true", help="Exit 0 only once every target passes --until")
    parser.add_argument("--wake-on-heal-done", action="store_true",
                        help="Exit 14 (heal_done) once any target finishes all 6 tool_heal cards")
    parser.add_argument("--after-runner-exit", action="append", default=[],
                        help="NAME=ISO pair; ignore runner_exited at or before ISO (repeatable)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    targets: dict[str, str] = {}
    for item in args.target:
        if "=" not in item:
            print(f"invalid --target {item!r}: expected NAME=URL", file=sys.stderr)
            return 2
        name, url = item.split("=", 1)
        targets[name.strip()] = url.strip()
    targets_global.update(targets)
    after_seq: dict[str, int] = {}
    for item in args.after_seq:
        if "=" not in item:
            print(f"invalid --after-seq {item!r}: expected NAME=SEQ", file=sys.stderr)
            return 2
        name, raw_seq = item.split("=", 1)
        try:
            after_seq[name.strip()] = int(raw_seq.strip())
        except ValueError:
            print(f"invalid --after-seq {item!r}: SEQ must be an integer", file=sys.stderr)
            return 2
    after_runner_exit: dict[str, str] = {}
    for item in args.after_runner_exit:
        if "=" not in item:
            print(f"invalid --after-runner-exit {item!r}: expected NAME=ISO", file=sys.stderr)
            return 2
        name, raw_iso = item.split("=", 1)
        after_runner_exit[name.strip()] = raw_iso.strip()
    stop_outcomes = {s.strip() for s in args.stop_outcomes.split(",") if s.strip()}

    events_q: queue.Queue = queue.Queue()
    state_lock = threading.Lock()
    reached: set[str] = set()
    last_seq: dict[str, int] = {}
    last_heal: dict[str, tuple] = {}
    last_runner: dict[str, tuple] = {}

    for name, url in targets.items():
        t = threading.Thread(
            target=_watch_target,
            args=(name, url, args.until, stop_outcomes, after_seq.get(name, 0),
                  args.wait_all, events_q, state_lock, reached, last_seq, max(0, args.max_retries), last_heal),
            kwargs={
                "wake_on_heal_done": args.wake_on_heal_done,
                "min_runner_exit": after_runner_exit.get(name, ""),
                "last_runner": last_runner,
            },
            daemon=True,
        )
        t.start()

    kind, code, trigger_name, detail = events_q.get()
    payload = {
        "kind": kind,
        "trigger": trigger_name,
        "detail": detail,
        "targets": _snapshot_all(targets),
    }
    print(f"EVENT_TRIGGER: {json.dumps(payload, ensure_ascii=False)}", flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
