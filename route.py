#!/usr/bin/env python3
"""Deterministic 2-layer octilinear A* grid router + solid B.Cu GND pour over headless KiCad 11 IPC."""
from __future__ import annotations

import argparse
import array
import collections
import dataclasses
import heapq
import math
import os
import pathlib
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

_POWER_NAMES = frozenset({"VCC", "VDD", "V9_IN", "VREF", "+16V", "-16V", "+15V", "-15V", "3V3", "5V", "9V", "VIN", "VBUS"})
_DIRS = ((1, 0, 20000), (-1, 0, 20000), (0, 1, 20000), (0, -1, 20000), (1, 1, 28284), (1, -1, 28284), (-1, 1, 28284), (-1, -1, 28284))


def _is_power(net: str) -> bool:
    u = net.upper().lstrip("/")
    return u in _POWER_NAMES or (u.startswith(("+", "-")) and u.endswith("V"))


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
    npth: bool = False


class GridRouter:
    def __init__(self, width_mm: float, height_mm: float, pads: list[Pad], *, grid_mm: float = 0.125, clearance_mm: float = 0.22, edge_mm: float = 0.55):
        self.w = width_mm
        self.h = height_mm
        self.pads = pads
        self.g = grid_mm
        self.clr = clearance_mm
        self.edge = edge_mm
        self.nx = int(round(width_mm / grid_mm)) + 1
        self.ny = int(round(height_mm / grid_mm)) + 1
        self._lsz = self.nx * self.ny
        total = 2 * self._lsz
        self._stamp = array.array("I", [0]) * total
        self._g = array.array("I", [0]) * total
        self._parent = array.array("i", [-1]) * total
        self._sid = 0
        self.routed_segs: list[tuple[str, int, float, float, float, float, float]] = []
        self.routed_vias: list[tuple[str, float, float]] = []
        self.routed_cells: dict[str, set[int]] = {}

    def _gp(self, x: float, y: float) -> tuple[int, int]:
        return max(0, min(self.nx - 1, int(round(x / self.g)))), max(0, min(self.ny - 1, int(round(y / self.g))))

    def _mp(self, gx: int, gy: int) -> tuple[float, float]:
        return round(gx * self.g, 4), round(gy * self.g, 4)

    def _st(self, lay: int, gx: int, gy: int) -> int:
        return (lay * self.ny + gy) * self.nx + gx

    def _mark_rect_inflated(self, buf: bytearray, xmin: float, ymin: float, xmax: float, ymax: float, rad: float, val: int = 1) -> None:
        nx, ny, g = self.nx, self.ny, self.g
        x0 = max(0, int(math.floor((xmin - rad) / g)))
        x1 = min(nx - 1, int(math.ceil((xmax + rad) / g)))
        y0 = max(0, int(math.floor((ymin - rad) / g)))
        y1 = min(ny - 1, int(math.ceil((ymax + rad) / g)))
        r2 = rad * rad + 1e-9
        for gy in range(y0, y1 + 1):
            y = gy * g
            dy = xmin - xmin  # 0.0
            if y < ymin:
                dy = ymin - y
            elif y > ymax:
                dy = y - ymax
            dy2 = dy * dy
            if dy2 > r2:
                continue
            row = gy * nx
            for gx in range(x0, x1 + 1):
                x = gx * g
                if x < xmin:
                    dx = xmin - x
                elif x > xmax:
                    dx = x - xmax
                else:
                    dx = 0.0
                if dx * dx + dy2 <= r2:
                    buf[row + gx] = val

    def _mark_capsule(self, buf: bytearray, x1: float, y1: float, x2: float, y2: float, rad: float, val: int = 1) -> None:
        nx, ny, g = self.nx, self.ny, self.g
        dx, dy = x2 - x1, y2 - y1
        len2 = dx * dx + dy * dy
        r2 = rad * rad + 1e-9
        y0 = max(0, int(math.floor((min(y1, y2) - rad) / g)))
        y1_i = min(ny - 1, int(math.ceil((max(y1, y2) + rad) / g)))
        if len2 < 1e-12:
            x0 = max(0, int(math.floor((x1 - rad) / g)))
            x1_i = min(nx - 1, int(math.ceil((x1 + rad) / g)))
            for gy in range(y0, y1_i + 1):
                dd_y = (gy * g - y1) ** 2
                if dd_y > r2:
                    continue
                row = gy * nx
                for gx in range(x0, x1_i + 1):
                    if (gx * g - x1) ** 2 + dd_y <= r2:
                        buf[row + gx] = val
            return
        inv_len2 = 1.0 / len2
        abs_dy = abs(dy)
        x_lo_all = min(x1, x2) - rad
        x_hi_all = max(x1, x2) + rad
        for gy in range(y0, y1_i + 1):
            y = gy * g
            if abs_dy > 1e-9:
                ta = max(0.0, min(1.0, (y - rad - y1) / dy))
                tb = max(0.0, min(1.0, (y + rad - y1) / dy))
                xa, xb = x1 + ta * dx, x1 + tb * dx
                x0 = max(0, int(math.floor((min(xa, xb) - rad) / g)))
                x1_i = min(nx - 1, int(math.ceil((max(xa, xb) + rad) / g)))
            else:
                x0 = max(0, int(math.floor(x_lo_all / g)))
                x1_i = min(nx - 1, int(math.ceil(x_hi_all / g)))
            row = gy * nx
            py_y1 = y - y1
            for gx in range(x0, x1_i + 1):
                px_x1 = gx * g - x1
                t = (px_x1 * dx + py_y1 * dy) * inv_len2
                if t < 0.0:
                    t = 0.0
                elif t > 1.0:
                    t = 1.0
                ex = px_x1 - t * dx
                ey = py_y1 - t * dy
                if ex * ex + ey * ey <= r2:
                    buf[row + gx] = val

    def _mark_edges(self, bufs: tuple[bytearray, ...], margin_mm: float | None = None) -> None:
        nx, ny, g = self.nx, self.ny, self.g
        m = self.edge if margin_mm is None else margin_mm
        em = max(1, int(math.ceil(m / g)))
        for gy in range(ny):
            row = gy * nx
            if gy < em or gy >= ny - em:
                for b in bufs:
                    b[row : row + nx] = b"\x01" * nx
            else:
                for b in bufs:
                    b[row : row + em] = b"\x01" * em
                    b[row + nx - em : row + nx] = b"\x01" * em

    def _build_masks(self, cur_net: str, track_w: float) -> tuple[list[bytearray], bytearray]:
        lsz = self._lsz
        blocked = [bytearray(lsz), bytearray(lsz)]
        via_blk = bytearray(lsz)
        self._mark_edges((blocked[0], blocked[1]), self.edge + track_w / 2.0)
        self._mark_edges((via_blk,), self.edge + 0.35)

        pad_infl = self.clr + track_w / 2.0
        via_infl = self.clr + 0.35
        npth_clr = max(self.clr, 0.30)
        for p in self.pads:
            if p.npth:
                self._mark_rect_inflated(blocked[0], p.xmin, p.ymin, p.xmax, p.ymax, npth_clr + track_w / 2.0, 1)
                self._mark_rect_inflated(blocked[1], p.xmin, p.ymin, p.xmax, p.ymax, npth_clr + track_w / 2.0, 1)
                self._mark_rect_inflated(via_blk, p.xmin, p.ymin, p.xmax, p.ymax, npth_clr + 0.35, 1)
            elif p.net == cur_net:
                self._mark_rect_inflated(via_blk, p.xmin, p.ymin, p.xmax, p.ymax, 0.35, 1)
            else:
                for lay in p.layers:
                    self._mark_rect_inflated(blocked[lay], p.xmin, p.ymin, p.xmax, p.ymax, pad_infl, 1)
                self._mark_rect_inflated(via_blk, p.xmin, p.ymin, p.xmax, p.ymax, via_infl, 1)

        for net, lay, x1, y1, x2, y2, w in self.routed_segs:
            if net == cur_net:
                continue
            self._mark_capsule(blocked[lay], x1, y1, x2, y2, self.clr + (w + track_w) / 2.0, 1)
            self._mark_capsule(via_blk, x1, y1, x2, y2, self.clr + w / 2.0 + 0.35, 1)

        for net, vx, vy in self.routed_vias:
            if net == cur_net:
                self._mark_capsule(via_blk, vx, vy, vx, vy, 0.60, 1)
                continue
            r = 0.30 + self.clr + track_w / 2.0
            self._mark_capsule(blocked[0], vx, vy, vx, vy, r, 1)
            self._mark_capsule(blocked[1], vx, vy, vx, vy, r, 1)
            self._mark_capsule(via_blk, vx, vy, vx, vy, 0.60 + self.clr, 1)

        return blocked, via_blk

    def _is_trapped(self, seeds: list[int], goal_set: set[int], blocked: list[bytearray], via_blk: bytearray, limit: int = 48) -> bool:
        nx, ny, lsz = self.nx, self.ny, self._lsz
        seen = set(seeds)
        q = collections.deque(seeds)
        while q and len(seen) < limit:
            st = q.popleft()
            if st in goal_set:
                return False
            lay, rem = divmod(st, lsz)
            gy, gx = divmod(rem, nx)
            blk_l = blocked[lay]
            for dx, dy, _ in _DIRS[:4]:
                nx_, ny_ = gx + dx, gy + dy
                if 0 <= nx_ < nx and 0 <= ny_ < ny:
                    nidx = ny_ * nx + nx_
                    nst = lay * lsz + nidx
                    if nst not in seen and (blk_l[nidx] == 0 or nst in goal_set):
                        seen.add(nst)
                        q.append(nst)
            olay = 1 - lay
            nst = olay * lsz + rem
            if nst not in seen and via_blk[rem] == 0 and (blocked[olay][rem] == 0 or nst in goal_set):
                seen.add(nst)
                q.append(nst)
        return len(seen) < limit

    def _astar(
        self,
        starts: list[int],
        goals: set[int],
        blocked: list[bytearray],
        via_blk: bytearray,
        cancel: threading.Event | None = None,
    ) -> list[int] | None:
        nx, ny, lsz = self.nx, self.ny, self._lsz
        if self._is_trapped(starts, goals, blocked, via_blk):
            return None
        if len(goals) <= 4 and self._is_trapped(list(goals), set(starts), blocked, via_blk):
            return None

        gxmin, gxmax, gymin, gymax = nx, -1, ny, -1
        for st in goals:
            rem = st % lsz
            gy, gx = divmod(rem, nx)
            if gx < gxmin:
                gxmin = gx
            if gx > gxmax:
                gxmax = gx
            if gy < gymin:
                gymin = gy
            if gy > gymax:
                gymax = gy

        self._sid += 1
        if self._sid >= 0x7FFFFFF0:
            self._stamp = array.array("I", [0]) * (2 * lsz)
            self._sid = 1
        sid = self._sid
        stamp, g_arr, parent = self._stamp, self._g, self._parent

        pq: list[tuple[int, int, int, int]] = []
        for st in starts:
            stamp[st] = sid
            g_arr[st] = 0
            parent[st] = -1
            rem = st % lsz
            gy, gx = divmod(rem, nx)
            dx = gxmin - gx if gx < gxmin else (gx - gxmax if gx > gxmax else 0)
            dy = gymin - gy if gy < gymin else (gy - gymax if gy > gymax else 0)
            h0 = (dx + dy) * 20000 - 11716 * (dx if dx < dy else dy)
            heapq.heappush(pq, (h0, 0, st, -1))

        pops = 0
        while pq:
            if cancel and (pops & 1023) == 0 and cancel.is_set():
                return None
            pops += 1
            _, neg_cost, st, pdir = heapq.heappop(pq)
            cost = -neg_cost
            if stamp[st] == sid and cost > g_arr[st]:
                continue
            if st in goals:
                path = []
                cur = st
                while cur != -1:
                    path.append(cur)
                    cur = parent[cur]
                path.reverse()
                return path

            lay, rem = divmod(st, lsz)
            gy, gx = divmod(rem, nx)
            blk_l = blocked[lay]
            base = lay * lsz
            for di, (dx, dy, sc) in enumerate(_DIRS):
                nx_, ny_ = gx + dx, gy + dy
                if nx_ < 0 or nx_ >= nx or ny_ < 0 or ny_ >= ny:
                    continue
                nidx = ny_ * nx + nx_
                nst = base + nidx
                if blk_l[nidx] and nst not in goals:
                    continue
                if dx and dy and (blk_l[gy * nx + nx_] or blk_l[ny_ * nx + gx]):
                    continue
                step = sc if lay == 0 else (sc * 5) // 4
                nc = cost + step + (6000 if pdir != -1 and pdir != di else 0)
                if stamp[nst] != sid or nc < g_arr[nst]:
                    stamp[nst] = sid
                    g_arr[nst] = nc
                    parent[nst] = st
                    hdx = gxmin - nx_ if nx_ < gxmin else (nx_ - gxmax if nx_ > gxmax else 0)
                    hdy = gymin - ny_ if ny_ < gymin else (ny_ - gymax if ny_ > gymax else 0)
                    h = (hdx + hdy) * 20000 - 11716 * (hdx if hdx < hdy else hdy)
                    heapq.heappush(pq, (nc + h, -nc, nst, di))

            # Layer switch via
            olay = 1 - lay
            nst = olay * lsz + rem
            if via_blk[rem] == 0 and (blocked[olay][rem] == 0 or nst in goals):
                nc = cost + 120000
                if stamp[nst] != sid or nc < g_arr[nst]:
                    stamp[nst] = sid
                    g_arr[nst] = nc
                    parent[nst] = st
                    hdx = gxmin - gx if gx < gxmin else (gx - gxmax if gx > gxmax else 0)
                    hdy = gymin - gy if gy < gymin else (gy - gymax if gy > gymax else 0)
                    h = (hdx + hdy) * 20000 - 11716 * (hdx if hdx < hdy else hdy)
                    heapq.heappush(pq, (nc + h, -nc, nst, -1))
        return None

    def _commit_path(self, net: str, track_w: float, path: list[int], start_xy: tuple[float, float] | None, end_xy: tuple[float, float] | None) -> None:
        nx, lsz = self.nx, self._lsz
        cells = self.routed_cells.setdefault(net, set())
        cells.update(path)
        segs: list[tuple[int, float, float, float, float]] = []
        vias: list[tuple[float, float]] = []
        i = 0
        while i < len(path):
            lay = path[i] // lsz
            j = i
            while j + 1 < len(path) and (path[j + 1] // lsz) == lay:
                j += 1
            pts = [self._mp((path[k] % lsz) % nx, (path[k] % lsz) // nx) for k in range(i, j + 1)]
            if i == 0 and start_xy and math.hypot(pts[0][0] - start_xy[0], pts[0][1] - start_xy[1]) > 1e-3:
                pts.insert(0, start_xy)
            if j == len(path) - 1 and end_xy and math.hypot(pts[-1][0] - end_xy[0], pts[-1][1] - end_xy[1]) > 1e-3:
                pts.append(end_xy)
            simp = [pts[0]]
            for p in pts[1:]:
                if math.hypot(p[0] - simp[-1][0], p[1] - simp[-1][1]) < 1e-4:
                    continue
                if len(simp) >= 2:
                    a, b = simp[-2], simp[-1]
                    abx, aby = b[0] - a[0], b[1] - a[1]
                    bpx, bpy = p[0] - b[0], p[1] - b[1]
                    ab_len = math.hypot(abx, aby)
                    if ab_len > 1e-9 and (abx * bpx + aby * bpy) > 0.0:
                        perp = abs(abx * bpy - aby * bpx) / ab_len
                        if perp < 1e-4:
                            simp[-1] = p
                            continue
                simp.append(p)
            for a, b in zip(simp, simp[1:]):
                segs.append((lay, a[0], a[1], b[0], b[1]))
            if j + 1 < len(path):
                rem = path[j] % lsz
                vias.append(self._mp(rem % nx, rem // nx))
            i = j + 1
        for lay, x1, y1, x2, y2 in segs:
            self.routed_segs.append((net, lay, x1, y1, x2, y2, track_w))
        for vx, vy in vias:
            self.routed_vias.append((net, vx, vy))

    def _escape_smd_gnd(self, gnd_net: str, pad: Pad, blocked: list[bytearray], via_blk: bytearray, gnd_escaped: set[tuple[int, int]]) -> bool:
        nx, ny = self.nx, self.ny
        sx, sy = self._gp(pad.x, pad.y)
        # Compute outward unit vector away from nearby non-self pads (so vias fan OUTWARD, never under ICs!)
        near = [(p.x, p.y) for p in self.pads if p is not pad and math.hypot(p.x - pad.x, p.y - pad.y) <= 6.0]
        if near:
            cx = sum(p[0] for p in near) / len(near)
            cy = sum(p[1] for p in near) / len(near)
            vx, vy = pad.x - cx, pad.y - cy
            vl = math.hypot(vx, vy)
            ox, oy = (vx / vl, vy / vl) if vl > 1e-6 else (0.0, 0.0)
        else:
            ox, oy = 0.0, 0.0

        pq: list[tuple[float, int, int, int]] = [(0.0, 0, sx, sy)]
        prev: dict[tuple[int, int], tuple[int, int] | None] = {(sx, sy): None}
        while pq:
            _, dist, gx, gy = heapq.heappop(pq)
            idx = gy * nx + gx
            hit_existing = 0 < dist <= 6 and (gx, gy) in gnd_escaped
            hit_via = dist > 0 and via_blk[idx] == 0 and blocked[1][idx] == 0
            if hit_existing or hit_via:
                path: list[int] = []
                cur: tuple[int, int] | None = (gx, gy)
                while cur is not None:
                    path.append(self._st(0, cur[0], cur[1]))
                    gnd_escaped.add(cur)
                    cur = prev[cur]
                path.reverse()
                self._commit_path(gnd_net, 0.20, path, (pad.x, pad.y), None)
                if hit_via and not hit_existing:
                    mx, my = self._mp(gx, gy)
                    self.routed_vias.append((gnd_net, mx, my))
                return True
            if dist >= 32:
                continue
            for dx, dy, _ in _DIRS[:4]:
                nx_, ny_ = gx + dx, gy + dy
                if 0 <= nx_ < nx and 0 <= ny_ < ny and (nx_, ny_) not in prev and blocked[0][ny_ * nx + nx_] == 0:
                    prev[(nx_, ny_)] = (gx, gy)
                    nd = dist + 1
                    score = nd - 0.5 * ((nx_ - sx) * ox + (ny_ - sy) * oy)
                    heapq.heappush(pq, (score, nd, nx_, ny_))
        return False

    def _verify_gnd_pour(self, gnd_net: str, gnd_pads: list[Pad], cancel: threading.Event | None) -> bool:
        """Verify all B.Cu GND anchors (THT pads + GND vias) share one B.Cu pour component; bridge any split island."""
        nx, ny, lsz = self.nx, self.ny, self._lsz
        anchors: list[tuple[int, int]] = [self._gp(p.x, p.y) for p in gnd_pads if 1 in p.layers]
        anchors += [self._gp(vx, vy) for net, vx, vy in self.routed_vias if net == gnd_net]
        if len(anchors) <= 1:
            return True

        pour_blk = bytearray(lsz)
        self._mark_edges((pour_blk,))
        for p in self.pads:
            if p.npth:
                self._mark_rect_inflated(pour_blk, p.xmin, p.ymin, p.xmax, p.ymax, 0.42, 1)
            elif p.net != gnd_net and 1 in p.layers:
                self._mark_rect_inflated(pour_blk, p.xmin, p.ymin, p.xmax, p.ymax, 0.38, 1)
        for net, lay, x1, y1, x2, y2, w in self.routed_segs:
            if net != gnd_net and lay == 1:
                self._mark_capsule(pour_blk, x1, y1, x2, y2, w / 2.0 + 0.38, 1)
        for net, vx, vy in self.routed_vias:
            if net != gnd_net:
                self._mark_capsule(pour_blk, vx, vy, vx, vy, 0.68, 1)
        for gx, gy in anchors:
            pour_blk[gy * nx + gx] = 0

        # BFS from anchor[0] across B.Cu pour
        visited = bytearray(lsz)
        q = collections.deque([anchors[0]])
        visited[anchors[0][1] * nx + anchors[0][0]] = 1
        while q:
            gx, gy = q.popleft()
            for dx, dy, _ in _DIRS[:4]:
                nx_, ny_ = gx + dx, gy + dy
                if 0 <= nx_ < nx and 0 <= ny_ < ny:
                    idx = ny_ * nx + nx_
                    if not visited[idx] and not pour_blk[idx]:
                        visited[idx] = 1
                        q.append((nx_, ny_))

        disconnected = [(gx, gy) for gx, gy in anchors if not visited[gy * nx + gx]]
        if not disconnected:
            return True
        main_goals = {self._st(1, gx, gy) for gx, gy in anchors if visited[gy * nx + gx]}
        blocked, via_blk = self._build_masks(gnd_net, 0.25)
        for gx, gy in disconnected:
            if cancel and cancel.is_set():
                return False
            path = self._astar([self._st(1, gx, gy)], main_goals, blocked, via_blk, cancel=cancel)
            if not path:
                return False
            self._commit_path(gnd_net, 0.25, path, None, None)
            main_goals.add(self._st(1, gx, gy))
            blocked, via_blk = self._build_masks(gnd_net, 0.25)
        return True

    def _route_net(self, net: str, net_pads: list[Pad], cancel: threading.Event | None = None) -> bool:
        fine = any(min(p.xmax - p.xmin, p.ymax - p.ymin) <= 0.55 for p in net_pads)
        tw = 0.40 if (_is_power(net) and not fine) else 0.20
        blocked, via_blk = self._build_masks(net, tw)

        # Start MST from the most open (widest) pad so fine-pitch pins always search OUTWARD as target
        ordered = sorted(net_pads, key=lambda p: -min(p.xmax - p.xmin, p.ymax - p.ymin))
        connected = [ordered[0]]
        remaining = list(ordered[1:])
        tree_cells: set[int] = {self._st(lay, *self._gp(ordered[0].x, ordered[0].y)) for lay in ordered[0].layers}
        # Absorb pads already electrically overlapping in copper on a shared layer (e.g. card_edge_500 fingers, SOT-223 tab)
        changed = True
        while changed and remaining:
            changed = False
            still: list[Pad] = []
            for p in remaining:
                if any(
                    (set(p.layers) & set(c.layers))
                    and p.xmin <= c.xmax + 1e-3 and p.xmax >= c.xmin - 1e-3
                    and p.ymin <= c.ymax + 1e-3 and p.ymax >= c.ymin - 1e-3
                    for c in connected
                ):
                    connected.append(p)
                    tree_cells.update(self._st(lay, *self._gp(p.x, p.y)) for lay in p.layers)
                    changed = True
                else:
                    still.append(p)
            remaining = still

        while remaining:
            best_i, best_d = 0, 1e9
            for i, p in enumerate(remaining):
                d = min(math.hypot(p.x - c.x, p.y - c.y) for c in connected)
                if d < best_d:
                    best_i, best_d = i, d
            target = remaining.pop(best_i)
            tgx, tgy = self._gp(target.x, target.y)
            starts = [self._st(lay, tgx, tgy) for lay in target.layers]
            path = self._astar(starts, tree_cells, blocked, via_blk, cancel=cancel)
            if not path:
                return False
            end_st = path[-1]
            end_lay, rem = divmod(end_st, self._lsz)
            ex, ey = self._mp(rem % self.nx, rem // self.nx)
            end_xy = next(
                ((c.x, c.y) for c in connected if end_lay in c.layers and c.xmin - self.g <= ex <= c.xmax + self.g and c.ymin - self.g <= ey <= c.ymax + self.g),
                None,
            )
            self._commit_path(net, tw, path, (target.x, target.y), end_xy)
            tree_cells.update(path)
            connected.append(target)
        return True

    def route_all(self, cancel: threading.Event | None = None) -> dict:
        by_net: dict[str, list[Pad]] = {}
        for p in self.pads:
            if p.net and not p.npth:
                by_net.setdefault(p.net, []).append(p)
        gnd_cands = [n for n in by_net if kicad_lib.is_gnd(n)]
        gnd_net: str | None = max(gnd_cands, key=lambda n: (len(by_net[n]), n == "GND")) if gnd_cands else None

        def _bbox_hp(n: str) -> float:
            ps = by_net[n]
            return (max(p.x for p in ps) - min(p.x for p in ps)) + (max(p.y for p in ps) - min(p.y for p in ps))

        sig_nets = [n for n, ps in by_net.items() if n != gnd_net and len(ps) >= 2]
        def _net_prio(n: str) -> tuple:
            ps = by_net[n]
            is_fine = any(min(p.xmax - p.xmin, p.ymax - p.ymin) <= 0.55 for p in ps)
            is_sprawl_pwr = _is_power(n) and len(ps) > 2
            grp = 0 if (is_fine and not is_sprawl_pwr) else (2 if is_sprawl_pwr else 1)
            return (grp, _bbox_hp(n), n)

        order = sorted(sig_nets, key=_net_prio)
        has_gnd = gnd_net is not None and len(by_net[gnd_net]) > 0
        failed: list[str] = []

        for attempt in range(4):
            self.routed_segs.clear()
            self.routed_vias.clear()
            self.routed_cells.clear()
            failed = []
            gnd_first = (attempt % 2 == 1)

            def _do_gnd_escape() -> bool:
                assert gnd_net is not None
                gnd_escaped = {self._gp(p.x, p.y) for p in by_net[gnd_net] if 1 in p.layers}
                blocked, via_blk = self._build_masks(gnd_net, 0.20)
                for p in by_net[gnd_net]:
                    if cancel and cancel.is_set():
                        return False
                    if 1 not in p.layers:
                        if not self._escape_smd_gnd(gnd_net, p, blocked, via_blk, gnd_escaped):
                            failed.append(gnd_net)
                            return False
                        blocked, via_blk = self._build_masks(gnd_net, 0.20)
                return True

            if has_gnd and gnd_first:
                _do_gnd_escape()
                if cancel and cancel.is_set():
                    return {"ok": False, "cancelled": True, "failed_nets": [gnd_net], "tracks": [], "vias": [], "has_gnd_zone": False, "gnd_net": gnd_net}

            for net in order:
                if cancel and cancel.is_set():
                    return {"ok": False, "cancelled": True, "failed_nets": order, "tracks": [], "vias": [], "has_gnd_zone": False, "gnd_net": gnd_net}
                if not self._route_net(net, by_net[net], cancel=cancel):
                    failed.append(net)

            if has_gnd and not gnd_first and not failed:
                _do_gnd_escape()
                if cancel and cancel.is_set():
                    return {"ok": False, "cancelled": True, "failed_nets": [gnd_net], "tracks": [], "vias": [], "has_gnd_zone": False, "gnd_net": gnd_net}

            if has_gnd and not failed:
                assert gnd_net is not None
                if not self._verify_gnd_pour(gnd_net, by_net[gnd_net], cancel=cancel):
                    failed.append(gnd_net)

            if not failed:
                break
            failed_sigs = sorted((n for n in failed if n != gnd_net), key=_net_prio)
            order = failed_sigs + [n for n in order if n not in failed_sigs]

        return {"ok": len(failed) == 0, "failed_nets": failed, "tracks": self.routed_segs, "vias": self.routed_vias, "has_gnd_zone": has_gnd, "gnd_net": gnd_net or "GND"}


def _find_ipc_python() -> str | None:
    for cand in (os.environ.get("KICAD_IPC_PYTHON"), "/opt/board-graph/.venv-kicad-ipc/bin/python"):
        if cand and pathlib.Path(cand).is_file():
            return cand
    return None


def route_pcb(pcb_path: pathlib.Path, *, render: bool = False, cancel: threading.Event | None = None, stage_renders: bool = False) -> dict:
    from kipy import KiCad
    from kipy.board_types import BoardLayer, PadType, Track, Via, Zone
    from kipy.geometry import PolyLineNode, PolygonWithHoles, Vector2
    from kipy.util import from_mm, to_mm

    cli = kicad_lib.kicad_cli()
    stamp_ms = int(time.time() * 1000)
    sock = pathlib.Path(tempfile.gettempdir()) / f"route-{os.getpid()}-{stamp_ms}.sock"
    err_log = pathlib.Path(tempfile.gettempdir()) / f"route-{os.getpid()}-{stamp_ms}-stderr.log"
    sock.unlink(missing_ok=True)
    err_fh = err_log.open("w+", encoding="utf-8")
    proc = subprocess.Popen([cli, "api-server", "--socket", str(sock), str(pcb_path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_fh, start_new_session=True)
    if cancel is not None and hasattr(cancel, "track"):
        cancel.track(proc)
    t0 = time.monotonic()
    try:
        board = None
        for _ in range(50):
            if cancel and cancel.is_set():
                return {"ok": False, "cancelled": True, "failed_nets": [], "unconnected": -1, "errors": ["cancelled"], "tracks": 0, "vias": 0, "det_route_sec": round(time.monotonic() - t0, 3), "det_drc_sec": 0.0, "det_render_sec": 0.0}
            time.sleep(0.25)
            if proc.poll() is not None:
                break
            try:
                board = KiCad(socket_path=f"ipc://{sock}", timeout_ms=5000).get_board()
                break
            except Exception:
                continue
        if board is None:
            err_fh.flush()
            stderr_txt = err_log.read_text(encoding="utf-8", errors="replace")[-300:].strip()
            raise RuntimeError(f"kicad-cli api-server did not answer for {pcb_path}: {stderr_txt}")

        # Determine exact board bounds strictly from Edge.Cuts shapes (normalized to origin 0,0)
        all_shapes = list(board.get_shapes())
        edge_shapes = [s for s in all_shapes if getattr(s, "layer", None) == BoardLayer.BL_Edge_Cuts]
        if not edge_shapes:
            raise RuntimeError(f"missing Edge.Cuts outline in {pcb_path}")
        xs, ys = [], []
        for s in edge_shapes:
            bb = board.get_item_bounding_box(s)
            xs += [to_mm(bb.pos.x), to_mm(bb.pos.x + bb.size.x)]
            ys += [to_mm(bb.pos.y), to_mm(bb.pos.y + bb.size.y)]
        ox, oy = min(xs), min(ys)
        W, H = max(xs) - ox, max(ys) - oy

        net_objs = {n.name: n for n in board.get_nets()}
        pads: list[Pad] = []
        for p in board.get_pads():
            bb = board.get_item_bounding_box(p)
            is_npth = getattr(p, "pad_type", None) == PadType.PT_NPTH
            if is_npth:
                lays: tuple[int, ...] = (0, 1)
                pnet = ""
            else:
                ps_lays = set(p.padstack.layers)
                ll = ([0] if BoardLayer.BL_F_Cu in ps_lays else []) + ([1] if BoardLayer.BL_B_Cu in ps_lays else [])
                lays = tuple(ll) if ll else (0, 1)
                pnet = p.net.name if p.net else ""
            pads.append(Pad(
                x=to_mm(p.position.x) - ox, y=to_mm(p.position.y) - oy,
                xmin=to_mm(bb.pos.x) - ox, ymin=to_mm(bb.pos.y) - oy,
                xmax=to_mm(bb.pos.x + bb.size.x) - ox, ymax=to_mm(bb.pos.y + bb.size.y) - oy,
                net=pnet, layers=lays, npth=is_npth,
            ))

        res = GridRouter(W, H, pads).route_all(cancel=cancel)
        if not res["ok"]:
            return {"ok": False, "cancelled": res.get("cancelled", False), "failed_nets": res["failed_nets"], "unconnected": -1, "errors": [f"unrouted: {res['failed_nets']}"], "tracks": 0, "vias": 0, "det_route_sec": round(time.monotonic() - t0, 3), "det_drc_sec": 0.0, "det_render_sec": 0.0}

        old_items = list(board.get_tracks()) + list(board.get_vias()) + list(board.get_zones())
        commit = board.begin_commit()
        if old_items:
            board.remove_items(old_items)
        new_items = []
        for net, lay, x1, y1, x2, y2, w in res["tracks"]:
            if net not in net_objs:
                raise RuntimeError(f"routed track net {net!r} missing from board nets")
            tr = Track()
            tr.start = Vector2.from_xy(from_mm(x1 + ox), from_mm(y1 + oy))
            tr.end = Vector2.from_xy(from_mm(x2 + ox), from_mm(y2 + oy))
            tr.width = from_mm(w)
            tr.layer = BoardLayer.BL_F_Cu if lay == 0 else BoardLayer.BL_B_Cu
            tr.net = net_objs[net]
            new_items.append(tr)
        for net, vx, vy in res["vias"]:
            if net not in net_objs:
                raise RuntimeError(f"routed via net {net!r} missing from board nets")
            v = Via()
            v.position = Vector2.from_xy(from_mm(vx + ox), from_mm(vy + oy))
            v.diameter = from_mm(0.60)
            v.drill_diameter = from_mm(0.30)
            v.net = net_objs[net]
            new_items.append(v)
        gnd_net = res.get("gnd_net") or "GND"
        if res["has_gnd_zone"] and gnd_net in net_objs:
            z = Zone()
            z.layers = [BoardLayer.BL_B_Cu]
            z.net = net_objs[gnd_net]
            z.clearance = from_mm(0.25)
            z.min_thickness = from_mm(0.25)
            poly = PolygonWithHoles()
            for cx, cy in ((0.5, 0.5), (W - 0.5, 0.5), (W - 0.5, H - 0.5), (0.5, H - 0.5)):
                poly.outline.append(PolyLineNode.from_xy(from_mm(cx + ox), from_mm(cy + oy)))
            poly.outline.closed = True
            z.outline = poly
            new_items.append(z)
        if cancel and cancel.is_set():
            return {"ok": False, "cancelled": True, "failed_nets": [], "unconnected": -1, "errors": ["cancelled"], "tracks": 0, "vias": 0, "det_route_sec": round(time.monotonic() - t0, 3), "det_drc_sec": 0.0, "det_render_sec": 0.0}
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
            proc.wait(timeout=5)
        except Exception:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        err_fh.close()
        err_log.unlink(missing_ok=True)
        sock.unlink(missing_ok=True)

    if cancel and cancel.is_set():
        return {"ok": False, "cancelled": True, "failed_nets": [], "unconnected": -1, "errors": ["cancelled"], "tracks": len(res["tracks"]), "vias": len(res["vias"]), "det_route_sec": det_route, "det_drc_sec": 0.0, "det_render_sec": 0.0}
    stage_dir = pcb_path.parent / "_renders_routed"
    if stage_dir.exists():
        import shutil
        shutil.rmtree(stage_dir, ignore_errors=True)
    stage_dir.mkdir(parents=True, exist_ok=True)
    drc = kicad_lib.run_drc(pcb_path, stage_dir / "drc_routed.json", refill_zones=True, allow_unconnected=False)
    errs = list(drc["errors"])
    det_render = 0.0
    if cancel and cancel.is_set():
        return {"ok": False, "cancelled": True, "failed_nets": [], "unconnected": drc["unconnected"], "errors": ["cancelled"], "tracks": len(res["tracks"]), "vias": len(res["vias"]), "det_route_sec": det_route, "det_drc_sec": drc["det_drc_sec"], "det_render_sec": 0.0}
    if render:
        _, r_errs, det_render = kicad_lib.render_views(pcb_path, stage_dir, prefix="", include_iso=True, svg_layers="F.Cu,B.Cu,Edge.Cuts")
        errs += r_errs
    ok = drc["unconnected"] == 0 and len(errs) == 0
    if not stage_renders and ok:
        kicad_lib.atomic_swap_dir(stage_dir, pcb_path.parent / "renders")

    return {
        "ok": ok,
        "failed_nets": [],
        "unconnected": drc["unconnected"],
        "errors": errs,
        "tracks": len(res["tracks"]),
        "vias": len(res["vias"]),
        "renders_stage": str(stage_dir) if stage_renders else None,
        "det_route_sec": det_route,
        "det_drc_sec": drc["det_drc_sec"],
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
    pcb_path = args.target if args.target.suffix == ".kicad_pcb" else kicad_lib.select_pcb(args.target)
    rep = route_pcb(pcb_path, render=args.render)
    print(f"ROUTE ok={rep['ok']} tracks={rep['tracks']} vias={rep['vias']} unconnected={rep['unconnected']} errors={len(rep['errors'])} DET_ROUTE={rep['det_route_sec']:.3f}s DET_DRC={rep['det_drc_sec']:.3f}s DET_RENDER={rep['det_render_sec']:.3f}s")
    for e in rep["errors"]:
        print(f"ERR {e}", file=sys.stderr)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
