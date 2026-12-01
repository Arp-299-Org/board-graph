#!/usr/bin/env python3
"""Generate and validate Mode: ipc routing task files from a saved KiCad PCB."""
from __future__ import annotations

import argparse
import collections
import json
import math
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_description  # noqa: E402
import kicad_check_connection  # noqa: E402
import kicad_rules_geom as rg  # noqa: E402
import kicad_sexp  # noqa: E402
import routing_evidence  # noqa: E402
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()


def _fp_ref(fp: list) -> str:
    ref = kicad_sexp.prop(fp, "Reference")
    if ref:
        return str(ref).strip()
    for txt in kicad_sexp.children(fp, "fp_text"):
        if len(txt) >= 3 and str(txt[1]) == "reference":
            return str(txt[2]).strip()
    return ""


def _parse_net_list(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    return {part.strip() for part in raw.split(",") if part.strip()}


def _net_matches(net: str, names: set[str]) -> bool:
    return net in names or net.lstrip("/") in {n.lstrip("/") for n in names}


def board_pad_index(pcb_text: str) -> tuple[dict[str, str], dict[str, list[tuple[str, float, float]]], set[str]]:
    """Return (pad_to_net, net_to_pads_xy, all_nets) from a saved .kicad_pcb."""
    root = kicad_sexp.parse(pcb_text)
    net_map = rg.board_net_map(root)
    all_nets = {name for name in net_map.values() if name}
    pad_to_net: dict[str, str] = {}
    net_to_pads: dict[str, list[tuple[str, float, float]]] = collections.defaultdict(list)
    for fp in kicad_sexp.children(root, "footprint"):
        ref = _fp_ref(fp)
        if not ref:
            continue
        at = kicad_sexp.child(fp, "at")
        fx = float(at[1]) if at and len(at) >= 3 else 0.0
        fy = float(at[2]) if at and len(at) >= 3 else 0.0
        frot = float(at[3]) if at and len(at) >= 4 else 0.0
        for pad in kicad_sexp.children(fp, "pad"):
            if len(pad) < 2:
                continue
            num = str(pad[1]).strip()
            if not num:
                continue
            net = rg.resolve_item_net(pad, net_map)
            if not net:
                continue
            all_nets.add(net)
            pat = kicad_sexp.child(pad, "at")
            lx = float(pat[1]) if pat and len(pat) >= 3 else 0.0
            ly = float(pat[2]) if pat and len(pat) >= 3 else 0.0
            wx, wy = rg.local_to_world(fx, fy, frot, lx, ly)
            label = f"{ref}.{num}"
            pad_to_net[label] = net
            net_to_pads[net].append((label, wx, wy))
    return pad_to_net, dict(net_to_pads), all_nets


def _nearest_chain(pads: list[tuple[str, float, float]]) -> list[tuple[str, str]]:
    """Order pads greedily by nearest neighbor starting from the top-leftmost pad."""
    unique: dict[str, tuple[float, float]] = {}
    for label, wx, wy in pads:
        unique.setdefault(label, (wx, wy))
    remaining = sorted(unique.items(), key=lambda item: (item[1][0], item[1][1], item[0]))
    if len(remaining) < 2:
        return []
    ordered = [remaining.pop(0)]
    while remaining:
        _, (cx, cy) = ordered[-1]
        best_idx = min(range(len(remaining)), key=lambda i: math.hypot(remaining[i][1][0] - cx, remaining[i][1][1] - cy))
        ordered.append(remaining.pop(best_idx))
    return [(ordered[i][0], ordered[i + 1][0]) for i in range(len(ordered) - 1)]


def extract_open_connections(
    pcb_path: pathlib.Path,
    *,
    include_nets: set[str] | None = None,
    exclude_nets: set[str] | None = None,
    open_only: bool = True,
) -> dict[str, list[tuple[str, str]]]:
    """Return {net: [(pad_a, pad_b), ...]} for nets on pcb_path, optionally filtering already-connected pairs."""
    pcb_text = pcb_path.read_text(encoding="utf-8")
    _, net_to_pads, _ = board_pad_index(pcb_text)
    kc_board = kicad_check_connection.load_board(pcb_path) if open_only else None
    out: dict[str, list[tuple[str, str]]] = {}
    for net in sorted(net_to_pads):
        if include_nets and not _net_matches(net, include_nets):
            continue
        if exclude_nets and _net_matches(net, exclude_nets):
            continue
        pairs: list[tuple[str, str]] = []
        for a, b in _nearest_chain(net_to_pads[net]):
            if open_only and kc_board is not None:
                try:
                    if kicad_check_connection.connected(kc_board, a, b, net):
                        continue
                except Exception:
                    pass
            pairs.append((a, b))
        if pairs:
            out[net] = pairs
    return out


def validate_task_dir(task_dir: pathlib.Path, pcb_path: pathlib.Path) -> list[str]:
    """Validate every *.txt routing task file in task_dir against routing_evidence and pcb_path."""
    if not task_dir.is_dir():
        return [f"task directory does not exist: {task_dir}"]
    files = sorted(p for p in task_dir.iterdir() if p.is_file() and p.suffix == ".txt")
    if not files:
        return [f"no .txt task files found in {task_dir}"]
    pad_to_net, _, all_nets = board_pad_index(pcb_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        try:
            mode = routing_evidence.parse_task_mode(text)
            if mode is None:
                errors.append(f"{path.name}: missing 'Mode: ipc' header")
            conns = routing_evidence.parse_task_connections(text)
            pours = routing_evidence.parse_task_pours(text)
            routing_evidence.parse_task_pad_exits(text, conns)
        except ValueError as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        if not conns and not pours:
            errors.append(f"{path.name}: task has neither Connection: nor Pour: targets")
        for start, end, net in conns:
            for pad in (start, end):
                base = pad.split("@", 1)[0]
                if base not in pad_to_net:
                    errors.append(f"{path.name}: unknown pad {pad!r} on {pcb_path.name}")
                elif pad_to_net[base] != net:
                    errors.append(f"{path.name}: pad {pad!r} belongs to net {pad_to_net[base]!r}, not {net!r}")
        for pour in pours:
            pnet = pour["net"]
            if pnet not in all_nets:
                errors.append(f"{path.name}: Pour net {pnet!r} not found on {pcb_path.name}")
    return errors


def _format_task_text(
    conns: list[tuple[str, str, str]],
    pours: list[tuple[str, str]],
    *,
    pad_exits: str | None = None,
    summary: str = "",
) -> str:
    lines = ["Mode: ipc"]
    for layer, net in pours:
        lines.append(f"Pour: {layer} {net}")
    for net, a, b in conns:
        lines.append(f"Connection: {net} {a} -> {b}")
    if pad_exits:
        lines.append(f"Pad exits: {pad_exits}")
    if summary:
        lines.append("")
        lines.append(summary)
    return "\n".join(lines) + "\n"


def generate_tasks(
    pcb_path: pathlib.Path,
    out_dir: pathlib.Path,
    *,
    include_nets: set[str] | None = None,
    exclude_nets: set[str] | None = None,
    pours: list[tuple[str, str]] = (),
    pad_exits: str | None = None,
    per_net: bool = False,
    open_only: bool = True,
) -> dict:
    """Generate validated Mode: ipc task file(s) in out_dir and return a summary dict."""
    by_net = extract_open_connections(
        pcb_path, include_nets=include_nets, exclude_nets=exclude_nets, open_only=open_only
    )
    all_conns = [(net, a, b) for net, pairs in by_net.items() for a, b in pairs]
    if not all_conns and not pours:
        raise ValueError("No open connections or pours matched the requested filters")
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    use_per_net = per_net or len(all_conns) > 16
    if not use_per_net:
        target = out_dir / "01-batch.txt"
        nets_str = ", ".join(by_net) or ", ".join(n for _, n in pours)
        target.write_text(
            _format_task_text(all_conns, list(pours), pad_exits=pad_exits, summary=f"Route {nets_str} cleanly over Mode: ipc."),
            encoding="utf-8",
        )
        written.append(str(target))
    else:
        idx = 1
        for net, pairs in by_net.items():
            slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", net.lstrip("/")).strip("_") or f"net{idx}"
            target = out_dir / f"{idx:02d}-{slug}.txt"
            conns = [(net, a, b) for a, b in pairs]
            target.write_text(
                _format_task_text(conns, [], pad_exits=pad_exits, summary=f"Route {net} cleanly over Mode: ipc."),
                encoding="utf-8",
            )
            written.append(str(target))
            idx += 1
        if pours:
            target = out_dir / f"{idx:02d}-pours.txt"
            target.write_text(
                _format_task_text([], list(pours), summary="Lay and refill declared copper pours over Mode: ipc."),
                encoding="utf-8",
            )
            written.append(str(target))
    errors = validate_task_dir(out_dir, pcb_path)
    if errors:
        raise ValueError("Generated task validation failed: " + "; ".join(errors))
    return {"files": written, "connections": len(all_conns), "pours": len(pours), "nets": list(by_net)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", type=pathlib.Path, help="Input .kicad_pcb file")
    parser.add_argument("--out", type=pathlib.Path, help="Output folder for generated routing task files")
    parser.add_argument("--check", type=pathlib.Path, help="Validate an existing routing task folder and exit")
    parser.add_argument("--nets", help="Comma-separated net allowlist")
    parser.add_argument("--exclude-nets", help="Comma-separated net denylist")
    parser.add_argument("--pour", action="append", default=[], metavar="LAYER:NET", help="Add Pour: LAYER NET header")
    parser.add_argument("--pad-exits", choices=("centered",), help="Add Pad exits: centered header")
    parser.add_argument("--per-net", action="store_true", help="Write one task file per net")
    parser.add_argument("--all", action="store_true", help="Include already-connected pad pairs")
    board_description.add_argument(parser)
    args = parser.parse_args(argv)

    root = tool_paths.project_root()
    desc = board_description.load(args.board_description, root=root) if args.board_description else board_description.load(root=root)
    pcb = (args.board or desc.path("pcb")).resolve()

    if args.check:
        errors = validate_task_dir(args.check.resolve(), pcb)
        if errors:
            for err in errors:
                print(f"error: {err}", file=sys.stderr)
            return 1
        print(f"ok: {args.check} valid against {pcb.name}")
        return 0

    if not args.out:
        parser.error("pass --out DIR to generate tasks, or --check DIR to validate")

    pours: list[tuple[str, str]] = []
    for raw in args.pour:
        if ":" not in raw:
            parser.error(f"--pour expects LAYER:NET, got {raw!r}")
        layer, net = raw.split(":", 1)
        pours.append((layer.strip(), net.strip()))

    try:
        summary = generate_tasks(
            pcb,
            args.out.resolve(),
            include_nets=_parse_net_list(args.nets),
            exclude_nets=_parse_net_list(args.exclude_nets),
            pours=pours,
            pad_exits=args.pad_exits,
            per_net=args.per_net,
            open_only=not args.all,
        )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
