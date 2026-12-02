#!/usr/bin/env python3
"""Deterministic 2-layer octilinear A* grid router + solid B.Cu GND pour over headless KiCad 11 IPC."""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import dataclasses
import heapq
import json
import math
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib

_POWER_NAMES = {"VCC", "VDD", "V9_IN", "VREF", "+16V", "-16V", "+15V", "-15V", "3V3", "5V", "9V", "VIN", "VBUS"}
_DIRS = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0), (1, 1, 1.414), (1, -1, 1.414), (-1, 1, 1.414), (-1, -1, 1.414))


def _is_power(net: str) -> bool:
    u = net.upper().lstrip("/")
    return u in _POWER_NAMES or u.startswith(("+", "-")) and u.endswith("V")


@dataclasses.dataclass
class Pad:
    x: float
    y: float
    xmin: float
    ymin: float
    xmax: float
    ymax: float
    net: str
    layers: tuple[int, ...]  # subset of (0, 1) where 0=F.Cu, 1=B.Cu


class GridRouter:
    def __init__(self, width_mm: float, height_mm: float, pads: list[Pad], *, grid_mm: float = 0.25, clearance_mm: float = 0.22, edge_mm: float = 0.60):
        self.w = width_mm
        self.h = height_mm
        self.pads = pads
        self.g = grid_mm
        self.clr = clearance_mm
        self.edge = edge_mm
        self.nx = int(round(width_mm / grid_mm)) + 1
        self.ny = int(round(height_mm / grid_mm)) + 1
        self.routed_segs: list[tuple[str, int, float, float, float, float, float]] = []
        self.routed_vias: list[tuple[str, float, float]] = []
        self.routed_cells: dict[str, set[tuple[int, int, int]]] = {}

    def _gp(self, x: float, y: float) -> tuple[int, int]:
        return max(0, min(self.nx - 1, int(round(x / self.g)))), max(0, min(self.ny - 1, int(round(y / self.g))))

    def _mp(self, gx: int, gy: int) -> tuple[float, float]:
        return round(gx * self.g, 4), round(gy * self.g, 4)

    def _mark_box(self, buf: bytearray, xmin: float, ymin: float, xmax: float, ymax: float, val: int = 1) -> None:
        nx, ny, g = self.nx, self.ny, self.g
        x0 = max(0, int(math.ceil((xmin - 1e-6) / g)))
        x1 = min(nx - 1, int(math.floor((xmax + 1e-6) / g)))
        y0 = max(0, int(math.ceil((ymin - 1e-6) / g)))
        y1 = min(ny - 1, int(math.floor((ymax + 1e-6) / g)))
        for gy in range(y0, y1 + 1):
            row = gy * nx
            for gx in range(x0, x1 + 1):
                buf[row + gx] = val

    def _mark_seg(self, buf: bytearray, x1: float, y1: float, x2: float, y2: float, rad: float) -> None:
        steps = max(1, int(math.ceil(math.hypot(x2 - x1, y2 - y1) / (self.g * 0.5))))
        for i in range(steps + 1):
            t = i / steps
            cx, cy = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
            self._mark_box(buf, cx - rad, cy - rad, cx + rad, cy + rad, 1)

    def _build_masks(self, cur_net: str, track_w: float) -> tuple[list[bytearray], bytearray]:
        nx, ny, g = self.nx, self.ny, self.g
        blocked = [bytearray(nx * ny), bytearray(nx * ny)]
        via_blk = bytearray(nx * ny)
        em = max(1, int(math.ceil(self.edge / g)))
        for gy in range(ny):
            row = gy * nx
            if gy < em or gy >= ny - em:
                for gx in range(nx):
                    blocked[0][row + gx] = blocked[1][row + gx] = via_blk[row + gx] = 1
            else:
                for gx in (*range(em), *range(nx - em, nx)):
                    blocked[0][row + gx] = blocked[1][row + gx] = via_blk[row + gx] = 1

        pad_infl = self.clr + track_w / 2.0
        via_infl = self.clr + 0.35
        for p in self.pads:
            if p.net == cur_net:
                self._mark_box(via_blk, p.xmin - 0.15, p.ymin - 0.15, p.xmax + 0.15, p.ymax + 0.15, 1)
                continue
            for lay in p.layers:
                self._mark_box(blocked[lay], p.xmin - pad_infl, p.ymin - pad_infl, p.xmax + pad_infl, p.ymax + pad_infl, 1)
            self._mark_box(via_blk, p.xmin - via_infl, p.ymin - via_infl, p.xmax + via_infl, p.ymax + via_infl, 1)

        for net, lay, x1, y1, x2, y2, w in self.routed_segs:
            if net == cur_net:
                continue
            self._mark_seg(blocked[lay], x1, y1, x2, y2, self.clr + (w + track_w) / 2.0)
            self._mark_seg(via_blk, x1, y1, x2, y2, self.clr + w / 2.0 + 0.35)

        for net, vx, vy in self.routed_vias:
            if net == cur_net:
                continue
            r = 0.30 + self.clr + track_w / 2.0 + 0.05
            self._mark_box(blocked[0], vx - r, vy - r, vx + r, vy + r, 1)
            self._mark_box(blocked[1], vx - r, vy - r, vx + r, vy + r, 1)
            rv = 0.60 + self.clr + 0.05
            self._mark_box(via_blk, vx - rv, vy - rv, vx + rv, vy + rv, 1)

        # Unblock cur_net's own pad copper so fine-pitch pads (SOIC-8/TSSOP-20) can always exit cleanly
        for p in self.pads:
            if p.net == cur_net:
                gx, gy = self._gp(p.x, p.y)
                for lay in p.layers:
                    self._mark_box(blocked[lay], p.xmin, p.ymin, p.xmax, p.ymax, 0)
                    blocked[lay][gy * nx + gx] = 0
        return blocked, via_blk

    def _astar(self, starts: list[tuple[int, int, int]], goals: set[tuple[int, int, int]], blocked: list[bytearray], via_blk: bytearray) -> list[tuple[int, int, int]] | None:
        nx, ny = self.nx, self.ny
        goal_xy = [(gx, gy) for _, gx, gy in goals]

        def h(gx: int, gy: int) -> float:
            best = 1e9
            for tx, ty in goal_xy:
                dx, dy = abs(gx - tx), abs(gy - ty)
                d = max(dx, dy) + 0.414 * min(dx, dy)
                if d < best:
                    best = d
            return best

        pq: list[tuple[float, float, int, int, int, int]] = []
        g_cost: dict[tuple[int, int, int], float] = {}
        parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
        for s in starts:
            g_cost[s] = 0.0
            parent[s] = None
            heapq.heappush(pq, (h(s[1], s[2]), 0.0, s[0], s[1], s[2], -1))

        while pq:
            _, cost, lay, gx, gy, pdir = heapq.heappop(pq)
            st = (lay, gx, gy)
            if cost > g_cost.get(st, 1e9) + 1e-6:
                continue
            if st in goals:
                path = []
                cur: tuple[int, int, int] | None = st
                while cur is not None:
                    path.append(cur)
                    cur = parent[cur]
                return path[::-1]

            lw = 1.0 if lay == 0 else 2.5
            blk_l = blocked[lay]
            for di, (dx, dy, sc) in enumerate(_DIRS):
                nx_, ny_ = gx + dx, gy + dy
                if nx_ < 0 or nx_ >= nx or ny_ < 0 or ny_ >= ny:
                    continue
                nidx = ny_ * nx + nx_
                nst = (lay, nx_, ny_)
                if blk_l[nidx] and nst not in goals:
                    continue
                if dx and dy and (blk_l[gy * nx + nx_] or blk_l[ny_ * nx + gx]):
                    continue
                nc = cost + sc * lw + (0.3 if pdir != -1 and pdir != di else 0.0)
                if nc < g_cost.get(nst, 1e9):
                    g_cost[nst] = nc
                    parent[nst] = st
                    heapq.heappush(pq, (nc + h(nx_, ny_), nc, lay, nx_, ny_, di))

            # Layer switch via
            idx = gy * nx + gx
            olay = 1 - lay
            nst = (olay, gx, gy)
            if via_blk[idx] == 0 and (blocked[olay][idx] == 0 or nst in goals):
                nc = cost + 14.0
                if nc < g_cost.get(nst, 1e9):
                    g_cost[nst] = nc
                    parent[nst] = st
                    heapq.heappush(pq, (nc + h(gx, gy), nc, olay, gx, gy, -1))
        return None

    def _commit_path(self, net: str, track_w: float, path: list[tuple[int, int, int]], start_xy: tuple[float, float] | None, end_xy: tuple[float, float] | None) -> None:
        cells = self.routed_cells.setdefault(net, set())
        for st in path:
            cells.add(st)
        # Collapse collinear runs on each layer
        segs: list[tuple[int, float, float, float, float]] = []
        vias: list[tuple[float, float]] = []
        i = 0
        while i < len(path):
            lay = path[i][0]
            j = i
            while j + 1 < len(path) and path[j + 1][0] == lay:
                j += 1
            pts = [self._mp(path[k][1], path[k][2]) for k in range(i, j + 1)]
            if i == 0 and start_xy and math.hypot(pts[0][0] - start_xy[0], pts[0][1] - start_xy[1]) > 1e-3:
                pts.insert(0, start_xy)
            if j == len(path) - 1 and end_xy and math.hypot(pts[-1][0] - end_xy[0], pts[-1][1] - end_xy[1]) > 1e-3:
                pts.append(end_xy)
            # Simplify collinear points
            simp = [pts[0]]
            for p in pts[1:]:
                if math.hypot(p[0] - simp[-1][0], p[1] - simp[-1][1]) < 1e-4:
                    continue
                if len(simp) >= 2:
                    a, b = simp[-2], simp[-1]
                    if abs((b[0] - a[0]) * (p[1] - b[1]) - (b[1] - a[1]) * (p[0] - b[0])) < 1e-4:
                        simp[-1] = p
                        continue
                simp.append(p)
            for a, b in zip(simp, simp[1:]):
                segs.append((lay, a[0], a[1], b[0], b[1]))
            if j + 1 < len(path):
                vias.append(self._mp(path[j][1], path[j][2]))
            i = j + 1
        for lay, x1, y1, x2, y2 in segs:
            self.routed_segs.append((net, lay, x1, y1, x2, y2, track_w))
        for vx, vy in vias:
            self.routed_vias.append((net, vx, vy))

    def _escape_smd_gnd(self, pad: Pad, blocked: list[bytearray], via_blk: bytearray, gnd_escaped: set[tuple[int, int]]) -> bool:
        nx, ny = self.nx, self.ny
        sx, sy = self._gp(pad.x, pad.y)
        q: collections.deque[tuple[int, int, int]] = collections.deque([(sx, sy, 0)])
        prev: dict[tuple[int, int], tuple[int, int] | None] = {(sx, sy): None}
        while q:
            gx, gy, dist = q.popleft()
            idx = gy * nx + gx
            hit_existing = dist > 0 and (gx, gy) in gnd_escaped
            hit_via = dist > 0 and via_blk[idx] == 0 and blocked[1][idx] == 0
            if hit_existing or hit_via:
                path: list[tuple[int, int, int]] = []
                cur: tuple[int, int] | None = (gx, gy)
                while cur is not None:
                    path.append((0, cur[0], cur[1]))
                    gnd_escaped.add(cur)
                    cur = prev[cur]
                path.reverse()
                self._commit_path("GND", 0.20, path, (pad.x, pad.y), None)
                if hit_via and not hit_existing:
                    vx, vy = self._mp(gx, gy)
                    self.routed_vias.append(("GND", vx, vy))
                return True
            if dist >= 24:
                continue
            for dx, dy, _ in _DIRS[:4]:
                nx_, ny_ = gx + dx, gy + dy
                if 0 <= nx_ < nx and 0 <= ny_ < ny and (nx_, ny_) not in prev and blocked[0][ny_ * nx + nx_] == 0:
                    prev[(nx_, ny_)] = (gx, gy)
                    q.append((nx_, ny_, dist + 1))
        return False

    def _route_net(self, net: str, net_pads: list[Pad]) -> bool:
        fine = any(min(p.xmax - p.xmin, p.ymax - p.ymin) <= 0.50 for p in net_pads)
        tw = 0.40 if (_is_power(net) and not fine) else 0.20
        blocked, via_blk = self._build_masks(net, tw)
        connected = [net_pads[0]]
        remaining = list(net_pads[1:])
        tree_cells: set[tuple[int, int, int]] = {(lay, *self._gp(net_pads[0].x, net_pads[0].y)) for lay in net_pads[0].layers}

        while remaining:
            # Pick closest remaining pad to already-connected pads (Prim's MST)
            best_i, best_d = 0, 1e9
            for i, p in enumerate(remaining):
                d = min(math.hypot(p.x - c.x, p.y - c.y) for c in connected)
                if d < best_d:
                    best_i, best_d = i, d
            target = remaining.pop(best_i)
            tgx, tgy = self._gp(target.x, target.y)
            starts = [(lay, tgx, tgy) for lay in target.layers]
            path = self._astar(starts, tree_cells, blocked, via_blk)
            if not path:
                return False
            # Determine if goal endpoint is an exact pad center
            end_st = path[-1]
            end_xy = next(((c.x, c.y) for c in connected if (end_st[1], end_st[2]) == self._gp(c.x, c.y) and end_st[0] in c.layers), None)
            self._commit_path(net, tw, path, (target.x, target.y), end_xy)
            tree_cells.update(path)
            connected.append(target)
        return True

    def route_all(self, cancel: threading.Event | None = None) -> dict:
        by_net: dict[str, list[Pad]] = {}
        for p in self.pads:
            if p.net:
                by_net.setdefault(p.net, []).append(p)
        sig_nets = [n for n, ps in by_net.items() if n != "GND" and len(ps) >= 2]
        sig_nets.sort(key=lambda n: (max(p.x for p in by_net[n]) - min(p.x for p in by_net[n])) + (max(p.y for p in by_net[n]) - min(p.y for p in by_net[n])))

        has_gnd = "GND" in by_net and len(by_net["GND"]) > 0
        order = list(sig_nets)
        failed: list[str] = []
        for _attempt in range(3):
            self.routed_segs.clear()
            self.routed_vias.clear()
            self.routed_cells.clear()
            failed = []
            # Escape SMD GND pads FIRST while F.Cu/B.Cu are open so signals route around them cleanly
            if has_gnd:
                gnd_escaped = {self._gp(p.x, p.y) for p in by_net["GND"] if 1 in p.layers}
                blocked, via_blk = self._build_masks("GND", 0.20)
                for p in by_net["GND"]:
                    if cancel and cancel.is_set():
                        return {"ok": False, "cancelled": True, "failed_nets": ["GND"], "tracks": [], "vias": [], "has_gnd_zone": False}
                    if 1 not in p.layers:
                        if not self._escape_smd_gnd(p, blocked, via_blk, gnd_escaped):
                            failed.append("GND")
                            break
                        blocked, via_blk = self._build_masks("GND", 0.20)
            for net in order:
                if cancel and cancel.is_set():
                    return {"ok": False, "cancelled": True, "failed_nets": order, "tracks": [], "vias": [], "has_gnd_zone": False}
                if not self._route_net(net, by_net[net]):
                    failed.append(net)
            if not failed:
                break
            order = [n for n in failed if n != "GND"] + [n for n in order if n not in failed]

        return {"ok": len(failed) == 0, "failed_nets": failed, "tracks": self.routed_segs, "vias": self.routed_vias, "has_gnd_zone": has_gnd}


def _find_ipc_python() -> str | None:
    for cand in (os.environ.get("KICAD_IPC_PYTHON"), "/opt/board-graph/.venv-kicad-ipc/bin/python"):
        if cand and pathlib.Path(cand).is_file():
            return cand
    return None


def route_pcb(pcb_path: pathlib.Path, *, render: bool = False, cancel: threading.Event | None = None) -> dict:
    from kipy import KiCad
    from kipy.board_types import BoardLayer, Track, Via, Zone
    from kipy.geometry import PolyLineNode, PolygonWithHoles, Vector2
    from kipy.util import from_mm, to_mm

    cli = os.environ.get("KICAD_CLI") or shutil.which("kicad-cli-nightly") or shutil.which("kicad-cli") or "kicad-cli-nightly"
    sock = pathlib.Path(tempfile.gettempdir()) / f"route-{os.getpid()}-{int(time.time() * 1000)}.sock"
    sock.unlink(missing_ok=True)
    proc = subprocess.Popen([cli, "api-server", "--socket", str(sock), str(pcb_path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    t0 = time.monotonic()
    try:
        board = None
        for _ in range(50):
            time.sleep(0.3)
            if proc.poll() is not None:
                break
            try:
                board = KiCad(socket_path=f"ipc://{sock}", timeout_ms=5000).get_board()
                break
            except Exception:
                continue
        if board is None:
            raise RuntimeError(f"kicad-cli api-server did not answer for {pcb_path}")

        # Determine board dimensions from Edge.Cuts shapes
        xs, ys = [], []
        for s in board.get_shapes():
            bb = board.get_item_bounding_box(s)
            xs += [to_mm(bb.pos.x), to_mm(bb.pos.x + bb.size.x)]
            ys += [to_mm(bb.pos.y), to_mm(bb.pos.y + bb.size.y)]
        W, H = (max(xs), max(ys)) if xs else (100.0, 80.0)

        net_objs = {n.name: n for n in board.get_nets()}
        pads: list[Pad] = []
        for p in board.get_pads():
            bb = board.get_item_bounding_box(p)
            lays = []
            ps_lays = set(p.padstack.layers)
            if BoardLayer.BL_F_Cu in ps_lays:
                lays.append(0)
            if BoardLayer.BL_B_Cu in ps_lays:
                lays.append(1)
            if not lays:
                lays = [0, 1]
            pads.append(Pad(
                x=to_mm(p.position.x), y=to_mm(p.position.y),
                xmin=to_mm(bb.pos.x), ymin=to_mm(bb.pos.y),
                xmax=to_mm(bb.pos.x + bb.size.x), ymax=to_mm(bb.pos.y + bb.size.y),
                net=p.net.name if p.net else "", layers=tuple(lays),
            ))

        res = GridRouter(W, H, pads).route_all(cancel=cancel)
        if not res["ok"]:
            return {"ok": False, "failed_nets": res["failed_nets"], "unconnected": -1, "errors": [f"unrouted: {res['failed_nets']}"], "tracks": 0, "vias": 0, "det_route_sec": round(time.monotonic() - t0, 3), "det_drc_sec": 0.0, "det_render_sec": 0.0}

        # Clear old copper & commit new tracks, vias, and B.Cu GND zone
        old_items = list(board.get_tracks()) + list(board.get_vias()) + list(board.get_zones())
        commit = board.begin_commit()
        if old_items:
            board.remove_items(old_items)
        new_items = []
        for net, lay, x1, y1, x2, y2, w in res["tracks"]:
            tr = Track()
            tr.start = Vector2.from_xy(from_mm(x1), from_mm(y1))
            tr.end = Vector2.from_xy(from_mm(x2), from_mm(y2))
            tr.width = from_mm(w)
            tr.layer = BoardLayer.BL_F_Cu if lay == 0 else BoardLayer.BL_B_Cu
            if net in net_objs:
                tr.net = net_objs[net]
            new_items.append(tr)
        for net, vx, vy in res["vias"]:
            v = Via()
            v.position = Vector2.from_xy(from_mm(vx), from_mm(vy))
            v.diameter = from_mm(0.60)
            v.drill_diameter = from_mm(0.30)
            if net in net_objs:
                v.net = net_objs[net]
            new_items.append(v)
        if res["has_gnd_zone"] and "GND" in net_objs:
            z = Zone()
            z.layers = [BoardLayer.BL_B_Cu]
            z.net = net_objs["GND"]
            z.clearance = from_mm(0.25)
            z.min_thickness = from_mm(0.25)
            poly = PolygonWithHoles()
            for cx, cy in ((0.5, 0.5), (W - 0.5, 0.5), (W - 0.5, H - 0.5), (0.5, H - 0.5)):
                poly.outline.append(PolyLineNode.from_xy(from_mm(cx), from_mm(cy)))
            poly.outline.closed = True
            z.outline = poly
            new_items.append(z)
        board.create_items(new_items)
        board.push_commit(commit, "route.py")
        board.refill_zones()
        board.save()
        det_route = round(time.monotonic() - t0, 3)
    finally:
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        sock.unlink(missing_ok=True)

    # Run KiCad 11 DRC with --refill-zones
    out_dir = pcb_path.parent / "renders"
    out_dir.mkdir(parents=True, exist_ok=True)
    drc_path = out_dir / "drc_routed.json"
    t1 = time.monotonic()
    drc_run = subprocess.run([cli, "pcb", "drc", "--format", "json", "--severity-all", "--refill-zones", "--output", str(drc_path), str(pcb_path)], capture_output=True, text=True, timeout=60)
    det_drc = round(time.monotonic() - t1, 3)
    drc = json.loads(drc_path.read_text(encoding="utf-8")) if drc_path.is_file() else {}
    unconn = len(drc.get("unconnected_items") or [])
    errs = [f"{v.get('type')}: {v.get('description')}" for v in (drc.get("violations") or []) if v.get("severity") == "error"]
    if drc_run.returncode != 0 and not drc_path.is_file():
        errs.append(f"drc failed: {drc_run.stderr[-200:].strip()}")

    det_render = 0.0
    if render:
        m_dir = kicad_lib.index().model_dir
        dvar = ["-D", f"KICAD10_3DMODEL_DIR={m_dir}"] if m_dir else []
        jobs = [
            [cli, "pcb", "render", "--side", "top", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / "routed_3d_top.png"), str(pcb_path)],
            [cli, "pcb", "render", "--side", "bottom", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / "routed_3d_bottom.png"), str(pcb_path)],
            [cli, "pcb", "export", "svg", "--layers", "F.Cu,B.Cu,Edge.Cuts", "-o", str(out_dir / "routed_copper.svg"), str(pcb_path)],
        ]
        t2 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            [pool.submit(subprocess.run, cmd, capture_output=True, text=True, timeout=60).result() for cmd in jobs]
        det_render = round(time.monotonic() - t2, 3)

    return {
        "ok": unconn == 0 and len(errs) == 0,
        "failed_nets": [],
        "unconnected": unconn,
        "errors": errs,
        "tracks": len(res["tracks"]),
        "vias": len(res["vias"]),
        "det_route_sec": det_route,
        "det_drc_sec": det_drc,
        "det_render_sec": det_render,
    }


def main(argv: list[str] | None = None) -> int:
    try:
        import kipy  # noqa: F401
    except ImportError:
        py = _find_ipc_python()
        if py and os.path.abspath(py) != os.path.abspath(sys.executable):
            os.execv(py, [py, "-B", __file__, *(argv if argv is not None else sys.argv[1:])])
        raise
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("target", type=pathlib.Path, help=".kicad_pcb file or project directory")
    ap.add_argument("--render", action="store_true", help="Render routed 3D + 2D copper views")
    args = ap.parse_args(argv)
    pcb_path = args.target if args.target.suffix == ".kicad_pcb" else next((args.target / "board").glob("*.kicad_pcb"))
    rep = route_pcb(pcb_path, render=args.render)
    print(f"ROUTE ok={rep['ok']} tracks={rep['tracks']} vias={rep['vias']} unconnected={rep['unconnected']} errors={len(rep['errors'])} DET_ROUTE={rep['det_route_sec']:.3f}s DET_DRC={rep['det_drc_sec']:.3f}s DET_RENDER={rep['det_render_sec']:.3f}s")
    for e in rep["errors"]:
        print(f"ERR {e}", file=sys.stderr)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
