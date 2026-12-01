#!/usr/bin/env python3
"""Shared KiCad IPC connection, project identity verification, pad geometry, and board cache helpers.

Lazy-imports `kipy` inside functions and methods so offline scripts and unit tests without `kipy`
can import cleanly under Python 3.9+.
"""
from __future__ import annotations

import argparse
import dataclasses
import functools
import hashlib
import json
import math
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

HERE = pathlib.Path(__file__).resolve().parent
for path in (HERE, HERE.parent / "tools" / "kicad"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import kicad_install  # noqa: E402
import kicad_rules_geom as rg  # noqa: E402
import tool_paths  # noqa: E402

TOOL_ROOT = tool_paths.TOOL_ROOT
INVOKE_KICAD_CLI = TOOL_ROOT / "tools" / "kicad" / "invoke_kicad_cli.py"
OTHER_SIDE = {"F.Cu": "B.Cu", "B.Cu": "F.Cu"}
PAD_REACH = 0.05


class RouteFailure(Exception):
    """Structured failure raised by IPC routing/editing adapters."""

    def __init__(self, status: str, reason: str, **extra):
        super().__init__(reason)
        self.status, self.reason, self.extra = status, reason, extra


@dataclasses.dataclass
class PadInfo:
    name: str
    net: str
    x: float
    y: float
    layers: tuple[str, ...]
    half: float
    through: bool
    size: tuple[float, float] | None = None
    angle: float = 0.0
    round: bool = False
    copper: object | None = None
    others: tuple = ()
    track_end: bool = False


@dataclasses.dataclass
class Item:
    id: str
    kind: str
    net: str
    layer: str | None
    start: tuple[float, float]
    end: tuple[float, float]
    width: float


def invoke_kicad_cli_path() -> pathlib.Path:
    """Return the path to `tools/kicad/invoke_kicad_cli.py` under `TOOL_ROOT`."""
    return INVOKE_KICAD_CLI


@functools.lru_cache(maxsize=None)
def _cli_version(cli_path: pathlib.Path) -> str:
    if cli_path == INVOKE_KICAD_CLI:
        cli_path = kicad_install.KICAD_CLI
    elif cli_path.suffix == ".py":
        # Alternate Python launchers do not identify the binary they wrap.
        return "unknown"
    try:
        result = subprocess.run([str(cli_path), "--version"], capture_output=True, text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() or "unknown"


@functools.lru_cache(maxsize=16)
def _hash_cli_binary(path: pathlib.Path, _identity: tuple[int, ...]) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as binary:
        for chunk in iter(lambda: binary.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cli_fingerprint(cli_path: pathlib.Path) -> str:
    binary = kicad_install.KICAD_CLI if cli_path == INVOKE_KICAD_CLI else cli_path
    try:
        resolved = binary.resolve(strict=True)
        stat = resolved.stat()
        # Nightly upgrades can replace the file at the same path during a process.
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        return _hash_cli_binary(resolved, identity)
    except (OSError, RuntimeError):
        return "unknown"


def cached_drc_report(
    project_dir: pathlib.Path,
    board_name: str,
    pcb_text: str,
    cli_path: pathlib.Path,
    *,
    cache_dir: pathlib.Path | None = None,
) -> dict:
    """Run `kicad-cli pcb drc --refill-zones` or return a cached JSON report keyed by inputs SHA-256."""
    project_dir = pathlib.Path(project_dir)
    cli_path = pathlib.Path(cli_path)
    version = _cli_version(cli_path)
    fingerprint = _cli_fingerprint(cli_path)
    drc_flags = ("--format", "json", "--severity-all", "--refill-zones")
    schema_tag = "drc-report-v2"
    hasher = hashlib.sha256()
    hasher.update(f"{cli_path}\0{board_name}\0".encode("utf-8"))
    hasher.update(json.dumps((version, fingerprint, drc_flags, schema_tag)).encode("utf-8") + b"\0")
    for suffix in (".kicad_pro", ".kicad_dru"):
        src = project_dir / f"{board_name}{suffix}"
        hasher.update(suffix.encode("ascii") + b"\0")
        if src.is_file():
            hasher.update(src.read_bytes())
        hasher.update(b"\0")
    hasher.update(pcb_text.encode("utf-8"))
    key = hasher.hexdigest()

    resolved_cache = (
        pathlib.Path(cache_dir)
        if cache_dir is not None
        else pathlib.Path(tempfile.gettempdir()) / "board-graph-drc-cache"
    )
    cache_file = resolved_cache / f"{key}.json"
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if isinstance(cached, dict) and "violations" in cached and "unconnected_items" in cached:
            return cached

    with tempfile.TemporaryDirectory(prefix="board-graph-lay-drc-") as folder:
        tmp_dir = pathlib.Path(folder)
        for suffix in (".kicad_pro", ".kicad_dru"):
            src = project_dir / f"{board_name}{suffix}"
            if src.exists():
                shutil.copy(src, tmp_dir / src.name)
        pcb = tmp_dir / f"{board_name}.kicad_pcb"
        pcb.write_text(pcb_text, encoding="utf-8")
        out = tmp_dir / "drc.json"
        done = subprocess.run(
            [sys.executable, str(cli_path), "pcb", "drc", *drc_flags, "--output", str(out), str(pcb)],
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        if not out.is_file():
            raise RuntimeError("kicad-cli DRC failed: " + (done.stderr or done.stdout).strip()[-300:])
        report = json.loads(out.read_text(encoding="utf-8"))

    try:
        resolved_cache.mkdir(parents=True, exist_ok=True)
        staged = resolved_cache / f".{key}.{uuid.uuid4().hex}.tmp"
        staged.write_text(json.dumps(report), encoding="utf-8")
        os.replace(staged, cache_file)
    except OSError:
        pass
    return report


def project_identity(path: pathlib.Path) -> tuple[pathlib.Path, str]:
    """Resolve a project directory, `.kicad_pro`, or `.kicad_pcb` path to `(project_dir, board_filename)`."""
    resolved = path.resolve()
    if resolved.suffix == ".kicad_pro":
        return resolved.parent, resolved.with_suffix(".kicad_pcb").name
    if resolved.suffix == ".kicad_pcb":
        return resolved.parent, resolved.name
    if resolved.is_dir():
        boards = sorted(resolved.glob("*.kicad_pcb"))
        if len(boards) != 1:
            raise RuntimeError(
                f"Expected exactly one .kicad_pcb under {resolved}; found {len(boards)}"
            )
        return resolved, boards[0].name
    raise RuntimeError(f"Project must be a directory or .kicad_pro file: {resolved}")


def project_dir(path: pathlib.Path) -> pathlib.Path:
    """Return the project directory for a `.kicad_pro`, `.kicad_pcb`, or directory path."""
    return project_identity(path)[0]


def verify_live_project(board, expected_project: pathlib.Path) -> tuple[pathlib.Path, str]:
    """Verify the connected live KiCad board matches `expected_project`."""
    expected_directory, expected_board = project_identity(expected_project)
    live_project = pathlib.Path(str(board.document.project.path)).resolve()
    live_directory = live_project.parent if live_project.suffix == ".kicad_pro" else live_project
    if live_directory != expected_directory or board.document.board_filename != expected_board:
        raise RuntimeError(
            "Refusing wrong live project: "
            f"project={board.document.project.path} board={board.document.board_filename}"
        )
    return expected_directory, expected_board


def connect_board(
    timeout_ms: int = 180_000,
    *,
    expected_project: pathlib.Path | None = None,
    socket_path: str | None = None,
):
    """Connect to the open PCB Editor via KiCad IPC and optionally verify its project/board identity."""
    from kipy import KiCad

    kwargs: dict = {"timeout_ms": timeout_ms}
    if socket_path is not None:
        kwargs["socket_path"] = socket_path
    board = KiCad(**kwargs).get_board()
    if expected_project is not None:
        verify_live_project(board, expected_project)
    return board


def pad_copper_box(pad) -> tuple[float, float, float, float]:
    """A kipy pad's copper as an upright box around its rotated, offset outline, in mm."""
    stack = pad.padstack
    copper_layers = getattr(stack, "copper_layers", None) or ()
    angle_deg = float(getattr(getattr(stack, "angle", None), "degrees", 0.0) or 0.0)
    px = float(pad.position.x) / rg.NM
    py = float(pad.position.y) / rg.NM
    if not copper_layers:
        return px, py, px, py
    shape_layer = copper_layers[0]
    size = shape_layer.size
    sx, sy = float(size.x) / rg.NM, float(size.y) / rg.NM
    offset = getattr(shape_layer, "offset", None)
    ox = float(offset.x) / rg.NM if offset is not None else 0.0
    oy = float(offset.y) / rg.NM if offset is not None else 0.0
    cx, cy = rg.local_to_world(px, py, angle_deg, ox, oy) if (ox or oy) else (px, py)
    hx, hy = rg.rotated_pad_aabb_half(sx, sy, angle_deg)
    return cx - hx, cy - hy, cx + hx, cy + hy


def extract_pad_geometry(
    pad,
    canonical_name,
    copper_filter,
    *,
    shape_names: dict | None = None,
    default_shape: str = "unknown",
) -> dict | None:
    """Extract normalized world-mm copper geometry and net info for one kipy pad."""
    stack = pad.padstack
    layers = tuple(canonical_name(layer) for layer in stack.layers if copper_filter(layer))
    if not layers or not stack.copper_layers:
        return None
    shape_layer = stack.copper_layers[0]
    size = shape_layer.size
    sx, sy = float(size.x) / rg.NM, float(size.y) / rg.NM
    if sx <= 0 or sy <= 0:
        return None
    angle_deg = float(stack.angle.degrees)
    offset = getattr(shape_layer, "offset", None)
    ox = float(offset.x) / rg.NM if offset is not None else 0.0
    oy = float(offset.y) / rg.NM if offset is not None else 0.0
    px, py = float(pad.position.x) / rg.NM, float(pad.position.y) / rg.NM
    center = rg.local_to_world(px, py, angle_deg, ox, oy) if (ox or oy) else (px, py)
    if shape_names is None:
        from kipy.proto.board.board_types_pb2 import PadStackShape

        shape_names = {
            PadStackShape.PSS_RECTANGLE: "rect",
            PadStackShape.PSS_ROUNDRECT: "roundrect",
            PadStackShape.PSS_OVAL: "oval",
            PadStackShape.PSS_CIRCLE: "circle",
        }
    net_obj = getattr(pad, "net", None)
    net_name = str(getattr(net_obj, "name", "") or "") if net_obj is not None else ""
    return {
        "layers": layers,
        "center": center,
        "position": (px, py),
        "size": (sx, sy),
        "angle_deg": angle_deg,
        "shape": shape_names.get(shape_layer.shape, default_shape),
        "round_ratio": float(getattr(shape_layer, "corner_rounding_ratio", 0.0) or 0.0),
        "net": net_name,
    }


class KipyBoardCacheMixin:
    """Shared session-level caches for footprints, layers, nets, netclasses, and copper queries."""

    def init_ipc_caches(self) -> None:
        """Initialize empty cache slots on a live or mock adapter instance."""
        self._ipc_caches_ready = True
        self._nets = None
        self._netclasses = None
        self._netclasses_bulk_loaded = False
        self._footprints = None
        self._footprints_by_ref = None
        self._enabled_layers = None
        self._raw_zones: dict = {}
        self._pad_obstacles: list[dict] | None = None
        self._clearance_floor: tuple[bool, float | None] = (False, None)
        self._cached_tracks = None
        self._cached_vias = None
        self._cached_zones = None

    def _ensure_ipc_caches(self) -> None:
        if not getattr(self, "_ipc_caches_ready", False):
            self.init_ipc_caches()

    def invalidate_copper_cache(self) -> None:
        """Invalidate mutable copper caches (tracks, vias, zones) after board edits."""
        self._ensure_ipc_caches()
        self._cached_tracks = None
        self._cached_vias = None
        self._cached_zones = None
        self._raw_zones = {}

    def _wait_ready_if_present(self) -> None:
        if not hasattr(self.board, "get_enabled_layers"):
            return
        wait_fn = getattr(self, "wait_ready", None)
        if callable(wait_fn):
            wait_fn()

    def all_footprints(self) -> list:
        """Return cached board footprints and populate ref index in a single IPC call."""
        self._ensure_ipc_caches()
        if self._footprints is None:
            self._wait_ready_if_present()
            fps = list(self.board.get_footprints())
            by_ref: dict[str, list] = {}
            for fp in fps:
                ref = fp.reference_field.text.value if getattr(fp, "reference_field", None) else ""
                by_ref.setdefault(ref, []).append(fp)
            self._footprints = fps
            self._footprints_by_ref = by_ref
        return self._footprints

    def footprints_for_ref(self, reference: str) -> list:
        self.all_footprints()
        return (self._footprints_by_ref or {}).get(reference) or []

    def enabled_layer_ids(self) -> set:
        """Return cached set of raw enabled layer IDs."""
        self._ensure_ipc_caches()
        raw = getattr(self, "_enabled", None)
        if raw is None:
            route = getattr(self, "route", None)
            if route is not None:
                raw = getattr(route, "_enabled", None)
        if raw is None:
            self._wait_ready_if_present()
            raw = set(self.board.get_enabled_layers())
        self._enabled = raw
        route = getattr(self, "route", None)
        if route is not None:
            route._enabled = raw
        return raw

    def net_map(self) -> dict:
        """Return cached `{net_name: kipy_net}` map in a single IPC call."""
        self._ensure_ipc_caches()
        if self._nets is None:
            self._wait_ready_if_present()
            self._nets = {net.name: net for net in self.board.get_nets() if net.name}
        return self._nets

    @staticmethod
    def _extract_netclass_dict(
        info,
        default_track: float = rg.DEFAULT_TRACK_MM,
        default_via_dia: float = rg.DEFAULT_VIA_DIA_MM,
        default_via_drill: float = rg.DEFAULT_VIA_DRILL_MM,
        default_clearance: float = rg.DEFAULT_CLEARANCE_MM,
    ) -> dict:
        tw, vd, vdr, cl = default_track, default_via_dia, default_via_drill, default_clearance
        if info is not None:
            if getattr(info, "track_width", 0) > 0:
                tw = rg.to_mm(info.track_width)
            if getattr(info, "via_diameter", 0) > 0:
                vd = rg.to_mm(info.via_diameter)
            if getattr(info, "via_drill", 0) > 0:
                vdr = rg.to_mm(info.via_drill)
            if getattr(info, "clearance", 0) > 0:
                cl = rg.to_mm(info.clearance)
        return {
            "track_width_mm": tw,
            "via_diameter_mm": vd,
            "via_drill_mm": vdr,
            "clearance_mm": cl,
        }

    def netclass_defaults(self, net_name: str) -> dict:
        """Return cached netclass settings, bulk-fetching all netclasses once per instance."""
        self._ensure_ipc_caches()
        if self._netclasses is None:
            self._netclasses = {}
        nets = self.net_map()
        if not self._netclasses_bulk_loaded:
            self._netclasses_bulk_loaded = True
            net_objs = list(nets.values())
            if net_objs:
                try:
                    bulk = self.board.get_netclass_for_nets(net_objs) or {}
                    for name, info in bulk.items():
                        self._netclasses[name] = self._extract_netclass_dict(info)
                except Exception:
                    pass
        if net_name not in self._netclasses:
            net_obj = nets.get(net_name)
            info = None
            if net_obj is not None:
                try:
                    info = (self.board.get_netclass_for_nets(net_obj) or {}).get(net_name)
                except Exception:
                    info = None
            self._netclasses[net_name] = self._extract_netclass_dict(info)
        return self._netclasses[net_name]

    def raw_tracks_and_vias(self) -> tuple[list, list]:
        """Return cached `(tracks, vias)` fetched once until `invalidate_copper_cache()`."""
        self._ensure_ipc_caches()
        if self._cached_tracks is None or self._cached_vias is None:
            self._wait_ready_if_present()
            self._cached_tracks = list(self.board.get_tracks())
            self._cached_vias = list(self.board.get_vias())
        return self._cached_tracks, self._cached_vias

    def raw_zones(self) -> list:
        """Return cached `get_zones()` fetched once until `invalidate_copper_cache()`."""
        self._ensure_ipc_caches()
        if self._cached_zones is None:
            self._wait_ready_if_present()
            self._cached_zones = list(self.board.get_zones())
        return self._cached_zones


def point_arg(text: str) -> tuple[float, float]:
    try:
        x, y = (float(part) for part in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text}: a board position is x,y in mm") from None
    return x, y


def width_arg(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text}: track width must be a number in mm") from None
    if not math.isfinite(value) or not (0.0 < value <= 100.0):
        raise argparse.ArgumentTypeError(f"{text}: track width must be > 0 and <= 100 mm")
    return value


def split_pad_spec(spec: str) -> tuple[str, tuple[float, float] | None]:
    """Parse `R15.1` or `SW1.1@117.365,101.11` into `(pad_name, optional_xy)`."""
    name, at, point = spec.partition("@")
    if "." not in name.strip(".") or not name.rpartition(".")[2]:
        raise RouteFailure("bad_request", f"{spec}: a pad is written like R15.1, or SW1.1@X,Y for one of several pads numbered 1")
    if not at:
        return name, None
    try:
        return name, point_arg(point)
    except argparse.ArgumentTypeError as exc:
        raise RouteFailure("bad_request", str(exc)) from None


def choose_pad(name: str, near: tuple[float, float] | None, found: list[PadInfo]) -> PadInfo:
    """Select the unique matching pad, or the closest one to `near` within PAD_REACH."""
    where = ", ".join(f"({pad.x}, {pad.y})" for pad in found)
    if near is None:
        if len(found) > 1:
            raise RouteFailure("bad_request", f"{name} names {len(found)} pads, at {where}: say which, like {name}@{found[0].x},{found[0].y}")
        return found[0]
    best = min(found, key=lambda pad: math.dist((pad.x, pad.y), near))
    if math.dist((best.x, best.y), near) > PAD_REACH:
        raise RouteFailure("bad_request", f"no pad {name} within {PAD_REACH} mm of ({near[0]}, {near[1]}): it is at {where}")
    return best


def _near_segment(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float], reach: float) -> bool:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy) <= reach


def connected(start: PadInfo, target: PadInfo, items: list[Item]) -> bool:
    """Whether copper tracks and vias of `start.net` connect `start` to `target`."""
    def on_pad(item: Item, pad: PadInfo) -> bool:
        if item.kind == "via":
            return math.hypot(item.start[0] - pad.x, item.start[1] - pad.y) <= pad.half
        return item.layer in pad.layers and any(
            math.hypot(end[0] - pad.x, end[1] - pad.y) <= pad.half for end in (item.start, item.end))

    def touch(a: Item, b: Item) -> bool:
        if a.kind == "track" and b.kind == "track" and a.layer != b.layer:
            return False
        reach = max(a.width, b.width) / 2
        return (any(_near_segment(end, b.start, b.end, reach) for end in (a.start, a.end))
                or any(_near_segment(end, a.start, a.end, reach) for end in (b.start, b.end)))

    net = [item for item in items if item.net == start.net]
    frontier = [item for item in net if on_pad(item, start)]
    seen = {item.id for item in frontier}
    while frontier:
        item = frontier.pop()
        if on_pad(item, target):
            return True
        for other in net:
            if other.id not in seen and touch(item, other):
                seen.add(other.id)
                frontier.append(other)
    return False


def normalize_socket_uri(socket_path: str) -> str:
    """Ensure a KiCad IPC socket path has an `ipc://` scheme prefix."""
    raw = str(socket_path).strip()
    return raw if raw.startswith("ipc://") else f"ipc://{raw}"


def resolve_explicit_socket(socket_path: str | None = None) -> str | None:
    """Return an explicit IPC socket URI from `--socket` or `KICAD_API_SOCKET`."""
    if socket_path:
        return normalize_socket_uri(socket_path)
    env_sock = os.environ.get("KICAD_API_SOCKET", "").strip()
    if env_sock:
        return normalize_socket_uri(env_sock)
    return None


def report_routing_handoff() -> None:
    """Emit a soft handoff notice on stderr when ROUTING_HANDOFF_AT has elapsed."""
    deadline = os.environ.get("ROUTING_HANDOFF_AT")
    if deadline and time.time() >= float(deadline):
        print(
            "Routing handoff requested. Finish or cancel the current gesture, leave KiCad idle "
            "and return now for inspection.",
            file=sys.stderr,
        )


class KipyBoard(KipyBoardCacheMixin):
    """Live headless KiCad board over IPC, bound to an explicit socket."""

    def __init__(self, socket_path: str | None = None):
        from kipy import KiCad
        from kipy.util.board_layer import canonical_name, is_copper_layer, layer_from_canonical_name

        self.canonical_name, self.layer_id, self.is_copper = canonical_name, layer_from_canonical_name, is_copper_layer
        uri = resolve_explicit_socket(socket_path)
        if not uri:
            raise RouteFailure("bad_request", "no KiCad IPC socket specified: pass --socket or set KICAD_API_SOCKET")
        self.kicad = KiCad(socket_path=uri, timeout_ms=60000)
        self.board = self.kicad.get_board()
        self.name = pathlib.PurePosixPath(self.board.document.board_filename).stem
        self.project = self.board.document.project.path
        self.init_ipc_caches()

    def pad(self, spec: str) -> PadInfo:
        name, near = split_pad_spec(spec)
        reference, _, number = name.rpartition(".")
        fps = self.footprints_for_ref(reference)
        if not fps:
            raise RouteFailure("bad_request", f"no footprint {reference} on {self.name}")
        found = [
            self._pad_info(spec, fp, pad)
            for fp in fps
            for pad in fp.definition.pads
            if pad.number == number
        ]
        if not found:
            raise RouteFailure("bad_request", f"{reference} has no pad {number}")
        return choose_pad(name, near, found)

    def _pad_info(self, spec: str, footprint, pad) -> PadInfo:
        from kicad_route_quality import PadCopper

        info = extract_pad_geometry(pad, self.canonical_name, self.copper_here)
        layers = info["layers"] if info else ()
        center = info["center"] if info else (pad.position.x / 1e6, pad.position.y / 1e6)
        px, py = info["position"] if info else (pad.position.x / 1e6, pad.position.y / 1e6)
        size_mm = info["size"] if info else (0.0, 0.0)
        angle_deg = info["angle_deg"] if info else float(pad.padstack.angle.degrees)
        shape_name = info["shape"] if info else "unknown"
        round_ratio = info["round_ratio"] if info else 0.0
        net_name = info["net"] if info else pad.net.name
        others = tuple(
            pad_copper_box(other)
            for other in footprint.definition.pads
            if other.net.name != pad.net.name
            and any(self.is_copper(layer) and self.canonical_name(layer) in layers for layer in other.padstack.layers)
        )
        return PadInfo(
            spec,
            net_name,
            px,
            py,
            layers,
            min(size_mm) / 2.0,
            len(layers) > 1,
            size_mm,
            angle_deg,
            shape_name == "circle",
            PadCopper(center, size_mm, angle_deg, shape_name, round_ratio),
            others,
        )

    def pad_boxes(self) -> list:
        """Return `(name, net, box)` for every copper pad on the board."""
        out = []
        for footprint in self.all_footprints():
            reference = footprint.reference_field.text.value
            for pad in footprint.definition.pads:
                if any(self.copper_here(layer) for layer in pad.padstack.layers):
                    out.append((f"{reference}.{pad.number}", pad.net.name, pad_copper_box(pad)))
        return out

    def copper_here(self, layer) -> bool:
        return self.is_copper(layer) and layer in self.enabled_layer_ids()

    def net_names(self) -> list[str]:
        return list(self.net_map())

    def items(self) -> list[Item]:
        self.wait_ready()
        out = []
        for track in self.board.get_tracks():
            out.append(
                Item(
                    str(track.id.value),
                    "track",
                    track.net.name,
                    self.canonical_name(track.layer),
                    (track.start.x / 1e6, track.start.y / 1e6),
                    (track.end.x / 1e6, track.end.y / 1e6),
                    track.width / 1e6,
                )
            )
        for via in self.board.get_vias():
            at = (via.position.x / 1e6, via.position.y / 1e6)
            out.append(Item(str(via.id.value), "via", via.net.name, None, at, at, via.diameter / 1e6))
        return out

    def wait_ready(self) -> None:
        for _ in range(30):
            try:
                self.board.get_enabled_layers()
                return
            except Exception as error:
                if "busy" not in str(error).lower():
                    raise RouteFailure("ipc_failed", f"IPC failed: {error}") from error
                time.sleep(0.1)
        raise RouteFailure("ipc_failed", "KiCad stayed busy: a tool or dialog is holding it")

    def clear_selection(self) -> None:
        self.board.clear_selection()

    def save(self) -> None:
        self.board.save()

    def text(self) -> str:
        return self.board.get_as_string()

    def quality(self) -> dict:
        from kicad_route_quality import audit_live_board

        findings, _ = audit_live_board(pathlib.Path(self.project), self.board)
        result = {}
        for item in findings:
            if item.severity in {"error", "warning"}:
                identity = (item.severity, item.rule, item.net, item.layer, item.point_mm, item.message)
                occurrence = 0
                while (identity, occurrence) in result:
                    occurrence += 1
                result[identity, occurrence] = f"{item.severity}: {item.rule} at {item.point_mm}: {item.message}"
        return result
