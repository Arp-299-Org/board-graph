#!/usr/bin/env python3
"""Measure track craft on a KiCad board, independent of DRC.

Board track-craft rules:
  via-to-pad gap >= 0.2 mm (JLCPCB minimum solder-mask dam)
  * a single track that turns does so at 45 degrees, never 90; a "chamfer"
    shorter than the track width is a corner, not a chamfer;
  * branches (three or more segments at a point) may leave at 90 or 45;
  * avoid sharp notches in the copper outline; an acute centreline angle is
    only a candidate for inspection, not proof of a notch;
  * a track ends on its pad centre, enters along one of the pad's axes, and
    its end cap stays inside the pad outline;
  * a via never sits inside, touching, or within 0.2 mm (edge to edge) of a same-net pad;
  * tracks into 0402 pads neck to 0.25 mm for at least 0.3 mm beyond the pad
    edge, including end caps, via rings and teardrop copper; narrow pins have no exact
    0.15 mm neck requirement, and a short narrower escape may be needed;
  * the bend before a pad sits outside the pad outline;
  * no bend within a via's reach that is not on the via itself.
Corners covered by a same-net pad or via ring are reported separately. An
inspection candidate is not a verified defect and prevents an automatic pass.

Runs under KiCad's Python on Linux, through the guarded runner:
    python3 scripts/kicad_runner.py offline --project board --script tools/kicad/check_track_craft.py -- --board board.kicad_pcb
Exit status 1 when any rule fails.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import re
import sys
from collections import defaultdict

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import kicad_rules_geom as _rg  # noqa: E402
import kicad_sexp as _sexp  # noqa: E402


class _Uuid:
    def __init__(self, value: str) -> None: self._v = value
    def AsString(self) -> str: return self._v


class _Vec2:
    def __init__(self, x: int, y: int) -> None: self.x, self.y = int(x), int(y)


class _Box2:
    def __init__(self, origin: _Vec2, size: _Vec2) -> None:
        self._l, self._t, self._r, self._b = origin.x, origin.y, origin.x + size.x, origin.y + size.y
    def GetLeft(self) -> int: return self._l
    def GetTop(self) -> int: return self._t
    def GetRight(self) -> int: return self._r
    def GetBottom(self) -> int: return self._b
    def Intersects(self, other: _Box2) -> bool:
        return not (self._r < other._l or other._r < self._l or self._b < other._t or other._b < self._t)


class _PcbnewCompat:
    F_Cu, B_Cu = 0, 31
    PAD_SHAPE_CIRCLE, PAD_SHAPE_RECTANGLE, PAD_SHAPE_OVAL, PAD_SHAPE_ROUNDRECT = 0, 1, 2, 4
    PAD_ATTRIB_PTH, PAD_ATTRIB_SMD, PAD_ATTRIB_NPTH, SHAPE_T_POLY = 0, 1, 2, 5
    VECTOR2I, BOX2I = _Vec2, _Box2
    @staticmethod
    def ToMM(val: int) -> float: return float(val) / 1_000_000.0
    @staticmethod
    def FromMM(val: float) -> int: return int(round(float(val) * 1_000_000.0))


try:
    import pcbnew  # type: ignore[import-not-found]
except ImportError:
    pcbnew = _PcbnewCompat
mm = pcbnew.ToMM
CLR = 0.2

_SHAPE_MAP = {
    "circle": _PcbnewCompat.PAD_SHAPE_CIRCLE,
    "rect": _PcbnewCompat.PAD_SHAPE_RECTANGLE,
    "oval": _PcbnewCompat.PAD_SHAPE_OVAL,
    "roundrect": _PcbnewCompat.PAD_SHAPE_ROUNDRECT,
}
_ATTR_MAP = {"thru_hole": _PcbnewCompat.PAD_ATTRIB_PTH, "smd": _PcbnewCompat.PAD_ATTRIB_SMD, "np_thru_hole": _PcbnewCompat.PAD_ATTRIB_NPTH}


def _pt_in_poly(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    if len(poly) < 3:
        return False
    x1, y1 = poly[-1]
    for x2, y2 in poly:
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
        x1, y1 = x2, y2
    return inside


def _dist_pt_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


class _EffShape:
    def __init__(self, pad: _Pad, layer: int) -> None:
        self._pad, self._layer = pad, layer

    def Distance(self, pt: _Vec2) -> int:
        depth = pad_boundary_depth(self._pad, self._layer, mm(pt.x), mm(pt.y))
        if depth is None:
            return 0
        return pcbnew.FromMM(max(0.0, -depth))


class _Pad:
    def __init__(self, data: dict) -> None:
        self._d = data
        self.m_Uuid = _Uuid(data["uuid"])
    def GetNumber(self) -> str: return self._d["number"]
    def GetNetname(self) -> str: return self._d["net"]
    def GetShape(self, _layer=None) -> int: return self._d["shape"]
    def GetAttribute(self) -> int: return self._d["attr"]
    def GetPosition(self) -> _Vec2: return _Vec2(pcbnew.FromMM(self._d["cx"]), pcbnew.FromMM(self._d["cy"]))
    def ShapePos(self, _layer=None) -> _Vec2: return self.GetPosition()
    def GetSize(self, _layer=None) -> _Vec2: return _Vec2(pcbnew.FromMM(self._d["sx"]), pcbnew.FromMM(self._d["sy"]))
    def GetOrientationDegrees(self) -> float: return self._d["angle"]
    def GetRoundRectRadiusRatio(self, _layer=None) -> float: return self._d["rr"]
    def IsOnLayer(self, layer: int) -> bool: return int(layer) in self._d["layers"]
    def GetEffectiveShape(self, layer: int) -> _EffShape: return _EffShape(self, layer)
    def GetBoundingBox(self) -> _Box2:
        hx, hy = _rg.rotated_pad_aabb_half(self._d["sx"], self._d["sy"], self._d["angle"])
        cx, cy = self._d["cx"], self._d["cy"]
        return _Box2(_Vec2(pcbnew.FromMM(cx - hx), pcbnew.FromMM(cy - hy)), _Vec2(pcbnew.FromMM(2 * hx), pcbnew.FromMM(2 * hy)))
    def HitTest(self, pt: _Vec2, _acc: int = 0, layer: int = 0) -> bool:
        if not self.IsOnLayer(layer):
            return False
        depth = pad_boundary_depth(self, layer, mm(pt.x), mm(pt.y))
        return depth is not None and depth >= -1e-6


class _Footprint:
    def __init__(self, ref: str, fpid: str, pads: list[_Pad], graphics: list | None = None) -> None:
        self._ref, self._fpid, self._pads, self._graphics = ref, fpid, pads, list(graphics or [])
    def GetReference(self) -> str: return self._ref
    def GetFPIDAsString(self) -> str: return self._fpid
    def Pads(self) -> list[_Pad]: return self._pads
    def GraphicalItems(self) -> list: return self._graphics


class _CopperShape:
    def __init__(
        self,
        shape_kind: int,
        net: str,
        layer: int,
        pts: list[tuple[float, float]],
        *,
        width: float = 0.0,
        radius: float = 0.0,
        uuid: str = "",
    ) -> None:
        self._shape_kind, self._net, self._layer = shape_kind, net, layer
        self._pts, self._w, self._r = pts, width, radius
        self.m_Uuid = _Uuid(uuid)

    def GetClass(self) -> str:
        return "PCB_SHAPE"

    def GetShape(self) -> int:
        return self._shape_kind

    def GetNetname(self) -> str:
        return self._net

    def GetLayer(self) -> int:
        return self._layer

    def IsOnCopperLayer(self) -> bool:
        return True

    def IsOnLayer(self, layer: int) -> bool:
        return int(layer) == self._layer

    def GetBoundingBox(self) -> _Box2:
        if self._r > 0 and self._pts:
            cx, cy = self._pts[0]
            pad = self._r + self._w * 0.5
            return _Box2(_Vec2(pcbnew.FromMM(cx - pad), pcbnew.FromMM(cy - pad)),
                         _Vec2(pcbnew.FromMM(2 * pad), pcbnew.FromMM(2 * pad)))
        xs = [p[0] for p in self._pts] or [0.0]
        ys = [p[1] for p in self._pts] or [0.0]
        pad = self._w * 0.5
        l, t, r, b = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
        return _Box2(_Vec2(pcbnew.FromMM(l), pcbnew.FromMM(t)), _Vec2(pcbnew.FromMM(r - l), pcbnew.FromMM(b - t)))

    def HitTest(self, pt: _Vec2, _acc: int = 0) -> bool:
        x, y = mm(pt.x), mm(pt.y)
        if self._shape_kind == _PcbnewCompat.SHAPE_T_POLY:
            return _pt_in_poly(x, y, self._pts)
        if self._r > 0 and self._pts:
            cx, cy = self._pts[0]
            return math.hypot(x - cx, y - cy) <= self._r + self._w * 0.5 + 1e-6
        if len(self._pts) >= 2:
            return _dist_pt_seg(x, y, self._pts[0][0], self._pts[0][1], self._pts[1][0], self._pts[1][1]) <= self._w * 0.5 + 1e-6
        return False


class _Track:
    def __init__(self, net: str, layer: int, ax: float, ay: float, bx: float, by: float, w: float, uuid: str) -> None:
        self._net, self._layer, self._ax, self._ay, self._bx, self._by, self._w = net, layer, ax, ay, bx, by, w
        self.m_Uuid = _Uuid(uuid)

    def GetClass(self) -> str:
        return "PCB_TRACK"

    def GetNetname(self) -> str:
        return self._net

    def GetLayer(self) -> int:
        return self._layer

    def GetStart(self) -> _Vec2:
        return _Vec2(pcbnew.FromMM(self._ax), pcbnew.FromMM(self._ay))

    def GetEnd(self) -> _Vec2:
        return _Vec2(pcbnew.FromMM(self._bx), pcbnew.FromMM(self._by))

    def GetWidth(self) -> int:
        return pcbnew.FromMM(self._w)

    def GetBoundingBox(self) -> _Box2:
        r = self._w * 0.5
        l, t = min(self._ax, self._bx) - r, min(self._ay, self._by) - r
        ri, b = max(self._ax, self._bx) + r, max(self._ay, self._by) + r
        return _Box2(_Vec2(pcbnew.FromMM(l), pcbnew.FromMM(t)), _Vec2(pcbnew.FromMM(ri - l), pcbnew.FromMM(b - t)))

    def HitTest(self, pt: _Vec2, _acc: int = 0) -> bool:
        return _dist_pt_seg(mm(pt.x), mm(pt.y), self._ax, self._ay, self._bx, self._by) <= self._w * 0.5 + 1e-6


class _Via:
    def __init__(self, net: str, x: float, y: float, size: float, layers: set[int], uuid: str) -> None:
        self._net, self._x, self._y, self._size, self._layers = net, x, y, size, layers
        self.m_Uuid = _Uuid(uuid)

    def GetClass(self) -> str:
        return "PCB_VIA"

    def GetNetname(self) -> str:
        return self._net

    def GetPosition(self) -> _Vec2:
        return _Vec2(pcbnew.FromMM(self._x), pcbnew.FromMM(self._y))

    def GetWidth(self, _layer=None) -> int:
        return pcbnew.FromMM(self._size)

    def IsOnLayer(self, layer: int) -> bool:
        return int(layer) in self._layers

    def GetBoundingBox(self) -> _Box2:
        r = self._size * 0.5
        return _Box2(_Vec2(pcbnew.FromMM(self._x - r), pcbnew.FromMM(self._y - r)),
                     _Vec2(pcbnew.FromMM(self._size), pcbnew.FromMM(self._size)))

    def HitTest(self, pt: _Vec2, _acc: int = 0) -> bool:
        return math.hypot(mm(pt.x) - self._x, mm(pt.y) - self._y) <= self._size * 0.5 + 1e-6


class _Zone:
    def __init__(self, net: str, is_rule: bool, polys: dict[int, list[list[tuple[float, float]]]], uuid: str) -> None:
        self._net, self._rule, self._polys = net, is_rule, polys
        self.m_Uuid = _Uuid(uuid)

    def GetNetname(self) -> str:
        return self._net

    def GetIsRuleArea(self) -> bool:
        return self._rule

    def IsOnLayer(self, layer: int) -> bool:
        return int(layer) in self._polys

    def HitTestFilledArea(self, layer: int, pt: _Vec2, _acc: int = 0) -> bool:
        x, y = mm(pt.x), mm(pt.y)
        return any(_pt_in_poly(x, y, poly) for poly in self._polys.get(int(layer), ()))


class _SexpBoard:
    def __init__(self, fps: list[_Footprint], tracks: list, zones: list[_Zone], id_to_name: dict[int, str],
                 drawings: list[_CopperShape] | None = None) -> None:
        self._fps, self._tracks, self._zones, self._id_to_name = fps, tracks, zones, id_to_name
        self._drawings = list(drawings or [])

    def GetFootprints(self) -> list[_Footprint]:
        return self._fps

    def Tracks(self) -> list:
        return self._tracks

    def Zones(self) -> list[_Zone]:
        return self._zones

    def GetDrawings(self) -> list:
        return self._drawings

    def GetStandardLayerName(self, layer: int) -> str:
        return self._id_to_name.get(int(layer), str(layer))


def footprint_is_inch_0402(identifier):
    """Recognize a 0402-inch package token, not e.g. 01005_0402Metric."""
    return bool(re.search(r"(?:^|[_:/-])[CR]?0402(?:[_-]|$)", identifier, re.IGNORECASE))


def pad_boundary_depth(pad, layer, x, y):
    """Signed distance inside standard pad copper, in mm; None for other shapes.

    Rectangles, circles, ovals and rounded rectangles use the pad's own size,
    shape position and rotation. The rounded-rectangle signed-distance formula
    measures its real perimeter, not its bounding box or internal primitives.
    """
    shape = pad.GetShape(layer)
    supported = (pcbnew.PAD_SHAPE_RECTANGLE, pcbnew.PAD_SHAPE_CIRCLE,
                 pcbnew.PAD_SHAPE_OVAL, pcbnew.PAD_SHAPE_ROUNDRECT)
    if shape not in supported:
        return None
    origin, size = pad.ShapePos(layer), pad.GetSize(layer)
    hx, hy = mm(size.x) / 2, mm(size.y) / 2
    if hx <= 0 or hy <= 0:
        return None
    if shape == pcbnew.PAD_SHAPE_RECTANGLE:
        radius = 0.0
    elif shape == pcbnew.PAD_SHAPE_ROUNDRECT:
        radius = 2 * min(hx, hy) * pad.GetRoundRectRadiusRatio(layer)
    else:
        radius = min(hx, hy)
    angle = math.radians(pad.GetOrientationDegrees())
    dx, dy = x - mm(origin.x), y - mm(origin.y)
    local_x = dx * math.cos(angle) - dy * math.sin(angle)
    local_y = dx * math.sin(angle) + dy * math.cos(angle)
    qx, qy = abs(local_x) - (hx - radius), abs(local_y) - (hy - radius)
    signed = math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - radius
    return -signed


def pad_exit_distance(pad, layer, x, y, ux, uy):
    """Distance from an interior point to its actual pad boundary along a ray."""
    depth = pad_boundary_depth(pad, layer, x, y)
    if depth is None or depth < 0:
        return None
    size = pad.GetSize(layer)
    lo, hi = 0.0, math.hypot(mm(size.x), mm(size.y)) + 1
    for _ in range(45):
        mid = (lo + hi) / 2
        if pad_boundary_depth(pad, layer, x + ux * mid, y + uy * mid) >= 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def pad_via_gap(pad, via, layer):
    """Edge gap from KiCad's effective pad copper to the circular via ring."""
    if not pad.IsOnLayer(layer) or not via.IsOnLayer(layer):
        return None
    center = via.GetPosition()
    distance = mm(pad.GetEffectiveShape(layer).Distance(center))
    return max(0.0, distance - mm(via.GetWidth(layer)) / 2)


def _parse_via_layers(via, copper_order: list[str], name_to_id: dict[str, int], all_cu: set[int]) -> set[int]:
    ly = _sexp.child(via, "layers")
    if ly and len(ly) >= 3:
        l0, l1 = str(ly[1]), str(ly[2])
        if l0 in copper_order and l1 in copper_order:
            i0, i1 = copper_order.index(l0), copper_order.index(l1)
            return {name_to_id[n] for n in copper_order[min(i0, i1):max(i0, i1) + 1] if n in name_to_id}
    return set(all_cu)


def _parse_copper_shapes(
    nodes: list,
    name_to_id: dict[str, int],
    all_cu: set[int],
    net_map: dict,
    *,
    transform=None,
) -> list[_CopperShape]:
    out: list[_CopperShape] = []
    for item in nodes:
        if not isinstance(item, list) or not item:
            continue
        tag = str(item[0])
        if tag not in ("gr_poly", "gr_line", "gr_rect", "gr_circle", "fp_poly", "fp_line", "fp_rect", "fp_circle"):
            continue
        ly = _sexp.child(item, "layer")
        if not ly or len(ly) < 2:
            continue
        lid = name_to_id.get(str(ly[1]), -1)
        if lid not in all_cu:
            continue
        uu = _sexp.child(item, "uuid") or _sexp.child(item, "tstamp")
        uid = str(uu[1]) if uu and len(uu) >= 2 else ""
        net = _rg.resolve_item_net(item, net_map)
        w_node = _sexp.child(item, "width") or _sexp.child(item, "stroke")
        width = 0.0
        if w_node and w_node[0] == "width" and len(w_node) >= 2:
            width = float(w_node[1])
        elif w_node and w_node[0] == "stroke":
            sw = _sexp.child(w_node, "width")
            width = float(sw[1]) if sw and len(sw) >= 2 else 0.0
        xform = transform or (lambda x, y: (x, y))
        if tag in ("gr_poly", "fp_poly"):
            pts_node = _sexp.child(item, "pts") or []
            pts = [xform(float(p[1]), float(p[2])) for p in pts_node[1:] if isinstance(p, list) and len(p) >= 3 and p[0] == "xy"]
            if len(pts) >= 3:
                out.append(_CopperShape(_PcbnewCompat.SHAPE_T_POLY, net, lid, pts, width=width, uuid=uid))
        elif tag in ("gr_rect", "fp_rect"):
            st, en = _sexp.child(item, "start"), _sexp.child(item, "end")
            if st and en:
                x1, y1, x2, y2 = float(st[1]), float(st[2]), float(en[1]), float(en[2])
                pts = [xform(x1, y1), xform(x2, y1), xform(x2, y2), xform(x1, y2)]
                out.append(_CopperShape(_PcbnewCompat.SHAPE_T_POLY, net, lid, pts, width=width, uuid=uid))
        elif tag in ("gr_line", "fp_line"):
            st, en = _sexp.child(item, "start"), _sexp.child(item, "end")
            if st and en:
                out.append(_CopperShape(0, net, lid, [xform(float(st[1]), float(st[2])), xform(float(en[1]), float(en[2]))], width=width, uuid=uid))
        elif tag in ("gr_circle", "fp_circle"):
            ct, en = _sexp.child(item, "center"), _sexp.child(item, "end")
            if ct and en:
                cx, cy = xform(float(ct[1]), float(ct[2]))
                ex, ey = xform(float(en[1]), float(en[2]))
                out.append(_CopperShape(3, net, lid, [(cx, cy)], width=width, radius=math.hypot(ex - cx, ey - cy), uuid=uid))
    return out


def load(path):
    target = pathlib.Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Board file does not exist: {path}")
    root = _sexp.parse(target.read_text(encoding="utf-8"))
    net_map = _rg.board_net_map(root)
    name_to_id: dict[str, int] = {"F.Cu": 0, "B.Cu": 31}
    id_to_name: dict[int, str] = {0: "F.Cu", 31: "B.Cu"}
    for entry in _sexp.child(root, "layers") or []:
        if isinstance(entry, list) and len(entry) >= 2:
            try:
                lid = int(entry[0])
                lname = str(entry[1])
                name_to_id[lname] = lid
                id_to_name[lid] = lname
            except ValueError:
                pass
    copper_order = _sexp.copper_layers(root) or ["F.Cu", "B.Cu"]
    all_cu = {name_to_id[n] for n in copper_order if n in name_to_id}
    fps: list[_Footprint] = []
    for fp in _sexp.children(root, "footprint"):
        ref = _sexp.prop(fp, "Reference") or ""
        if not ref:
            for txt in _sexp.children(fp, "fp_text"):
                if len(txt) >= 3 and txt[1] == "reference":
                    ref = str(txt[2])
                    break
        fpid = str(fp[1]) if len(fp) >= 2 else ""
        at = _sexp.child(fp, "at") or ["at", "0", "0", "0"]
        fx, fy = float(at[1]), float(at[2])
        frot = float(at[3]) if len(at) >= 4 else 0.0
        pads: list[_Pad] = []
        for pad in _sexp.children(fp, "pad"):
            if len(pad) < 4:
                continue
            pat = _sexp.child(pad, "at") or ["at", "0", "0"]
            px, py = float(pat[1]), float(pat[2])
            prot = float(pat[3]) if len(pat) >= 4 else 0.0
            bx, by = _rg.local_to_world(fx, fy, frot, px, py)
            off = _sexp.child(pad, "offset")
            if off and len(off) >= 3:
                try:
                    bx, by = _rg.local_to_world(bx, by, prot, float(off[1]), float(off[2]))
                except ValueError:
                    pass
            sz = _sexp.child(pad, "size") or ["size", "0", "0"]
            rr = _sexp.child(pad, "roundrect_rratio")
            ratio = float(rr[1]) if rr and len(rr) >= 2 else (0.25 if pad[3] == "roundrect" else 0.0)
            ly = _sexp.child(pad, "layers") or []
            pl: set[int] = set()
            for raw in ly[1:]:
                nm = str(raw)
                if nm == "*.Cu":
                    pl.update(all_cu)
                elif nm == "F&B.Cu":
                    pl.update((0, 31))
                elif nm in name_to_id:
                    pl.add(name_to_id[nm])
            uu = _sexp.child(pad, "uuid") or _sexp.child(pad, "tstamp")
            pads.append(_Pad({
                "number": str(pad[1]), "net": _rg.resolve_item_net(pad, net_map),
                "shape": _SHAPE_MAP.get(str(pad[3]), -1), "attr": _ATTR_MAP.get(str(pad[2]), 1),
                "cx": bx, "cy": by, "sx": float(sz[1]), "sy": float(sz[2]),
                "angle": prot, "rr": ratio, "layers": pl,
                "uuid": str(uu[1]) if uu and len(uu) >= 2 else "",
            }))
        fp_gfx = _parse_copper_shapes(fp[1:], name_to_id, all_cu, net_map,
                                      transform=lambda lx, ly, fx=fx, fy=fy, frot=frot: _rg.local_to_world(fx, fy, frot, lx, ly))
        fps.append(_Footprint(ref, fpid, pads, fp_gfx))
    tracks: list = []
    for seg in _sexp.children(root, "segment"):
        st, en, ly, w = _sexp.child(seg, "start"), _sexp.child(seg, "end"), _sexp.child(seg, "layer"), _sexp.child(seg, "width")
        if st and en and ly:
            uu = _sexp.child(seg, "uuid") or _sexp.child(seg, "tstamp")
            tracks.append(_Track(
                _rg.resolve_item_net(seg, net_map), name_to_id.get(str(ly[1]), 0),
                float(st[1]), float(st[2]), float(en[1]), float(en[2]),
                float(w[1]) if w and len(w) >= 2 else 0.2,
                str(uu[1]) if uu and len(uu) >= 2 else "",
            ))
    for via in _sexp.children(root, "via"):
        at, sz = _sexp.child(via, "at"), _sexp.child(via, "size")
        if at:
            uu = _sexp.child(via, "uuid") or _sexp.child(via, "tstamp")
            tracks.append(_Via(
                _rg.resolve_item_net(via, net_map), float(at[1]), float(at[2]),
                float(sz[1]) if sz and len(sz) >= 2 else 0.6,
                _parse_via_layers(via, copper_order, name_to_id, all_cu),
                str(uu[1]) if uu and len(uu) >= 2 else "",
            ))
    zones: list[_Zone] = []
    for z in _sexp.children(root, "zone"):
        polys: dict[int, list[list[tuple[float, float]]]] = defaultdict(list)
        for fp in _sexp.children(z, "filled_polygon"):
            ly, pts = _sexp.child(fp, "layer"), _sexp.child(fp, "pts")
            if ly and pts:
                ring = [(float(p[1]), float(p[2])) for p in pts[1:] if isinstance(p, list) and len(p) >= 3 and p[0] == "xy"]
                if len(ring) >= 3:
                    polys[name_to_id.get(str(ly[1]), 0)].append(ring)
        uu = _sexp.child(z, "uuid") or _sexp.child(z, "tstamp")
        zones.append(_Zone(_rg.resolve_item_net(z, net_map), _sexp.child(z, "keepout") is not None,
                           dict(polys), str(uu[1]) if uu and len(uu) >= 2 else ""))
    drawings = _parse_copper_shapes(root[1:], name_to_id, all_cu, net_map)
    return _SexpBoard(fps, tracks, zones, id_to_name, drawings=drawings)


def analyse(board) -> dict:
    pads = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            l, t, r, b = mm(bb.GetLeft()), mm(bb.GetTop()), mm(bb.GetRight()), mm(bb.GetBottom())
            pads.append({"net": p.GetNetname(), "l": l, "t": t, "r": r, "b": b, "cx": mm(p.GetPosition().x), "cy": mm(p.GetPosition().y),
                         "w": r - l, "h": b - t, "name": fp.GetReference() + "." + p.GetNumber(),
                         "is_0402": footprint_is_inch_0402(fp.GetFPIDAsString()),
                         "round": p.GetShape() == pcbnew.PAD_SHAPE_CIRCLE, "th": p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH,
                         "item": p})
    vias = [{"net": v.GetNetname(), "x": mm(v.GetPosition().x), "y": mm(v.GetPosition().y), "r": mm(v.GetWidth(pcbnew.F_Cu)) / 2, "item": v}
            for v in board.Tracks() if v.GetClass() == "PCB_VIA"]
    segs = []
    for t in board.Tracks():
        if t.GetClass() != "PCB_TRACK":
            continue
        s, e = t.GetStart(), t.GetEnd()
        ax, ay, bx, by = mm(s.x), mm(s.y), mm(e.x), mm(e.y)
        if math.hypot(bx - ax, by - ay) < 1e-6:
            continue
        segs.append({"net": t.GetNetname(), "layer": t.GetLayer(), "ax": ax, "ay": ay, "bx": bx, "by": by, "w": mm(t.GetWidth()), "item": t})

    def pad_at(net, x, y, *, layer):
        for p in pads:
            if not p["item"].IsOnLayer(layer):
                continue
            point = pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))
            if p["net"] == net and p["item"].HitTest(point, 0, layer):
                return p
        return None

    def via_at(net, x, y, *, layer):
        for v in vias:
            if v["item"].IsOnLayer(layer) and v["net"] == net and math.hypot(x - v["x"], y - v["y"]) <= v["r"]:
                return v
        return None

    zones = [z for z in board.Zones() if not z.GetIsRuleArea()]
    drawings = [d for d in board.GetDrawings()
                if d.GetClass() == "PCB_SHAPE" and d.IsOnCopperLayer()]

    def cap_exposure(pad, s, x, y, ox, oy):
        """Sample the cap outside the pad and adjoining same-net copper.

        Probe 2 nm outside the cap against actual pad, track, via, drawing and
        saved-fill geometry. A clear point beside the cap identifies a local
        exposed boundary candidate. No clear point is not mathematical proof
        of complete coverage: angular sampling is at 5-degree intervals.
        """
        radius = s["w"] / 2
        length = math.hypot(ox - x, oy - y)
        if length == 0:
            return None
        reach = radius + 0.000002
        same_pads = [q["item"] for q in pads if q["net"] == s["net"] and q["item"].IsOnLayer(s["layer"])
                     and q["l"] - reach <= x <= q["r"] + reach and q["t"] - reach <= y <= q["b"] + reach]
        same_tracks = [q for q in segs if q["net"] == s["net"] and q["layer"] == s["layer"]
                       and min(q["ax"], q["bx"]) - q["w"] / 2 - reach <= x <= max(q["ax"], q["bx"]) + q["w"] / 2 + reach
                       and min(q["ay"], q["by"]) - q["w"] / 2 - reach <= y <= max(q["ay"], q["by"]) + q["w"] / 2 + reach]
        same_vias = [v["item"] for v in vias if v["net"] == s["net"] and v["item"].IsOnLayer(s["layer"])
                     and math.hypot(x - v["x"], y - v["y"]) <= reach + v["r"]]
        same_zones = [z for z in zones if z.GetNetname() == s["net"] and z.IsOnLayer(s["layer"])]
        same_drawings = [d for d in drawings if d.GetNetname() == s["net"] and d.IsOnLayer(s["layer"])]

        for step in range(72):
            angle = 2 * math.pi * step / 72
            px, py = x + reach * math.cos(angle), y + reach * math.sin(angle)
            pos = pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py))
            if any(q.HitTest(pos, 0, s["layer"]) for q in same_pads):
                continue
            if any(q["item"].HitTest(pos, 0) for q in same_tracks):
                continue
            if any(v.HitTest(pos, 0) for v in same_vias):
                continue
            if any(d.HitTest(pos, 0) for d in same_drawings):
                continue
            if any(z.HitTestFilledArea(s["layer"], pos, 0) for z in same_zones):
                continue
            return (px, py)
        return None

    findings = defaultdict(list)

    # ---- segment angles ----
    for s in segs:
        dx, dy = s["bx"] - s["ax"], s["by"] - s["ay"]
        ang = math.degrees(math.atan2(abs(dy), abs(dx)))
        if min(abs(ang - a) for a in (0, 45, 90)) > 1.0:
            findings["segment not 0/45/90"].append(f'{s["net"]} {board.GetStandardLayerName(s["layer"])} ({s["ax"]:.2f},{s["ay"]:.2f})->({s["bx"]:.2f},{s["by"]:.2f}) {ang:.1f} deg')

    # ---- corners and junctions ----
    ends = defaultdict(list)
    for i, s in enumerate(segs):
        L = math.hypot(s["bx"] - s["ax"], s["by"] - s["ay"])
        ux, uy = (s["bx"] - s["ax"]) / L, (s["by"] - s["ay"]) / L
        ends[(s["layer"], s["net"], round(s["ax"], 3), round(s["ay"], 3))].append((ux, uy, i, L))
        ends[(s["layer"], s["net"], round(s["bx"], 3), round(s["by"], 3))].append((-ux, -uy, i, L))
    for (layer, net, x, y), dirs in ends.items():
        if len(dirs) < 2:
            continue
        covered = pad_at(net, x, y, layer=layer) or via_at(net, x, y, layer=layer)
        end_radius = max(segs[d[2]]["w"] for d in dirs) / 2
        if covered and "name" in covered:
            depth = pad_boundary_depth(covered["item"], layer, x, y)
            fully_covered = depth is not None and depth + 1e-6 >= end_radius
        elif covered:
            fully_covered = covered["r"] - math.hypot(x - covered["x"], y - covered["y"]) + 1e-6 >= end_radius
        else:
            fully_covered = False
        for i in range(len(dirs)):
            for j in range(i + 1, len(dirs)):
                ux, uy, si, Li = dirs[i]; vx, vy, sj, Lj = dirs[j]
                ang = math.degrees(math.acos(max(-1.0, min(1.0, ux * vx + uy * vy))))
                where = f'{net} {board.GetStandardLayerName(layer)} ({x:.2f},{y:.2f}) angle {ang:.0f}'
                if ang < 89.0:
                    findings["acute centreline: inspect copper outline (inspect)"].append(where + (" (centre under pad or via)" if covered else ""))
                    continue
                if abs(ang - 180) < 1.0:
                    continue
                if abs(ang - 135) < 1.0:
                    # a 45 bend: the chamfer legs must be at least a track width long, unless they end in a pad or via
                    wmax = max(segs[si]["w"], segs[sj]["w"])
                    for sid, Ls in ((si, Li), (sj, Lj)):
                        s = segs[sid]
                        far = (s["bx"], s["by"]) if (round(s["ax"], 3), round(s["ay"], 3)) == (x, y) else (s["ax"], s["ay"])
                        if Ls < wmax - 0.005 and not (pad_at(net, *far, layer=layer) or via_at(net, *far, layer=layer)):
                            findings["token chamfer shorter than the track width"].append(where + f' leg {Ls:.2f} mm, width {wmax:.2f}')
                    continue
                if len(dirs) == 2 and not fully_covered:
                    exposed = []
                    for _, _, sid, _ in dirs:
                        segment = segs[sid]
                        if math.hypot(segment["ax"] - x, segment["ay"] - y) <= math.hypot(segment["bx"] - x, segment["by"] - y):
                            ex, ey, fx, fy = segment["ax"], segment["ay"], segment["bx"], segment["by"]
                        else:
                            ex, ey, fx, fy = segment["bx"], segment["by"], segment["ax"], segment["ay"]
                        exposed.append(cap_exposure(covered, segment, ex, ey, fx, fy))
                    if any(exposed):
                        findings["90 degree corner on a single track"].append(where)
                    else:
                        findings["corner: no exposed samples (inspect)"].append(where)
                elif len(dirs) == 2 and fully_covered:
                    findings["corner covered by pad or via (allowed)"].append(where + f" under {covered['name'] if 'name' in covered else 'via'}")
                # 90 at a junction of 3+ segments: allowed (T-branch)

    # ---- pad entries: centre, axis, end cap inside the outline, necking ----
    touched = defaultdict(list)   # pad name -> segments that touch it
    for s in segs:
        for (x, y, ox, oy) in ((s["ax"], s["ay"], s["bx"], s["by"]), (s["bx"], s["by"], s["ax"], s["ay"])):
            p = pad_at(s["net"], x, y, layer=s["layer"])
            if p is None or p["th"]:
                continue
            if s not in touched[p["name"]]:
                touched[p["name"]].append(s)
            dx, dy = ox - x, oy - y
            L = math.hypot(dx, dy)
            depth = pad_boundary_depth(p["item"], s["layer"], x, y)
            if depth is None:
                findings["unsupported pad shape (inspect)"].append(f'{s["net"]} {p["name"]} at ({x:.2f},{y:.2f})')
            elif depth + 0.005 < s["w"] / 2:
                over = s["w"] / 2 - depth
                exposed = cap_exposure(p, s, x, y, ox, oy)
                if exposed:
                    findings["track end cap outside the pad outline"].append(f'{s["net"]} {p["name"]} at ({x:.2f},{y:.2f}) overhang {over:.3f} mm; boundary candidate ({exposed[0]:.4f},{exposed[1]:.4f})')
                else:
                    findings["end cap: no exposed samples (inspect)"].append(f'{s["net"]} {p["name"]} at ({x:.2f},{y:.2f}) pad-only overhang {over:.3f} mm')
            # A segment wholly inside a pad does not enter the pad at its
            # centreline angle. For a real crossing, use the pad's axes.
            far = pcbnew.VECTOR2I(pcbnew.FromMM(ox), pcbnew.FromMM(oy))
            far_inside = p["item"].HitTest(far, 0, s["layer"])
            ang = math.degrees(math.atan2(dy, dx))
            axis_error = abs((ang + p["item"].GetOrientationDegrees() + 45) % 90 - 45)
            if not p["round"] and not far_inside and axis_error > 1.0:
                findings["track meets pad off its axis"].append(f'{s["net"]} {p["name"]} at ({x:.2f},{y:.2f}) {axis_error:.0f} deg off axis')
            if p["is_0402"] and s["w"] > 0.255 and not far_inside:
                findings["track wider than 0.25 into an 0402 pad"].append(f'{s["net"]} {p["name"]} width {s["w"]:.2f}')
            elif p["is_0402"] and s["w"] > 0.255 and far_inside:
                far_depth = pad_boundary_depth(p["item"], s["layer"], ox, oy)
                if depth is None or far_depth is None or min(depth, far_depth) + 1e-6 < s["w"] / 2:
                    findings["wide internal 0402 segment (inspect)"].append(f'{s["net"]} {p["name"]} width {s["w"]:.2f}; inspect pad-edge copper')
    # every SMD pad with tracks: one of them must end on the centre
    for p in pads:
        if p["th"] or p["name"] not in touched:
            continue
        if not any((abs(s["ax"] - p["cx"]) < 0.02 and abs(s["ay"] - p["cy"]) < 0.02) or (abs(s["bx"] - p["cx"]) < 0.02 and abs(s["by"] - p["cy"]) < 0.02) for s in touched[p["name"]]):
            findings["no track ends on the pad centre"].append(f'{p["name"]} ({p["cx"]:.2f},{p["cy"]:.2f})')

    # ---- vias vs same-net pads, and bends within a via's reach ----
    for v in vias:
        for p in pads:
            if p["net"] != v["net"] or p["th"]:
                continue
            layers = [layer for layer in (pcbnew.F_Cu, pcbnew.B_Cu)
                      if p["item"].IsOnLayer(layer) and v["item"].IsOnLayer(layer)]
            if not layers:
                continue
            gap = min(pad_via_gap(p["item"], v["item"], layer) for layer in layers)
            if gap < CLR - 1e-6:
                findings["via within 0.2 mm of a same-net pad"].append(f'{v["net"]} via ({v["x"]:.2f},{v["y"]:.2f}) {max(gap, 0):.3f} mm from {p["name"]}')
    for (layer, net, x, y), dirs in ends.items():
        if len(dirs) < 2 or via_at(net, x, y, layer=layer):
            continue
        for v in vias:
            if v["item"].IsOnLayer(layer) and v["net"] == net and math.hypot(x - v["x"], y - v["y"]) < v["r"] + 0.3:
                # an approach: one of the segments at this bend ends on the via
                approach = False
                for ux, uy, sid, Ls in dirs:
                    sg = segs[sid]
                    for ex, ey in ((sg["ax"], sg["ay"]), (sg["bx"], sg["by"])):
                        if math.hypot(ex - v["x"], ey - v["y"]) < 0.02:
                            approach = True
                if not approach:
                    findings["bend within a via's reach but not on the via"].append(f'{net} {board.GetStandardLayerName(layer)} ({x:.2f},{y:.2f}) near via ({v["x"]:.2f},{v["y"]:.2f})')

    # ---- copper envelope past 0402 pads: wider caps and teardrops count ----
    copper = []   # (net, layer_id or None, item, bbox)
    for t in board.Tracks():
        copper.append((t.GetNetname(), None if t.GetClass() == "PCB_VIA" else t.GetLayer(), t, t.GetBoundingBox()))
    for d in board.GetDrawings():
        if d.GetClass() == "PCB_SHAPE" and d.IsOnCopperLayer() and d.GetShape() == pcbnew.SHAPE_T_POLY:
            copper.append((d.GetNetname(), d.GetLayer(), d, d.GetBoundingBox()))
    def copper_width(net, layer_id, x, y, ux, uy, include_zones, neck_w):
        """Sample the contiguous same-net copper width across the entry axis.

        The neck, other tracks, via rings and polygons all participate in the
        same union; counting only wider objects misses overlapping copper.
        Disconnected pieces away from the centre do not widen this neck.
        Samples are spaced 0.005 mm and cover at most 0.8 mm.
        """
        nx, ny = -uy, ux
        step = 0.005
        probe = pcbnew.BOX2I(pcbnew.VECTOR2I(pcbnew.FromMM(x - 0.5), pcbnew.FromMM(y - 0.5)), pcbnew.VECTOR2I(pcbnew.FromMM(1.0), pcbnew.FromMM(1.0)))
        near = [(n, l, it) for n, l, it, bb in copper if n == net and (l == layer_id or (l is None and it.IsOnLayer(layer_id))) and probe.Intersects(bb)]
        zs = [z for z in zones if include_zones and z.GetNetname() == net and z.IsOnLayer(layer_id)]
        hits = []
        for index in range(161):
            k = -0.4 + index * step
            pos = pcbnew.VECTOR2I(pcbnew.FromMM(x + nx * k), pcbnew.FromMM(y + ny * k))
            hits.append(any(it.HitTest(pos, 0) for n, l, it in near) or any(z.HitTestFilledArea(layer_id, pos, 0) for z in zs))
        centre = 80
        if not hits[centre]:
            return None
        left = right = centre
        while left > 0 and hits[left - 1]:
            left -= 1
        while right + 1 < len(hits) and hits[right + 1]:
            right += 1
        return (right - left + 1) * step

    for p in pads:
        if p["th"] or p["name"] not in touched:
            continue
        if not p["is_0402"]:
            continue
        want = 0.25
        for s in touched[p["name"]]:
            layer_id = s["layer"]
            # entry direction: from the pad end of the segment towards the other end
            if abs(s["ax"] - p["cx"]) < 0.02 and abs(s["ay"] - p["cy"]) < 0.02:
                ox, oy = s["bx"], s["by"]
            elif abs(s["bx"] - p["cx"]) < 0.02 and abs(s["by"] - p["cy"]) < 0.02:
                ox, oy = s["ax"], s["ay"]
            else:
                continue
            dx, dy = ox - p["cx"], oy - p["cy"]
            L = math.hypot(dx, dy)
            if L < 1e-6 or min(abs(dx), abs(dy)) > 1e-3:
                continue   # only axis entries are necks
            ux, uy = dx / L, dy / L
            edge = pad_exit_distance(p["item"], layer_id, p["cx"], p["cy"], ux, uy)
            if edge is None:
                findings["unsupported pad shape (inspect)"].append(f'{p["net"]} {p["name"]}: cannot locate pad edge')
                continue
            worst = None
            d = 0.0
            while d <= 0.30 + 1e-9:
                x, y = p["cx"] + ux * (edge + d), p["cy"] + uy * (edge + d)
                wdt = copper_width(p["net"], layer_id, x, y, ux, uy, False, want)
                if wdt is None:
                    findings["0402 neck width unestablished (inspect)"].append(f'{p["net"]} {p["name"]}: no connected copper sample at {d:.2f} mm past the pad')
                    break
                if wdt > want + 0.03:
                    worst = (d, wdt); break
                d += 0.01
            if worst:
                findings["neck copper wider than the neck within 0.3 mm of the pad"].append(
                    f'{p["net"]} {p["name"]} {board.GetStandardLayerName(layer_id)}: copper {worst[1]:.2f} mm wide at {worst[0]:.2f} mm past the edge (neck {want:.2f})')

    # ---- the bend before a pad must sit outside the pad outline ----
    for p in pads:
        if p["th"] or p["name"] not in touched or p["round"]:
            continue
        for s in touched[p["name"]]:
            if abs(s["ax"] - p["cx"]) < 0.02 and abs(s["ay"] - p["cy"]) < 0.02:
                bx, by = s["bx"], s["by"]
            elif abs(s["bx"] - p["cx"]) < 0.02 and abs(s["by"] - p["cy"]) < 0.02:
                bx, by = s["ax"], s["ay"]
            else:
                continue
            if via_at(s["net"], bx, by, layer=s["layer"]):
                continue
            depth = pad_boundary_depth(p["item"], s["layer"], bx, by)
            if depth is not None and depth > 0:
                # the far end is inside the pad: only a defect if something continues from it (a bend), not a plain stub end
                cont = [q for q in segs if q is not s and q["net"] == s["net"] and q["layer"] == s["layer"] and
                        ((abs(q["ax"] - bx) < 0.001 and abs(q["ay"] - by) < 0.001) or (abs(q["bx"] - bx) < 0.001 and abs(q["by"] - by) < 0.001))]
                inside = depth
                exposed = cap_exposure(p, s, bx, by, p["cx"], p["cy"]) if cont and inside + 1e-6 < s["w"] / 2 else None
                if cont and inside + 1e-6 >= s["w"] / 2:
                    findings["bend inside a pad, fully covered by its copper (allowed)"].append(f'{s["net"]} {p["name"]} bend at ({bx:.2f},{by:.2f}) {inside:.3f} mm inside')
                elif cont and exposed:
                    findings["bend inside the pad outline"].append(f'{s["net"]} {p["name"]} bend at ({bx:.2f},{by:.2f}) {inside:.3f} mm inside')
                elif cont:
                    findings["bend: no exposed samples (inspect)"].append(f'{s["net"]} {p["name"]} bend at ({bx:.2f},{by:.2f}) {inside:.3f} mm inside')
    return findings


def geometry_snapshot(board):
    """Record actual pad shapes, track endpoints and same-net via clearances.

    Layer IDs are KiCad's numeric IDs. Pad membership and distances come from
    KiCad's effective copper shapes, not the pad bounding boxes. A zero
    clearance includes overlap; the values do not establish solder behaviour.
    """
    tracks = [t for t in board.Tracks() if t.GetClass() == "PCB_TRACK"]
    vias = [v for v in board.Tracks() if v.GetClass() == "PCB_VIA"]
    out = []
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            ref = fp.GetReference() + "." + pad.GetNumber()
            pos, size = pad.GetPosition(), pad.GetSize()
            record = {"pad": ref, "uuid": pad.m_Uuid.AsString(), "net": pad.GetNetname(),
                      "center_mm": [mm(pos.x), mm(pos.y)], "size_mm": [mm(size.x), mm(size.y)],
                      "orientation_deg": pad.GetOrientationDegrees(), "shape": int(pad.GetShape()),
                      "layers": [int(layer) for layer in (pcbnew.F_Cu, pcbnew.B_Cu) if pad.IsOnLayer(layer)],
                      "track_endpoints": [], "near_vias": []}
            for t in tracks:
                layer = t.GetLayer()
                if pad.GetNetname() != t.GetNetname() or not pad.IsOnLayer(layer):
                    continue
                a, b = t.GetStart(), t.GetEnd()
                in_a, in_b = pad.HitTest(a, 0, layer), pad.HitTest(b, 0, layer)
                if not (in_a or in_b):
                    continue
                edge_a = pad_boundary_depth(pad, layer, mm(a.x), mm(a.y)) if in_a else None
                edge_b = pad_boundary_depth(pad, layer, mm(b.x), mm(b.y)) if in_b else None
                record["track_endpoints"].append({
                    "uuid": t.m_Uuid.AsString(), "layer_id": int(layer),
                    "start_mm": [mm(a.x), mm(a.y)], "end_mm": [mm(b.x), mm(b.y)],
                    "start_inside_pad": bool(in_a), "end_inside_pad": bool(in_b),
                    "start_pad_edge_distance_mm": edge_a,
                    "end_pad_edge_distance_mm": edge_b,
                    "width_mm": mm(t.GetWidth())})
            for via in vias:
                if pad.GetNetname() != via.GetNetname():
                    continue
                for layer in (pcbnew.F_Cu, pcbnew.B_Cu):
                    if not pad.IsOnLayer(layer) or not via.IsOnLayer(layer):
                        continue
                    center = via.GetPosition()
                    radius = mm(via.GetWidth(layer)) / 2
                    distance = mm(pad.GetEffectiveShape(layer).Distance(center))
                    gap = pad_via_gap(pad, via, layer)
                    if gap < 0.25:
                        record["near_vias"].append({"uuid": via.m_Uuid.AsString(),
                            "layer_id": int(layer), "center_mm": [mm(center.x), mm(center.y)],
                            "radius_mm": radius, "center_to_pad_copper_mm": distance, "edge_gap_mm": gap})
            out.append(record)
    return out


def inspect_witnesses(board, witnesses):
    """Test supplied points against actual same-net copper on the named layer."""
    pads = [(fp.GetReference() + "." + p.GetNumber(), p)
            for fp in board.GetFootprints() for p in fp.Pads()]
    tracks = list(board.Tracks())
    zones = [z for z in board.Zones() if not z.GetIsRuleArea()]
    drawings = [d for d in board.GetDrawings() if d.GetClass() == "PCB_SHAPE" and d.IsOnCopperLayer()]
    footprint_copper = [(fp.GetReference(), item) for fp in board.GetFootprints() for item in fp.GraphicalItems()
                        if hasattr(item, "IsOnCopperLayer") and item.IsOnCopperLayer()]
    out = []
    for witness in witnesses:
        net, layer = witness["net"], witness["layer_id"]
        point = pcbnew.VECTOR2I(*(pcbnew.FromMM(v) for v in witness["point_mm"]))
        pad_hits = [name for name, p in pads if p.GetNetname() == net and p.IsOnLayer(layer) and p.HitTest(point, 0, layer)]
        track_hits = [t.m_Uuid.AsString() for t in tracks if t.GetClass() == "PCB_TRACK" and
                      t.GetNetname() == net and t.GetLayer() == layer and t.HitTest(point, 0)]
        via_hits = [v.m_Uuid.AsString() for v in tracks if v.GetClass() == "PCB_VIA" and
                    v.GetNetname() == net and v.IsOnLayer(layer) and v.HitTest(point, 0)]
        drawing_hits = [d.m_Uuid.AsString() for d in drawings if d.GetNetname() == net and
                        d.IsOnLayer(layer) and d.HitTest(point, 0)]
        zone_hits = [z.m_Uuid.AsString() for z in zones if z.GetNetname() == net and
                     z.IsOnLayer(layer) and z.HitTestFilledArea(layer, point, 0)]
        footprint_hits = [ref + ":" + item.m_Uuid.AsString() for ref, item in footprint_copper
                          if item.IsOnLayer(layer) and item.HitTest(point, 0)]
        out.append({**witness, "pad_hits": pad_hits, "track_hits": track_hits, "via_hits": via_hits,
                    "drawing_hits": drawing_hits, "zone_hits": zone_hits, "footprint_copper_hits": footprint_hits,
                    "only_target_track": (track_hits == [witness["target_track_uuid"]] and
                                          not (pad_hits or via_hits or drawing_hits or zone_hits or footprint_hits))})
    return out


def main(path: str, output=None, geometry=False, witness_path=None) -> int:
    try:
        board = load(path)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    findings = analyse(board)
    fail_keys = [k for k in findings if not k.endswith(("(allowed)", "(inspect)"))]
    inspect_keys = [k for k in findings if k.endswith("(inspect)")]
    total = sum(len(findings[k]) for k in fail_keys)
    inspect_total = sum(len(findings[k]) for k in inspect_keys)
    print(f"craft check: {total} failing items, {inspect_total} inspection candidates")
    for k in sorted(findings):
        items = findings[k]
        print(f"== {k}: {len(items)}")
        for it in sorted(items):
            print("   " + it)
    if output:
        report = {"board_sha256": hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest(),
                  "checker_sha256": hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest(),
                  "reported_failing_items": total, "inspection_candidates": inspect_total, "findings": dict(findings)}
        if geometry:
            report["pad_geometry"] = geometry_snapshot(board)
        if witness_path:
            report["witnesses"] = inspect_witnesses(board, json.loads(pathlib.Path(witness_path).read_text(encoding="utf-8")))
        out_path = pathlib.Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 1 if total else 2 if inspect_total else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("board")
    parser.add_argument("--json", "--output", dest="output")
    parser.add_argument("--geometry", action="store_true")
    parser.add_argument("--witnesses")
    args = parser.parse_args()
    raise SystemExit(main(args.board, args.output, args.geometry, args.witnesses))
