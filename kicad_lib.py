#!/usr/bin/env python3
"""Shared KiCad CLI/DRC/render core, local footprint/STEP index, and strict pin-map hydrator."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time

REPO = pathlib.Path(__file__).resolve().parent
GND_NETS = frozenset({"GND", "AGND", "DGND", "0"})
HARD_DRC_TYPES = frozenset({
    "courtyard_overlap", "courtyards_overlap", "clearance", "copper_edge_clearance",
    "hole_clearance", "hole_to_hole", "drilled_holes_too_close", "shorting_items",
    "malformed_outline", "track_width", "via_diameter", "annular_width",
    "npth_inside_courtyard", "pth_inside_courtyard", "solder_mask_bridge",
})

_SMD_METRIC = {
    "0402": "0402_1005Metric",
    "0603": "0603_1608Metric",
    "0805": "0805_2012Metric",
    "1206": "1206_3216Metric",
    "1210": "1210_3225Metric",
}
_IC_PKGS = (
    ("28-TSSOP", "Package_SO:TSSOP-28_4.4x9.7mm_P0.65mm"),
    ("20-TSSOP", "Package_SO:TSSOP-20_4.4x6.5mm_P0.65mm"),
    ("16-TSSOP", "Package_SO:TSSOP-16_4.4x5mm_P0.65mm"),
    ("20-SSOP", "Package_SO:SSOP-20_5.3x7.2mm_P0.65mm"),
    ("16-SOIC", "Package_SO:SOIC-16_3.9x9.9mm_P1.27mm"),
    ("14-SOIC", "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm"),
    ("8-SOIC", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"),
    ("MSOP-8", "Package_SO:MSOP-8_3x3mm_P0.65mm"),
    ("16-DIP", "Package_DIP:DIP-16_W7.62mm"),
    ("14-DIP", "Package_DIP:DIP-14_W7.62mm"),
    ("8-DIP", "Package_DIP:DIP-8_W7.62mm"),
    ("SOT-223", "Package_TO_SOT_SMD:SOT-223-3_TabPin2"),
    ("SOT-23-5", "Package_TO_SOT_SMD:SOT-23-5"),
    ("SOT-23", "Package_TO_SOT_SMD:SOT-23"),
    ("TO-252", "Package_TO_SOT_SMD:TO-252-2"),
    ("TO-220-3", "Package_TO_SOT_THT:TO-220-3_Vertical"),
    ("TO-220", "Package_TO_SOT_THT:TO-220-3_Vertical"),
    ("TO-92", "Package_TO_SOT_THT:TO-92_Inline"),
)
_DIODE_PKGS = (
    ("DO-214AC", "Diode_SMD:D_SMA"),
    ("SMA", "Diode_SMD:D_SMA"),
    ("DO-214AA", "Diode_SMD:D_SMB"),
    ("SMB", "Diode_SMD:D_SMB"),
    ("SOD-123", "Diode_SMD:D_SOD-123"),
    ("SOD-323", "Diode_SMD:D_SOD-323"),
    ("DO-204AH", "Diode_THT:D_DO-35_SOD27_P7.62mm_Horizontal"),
    ("DO-35", "Diode_THT:D_DO-35_SOD27_P7.62mm_Horizontal"),
    ("DO-204AL", "Diode_THT:D_DO-41_SOD81_P10.16mm_Horizontal"),
    ("DO-41", "Diode_THT:D_DO-41_SOD81_P10.16mm_Horizontal"),
)
_ELECTROMECH_LIBS = (
    "Connector_Audio", "Connector_BarrelJack", "Connector_DIN", "Connector_RJ",
    "Potentiometer_THT", "Button_Switch_THT", "Button_Switch_SMD", "Rotary_Encoder",
)
_PIN_ALIASES: dict[str, dict[str, str]] = {
    "diode": {"a": "2", "k": "1"},
    "led": {"a": "2", "k": "1"},
    "cap_elec": {"+": "1", "-": "2"},
    "jack_1_4": {"tip": "T", "ring": "R", "sleeve": "S", "tip_sw": "TN", "ring_sw": "RN", "sleeve_sw": "SN"},
    "jack_3_5": {"tip": "T", "ring": "R", "sleeve": "S", "tip_sw": "TN", "ring_sw": "RN", "sleeve_sw": "SN"},
    "dc_jack": {"center": "1", "sleeve": "2", "switch": "3"},
    "xlr": {"1": "1", "2": "2", "3": "3", "g": "G", "shield": "G", "hot": "2", "cold": "3"},
    "pot": {"ccw": "1", "wiper": "2", "cw": "3"},
    "encoder": {"a": "A", "b": "B", "c": "C", "sw1": "S1", "sw2": "S2"},
}
_LOCK = threading.Lock()
_INDEX: KiCadIndex | None = None


def is_gnd(net: str) -> bool:
    return str(net).strip().upper().lstrip("/") in GND_NETS


def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text)).strip("_") or "part"


def board_slug(project_dir: pathlib.Path) -> str:
    p = project_dir.resolve()
    return p.parent.name if p.name == "_draft" else p.name


def load_dotenv(repo: pathlib.Path = REPO) -> None:
    f = repo / ".env"
    if not f.is_file():
        return
    for ln in f.read_text(encoding="utf-8").splitlines():
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def kicad_cli() -> str:
    return os.environ.get("KICAD_CLI") or shutil.which("kicad-cli-nightly") or shutil.which("kicad-cli") or "kicad-cli-nightly"


def extract_json_block(text: str) -> dict | None:
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    for raw in reversed(blocks):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text[m.start() :])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    return None


def load_project_refs(project_dir: pathlib.Path) -> tuple[dict, dict, dict[str, dict]]:
    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    parts_data = json.loads((project_dir / "parts.json").read_text(encoding="utf-8"))
    ref_to_part: dict[str, dict] = {}
    for info in (parts_data.get("parts") or {}).values():
        for ref in info.get("refs") or []:
            ref_to_part[ref] = info
    return circuit, parts_data, ref_to_part


def file_sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic_swap_dir(stage_dir: pathlib.Path, target_dir: pathlib.Path) -> None:
    """Atomically replace target_dir with stage_dir without leaving mixed generations."""
    old_dir = target_dir.parent / f"_{target_dir.name}_old_{os.getpid()}"
    if old_dir.exists():
        shutil.rmtree(old_dir, ignore_errors=True)
    if target_dir.exists():
        target_dir.rename(old_dir)
    stage_dir.rename(target_dir)
    if old_dir.exists():
        shutil.rmtree(old_dir, ignore_errors=True)


def _eval_drc_dict(drc: dict, *, allow_unconnected: bool = False) -> dict:
    unconn = len(drc.get("unconnected_items") or [])
    errors, warns = [], 0
    for v in drc.get("violations") or []:
        vtype, sev = str(v.get("type") or ""), str(v.get("severity") or "")
        if vtype in ("unconnected_items", "unconnected"):
            continue
        if sev == "error" or vtype in HARD_DRC_TYPES:
            errors.append(f"{vtype}: {v.get('description', '')}")
        else:
            warns += 1
    ok = len(errors) == 0 and (allow_unconnected or unconn == 0)
    return {"ok": ok, "unconnected": unconn, "errors": errors, "warnings": warns, "pcb_sha256": drc.get("pcb_sha256")}


def drc_matches_pcb(drc_json: pathlib.Path, pcb_path: pathlib.Path, *, allow_unconnected: bool = False) -> dict | None:
    if not drc_json.is_file() or not pcb_path.is_file():
        return None
    try:
        drc = json.loads(drc_json.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(drc, dict) or drc.get("pcb_sha256") != file_sha256(pcb_path):
        return None
    return _eval_drc_dict(drc, allow_unconnected=allow_unconnected)


def run_drc(pcb_path: pathlib.Path, out_json: pathlib.Path, *, refill_zones: bool = False, allow_unconnected: bool = False) -> dict:
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.unlink(missing_ok=True)
    cmd = [kicad_cli(), "pcb", "drc", "--format", "json", "--severity-all"]
    if refill_zones:
        cmd.append("--refill-zones")
    cmd += ["--output", str(out_json), str(pcb_path)]
    t0 = time.monotonic()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"ok": False, "unconnected": -1, "errors": [f"kicad-cli drc error: {exc}"], "warnings": 0, "det_drc_sec": round(time.monotonic() - t0, 3)}
    dt = round(time.monotonic() - t0, 3)
    if r.returncode != 0 or not out_json.is_file():
        return {"ok": False, "unconnected": -1, "errors": [f"kicad-cli drc failed: {(r.stderr or r.stdout)[-250:].strip()}"], "warnings": 0, "det_drc_sec": dt}
    drc = json.loads(out_json.read_text(encoding="utf-8"))
    drc["pcb_sha256"] = file_sha256(pcb_path)
    out_json.write_text(json.dumps(drc, indent=2) + "\n", encoding="utf-8")
    res = _eval_drc_dict(drc, allow_unconnected=allow_unconnected)
    res["det_drc_sec"] = dt
    return res


def render_views(pcb_path: pathlib.Path, out_dir: pathlib.Path, *, prefix: str = "", include_iso: bool = True, svg_layers: str = "F.Cu,F.SilkS,F.CrtYd,Edge.Cuts") -> tuple[list[str], list[str], float]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cli = kicad_cli()
    m_dir = index().model_dir
    dvar = ["-D", f"KICAD10_3DMODEL_DIR={m_dir}"] if m_dir else []
    jobs = [
        (f"{prefix}3d_top.png", [cli, "pcb", "render", "--side", "top", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / f"{prefix}3d_top.png"), str(pcb_path)]),
        (f"{prefix}3d_bottom.png", [cli, "pcb", "render", "--side", "bottom", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / f"{prefix}3d_bottom.png"), str(pcb_path)]),
        (f"{prefix}2d_top.svg", [cli, "pcb", "export", "svg", "--mode-single", "--page-size-mode", "2", "--exclude-drawing-sheet", "--layers", svg_layers, "-o", str(out_dir / f"{prefix}2d_top.svg"), str(pcb_path)]),
    ]
    if include_iso:
        jobs.append((f"{prefix}3d_iso.png", [cli, "pcb", "render", "--side", "top", "--rotate", "-45,0,30", "--perspective", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / f"{prefix}3d_iso.png"), str(pcb_path)]))
    for name, _ in jobs:
        p = out_dir / name
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    t0 = time.monotonic()
    renders, errs = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futs = [(name, pool.submit(subprocess.run, cmd, capture_output=True, text=True, timeout=60)) for name, cmd in jobs]
        for name, fut in futs:
            try:
                r = fut.result()
                p = out_dir / name
                if r.returncode == 0 and p.is_file() and p.stat().st_size > 0:
                    renders.append(name)
                else:
                    errs.append(f"render {name} failed: {(r.stderr or r.stdout)[-180:].strip()}")
            except (subprocess.TimeoutExpired, OSError) as exc:
                errs.append(f"render {name} error: {exc}")
    return renders, errs, round(time.monotonic() - t0, 3)


def _first_dir(env_var: str, defaults: tuple[str, ...]) -> pathlib.Path | None:
    if v := os.environ.get(env_var):
        p = pathlib.Path(v)
        return p if p.is_dir() else None
    for d in defaults:
        p = pathlib.Path(d)
        if p.is_dir():
            return p
    return None


class KiCadIndex:
    def __init__(self, fp_dir: pathlib.Path | None = None, model_dir: pathlib.Path | None = None):
        self.fp_dir = fp_dir
        self.model_dir = model_dir
        self.fps: dict[str, pathlib.Path] = {}
        self.by_lib: dict[str, list[str]] = {}
        self.steps: dict[str, pathlib.Path] = {}
        self._pads: dict[str, set[str]] = {}
        if fp_dir and fp_dir.is_dir():
            for p in fp_dir.glob("*.pretty/*.kicad_mod"):
                lib, name = p.parent.stem, p.stem
                self.fps[f"{lib}:{name}"] = p
                self.by_lib.setdefault(lib, []).append(name)
            for names in self.by_lib.values():
                names.sort()
        if model_dir and model_dir.is_dir():
            for p in model_dir.glob("*.3dshapes/*.step"):
                self.steps[f"{p.parent.stem}:{p.stem}"] = p

    def read_pads(self, fp_ref: str) -> set[str]:
        with _LOCK:
            cached = self._pads.get(fp_ref)
        if cached is not None:
            return cached
        p = self.fps.get(fp_ref)
        txt = p.read_text(encoding="utf-8", errors="ignore") if p else ""
        pads = set(re.findall(r'\(pad\s+"([^"]+)"', txt))
        with _LOCK:
            self._pads[fp_ref] = pads
        return pads


def index() -> KiCadIndex:
    global _INDEX
    with _LOCK:
        if _INDEX is None:
            _INDEX = KiCadIndex(
                _first_dir("KICAD_FP_DIR", ("/usr/share/kicad-nightly/footprints", "/usr/share/kicad/footprints")),
                _first_dir("KICAD_3D_DIR", ("/usr/share/kicad-nightly/3dmodels", "/usr/share/kicad/3dmodels")),
            )
        return _INDEX


def _mm_val(text: str) -> float | None:
    m = re.search(r"\((\d+(?:\.\d+)?)mm\)", text) or re.search(r"(\d+(?:\.\d+)?)\s*mm", text)
    return float(m.group(1)) if m else None


def build_pin_map(part_type: str, circuit_pins: list[str], fp_pads: set[str]) -> dict[str, str] | None:
    if not circuit_pins or not fp_pads:
        return None
    if all(p in fp_pads for p in circuit_pins):
        return {p: p for p in circuit_pins}
    aliases = _PIN_ALIASES.get(part_type.lower(), {})
    out = {}
    for pin in circuit_pins:
        if pin in fp_pads:
            out[pin] = pin
        elif (target := aliases.get(pin.lower())) and target in fp_pads:
            out[pin] = target
        else:
            return None
    return out


def find_footprint(part: dict, cspec: dict | None, idx: KiCadIndex) -> str | None:
    if not idx.fps or part.get("supplier") == "module":
        return None
    t = str((cspec or {}).get("type") or "").lower()
    pkg = str(part.get("package") or "")
    pkg_u = pkg.upper()
    asm = str(part.get("assembly") or "").lower()
    desc = str(part.get("description") or "")
    params = part.get("parameters") or {}
    pins = list(((cspec or {}).get("pins") or {}).keys())

    # 1. Standard SMD passives (0402..1210): strictly from supplier package, never hallucinated from cspec
    if asm == "smt" and t in ("resistor", "cap_cer", "ferrite", "led"):
        for code, metric in _SMD_METRIC.items():
            if re.search(rf"\b{code}\b", pkg):
                ref = {"resistor": f"Resistor_SMD:R_{metric}", "cap_cer": f"Capacitor_SMD:C_{metric}", "ferrite": f"Inductor_SMD:L_{metric}", "led": f"LED_SMD:LED_{metric}"}[t]
                if ref in idx.fps:
                    return ref

    # 2. Standard diodes & THT 2-lead LEDs
    for tok, ref in _DIODE_PKGS:
        if re.search(rf"(?:^|[^A-Z0-9]){re.escape(tok)}(?:[^A-Z0-9]|$)", pkg_u) and ref in idx.fps:
            return ref
    if t == "led" and asm == "tht":
        if any(k in pkg_u.lower() for k in ("3 lead", "4 lead", "tri-lead")):
            return None
        sz = f"{params.get('Lens Size', '')} {desc}"
        if (re.search(r"\b3(?:\.0)?\s*mm\b", sz, re.I) or re.search(r"\bT-1\b(?!\s*3/4)", sz, re.I)) and "LED_THT:LED_D3.0mm" in idx.fps:
            return "LED_THT:LED_D3.0mm"
        if (re.search(r"\b5(?:\.0)?\s*mm\b", sz, re.I) or re.search(r"T-1\s*3/4", sz, re.I)) and "LED_THT:LED_D5.0mm" in idx.fps:
            return "LED_THT:LED_D5.0mm"

    # 3. Radial electrolytic & film capacitors (THT only)
    if asm == "tht" and (t == "cap_elec" or "radial, can" in pkg.lower()):
        d = _mm_val(str(params.get("Diameter") or params.get("Size / Dimension") or ""))
        p = _mm_val(str(params.get("Lead Spacing") or ""))
        if d and p:
            ref = f"Capacitor_THT:CP_Radial_D{d:.1f}mm_P{p:.2f}mm"
            if ref in idx.fps:
                return ref
    if asm == "tht" and t == "cap_film":
        m = re.search(r"(\d+(?:\.\d+)?)mm\s*x\s*(\d+(?:\.\d+)?)mm", str(params.get("Size / Dimension") or ""))
        p = _mm_val(str(params.get("Lead Spacing") or ""))
        if m and p:
            want_l, want_w = float(m.group(1)), float(m.group(2))
            best = []
            for name in idx.by_lib.get("Capacitor_THT", ()):
                fm = re.match(r"^C_Rect_L(\d+(?:\.\d+)?)mm_W(\d+(?:\.\d+)?)mm_P(\d+(?:\.\d+)?)mm", name)
                if fm:
                    fl, fw, fp_ = float(fm.group(1)), float(fm.group(2)), float(fm.group(3))
                    if abs(fl - want_l) <= 0.5 and abs(fw - want_w) <= 0.5 and abs(fp_ - p) <= 0.25:
                        ref = f"Capacitor_THT:{name}"
                        best.append((ref in idx.steps, -(abs(fl - want_l) + abs(fw - want_w)), ref))
            if best:
                return max(best)[2]

    # 4. Standard IC & regulator packages (skip SOT-23 for diodes where pinout differs)
    for tok, ref in _IC_PKGS:
        if t == "diode" and tok == "SOT-23":
            continue
        if re.search(rf"(?:^|[^A-Z0-9]){re.escape(tok)}(?:[^A-Z0-9]|$)", pkg_u) and ref in idx.fps:
            return ref

    # 5. 2.54mm vertical pin headers & sockets (THT + 1-row/2-row SMD)
    pitch_str = str(params.get("Pitch - Mating") or "")
    if (t == "header" or "2.54mm" in pitch_str) and not any(w in desc.lower() for w in ("right angle", "r/a", "2.00mm", "1.27mm")):
        if not pitch_str or "2.54" in pitch_str or "0.100" in pitch_str:
            try:
                pos = int(str(params.get("Number of Positions") or (cspec or {}).get("positions") or 0))
                rows = int(str(params.get("Number of Rows") or (cspec or {}).get("rows") or 1))
            except ValueError:
                pos, rows = 0, 0
            if pos > 0 and rows > 0 and pos % rows == 0:
                cols = pos // rows
                is_sock = any(w in f"{params.get('Contact Type', '')} {desc}".lower() for w in ("socket", "receptacle"))
                lib = "Connector_PinSocket_2.54mm" if is_sock else "Connector_PinHeader_2.54mm"
                pfx = "PinSocket" if is_sock else "PinHeader"
                if asm == "smt":
                    ref = f"{lib}:{pfx}_{rows}x{cols:02d}_P2.54mm_Vertical_SMD{'_Pin1Left' if rows == 1 else ''}"
                else:
                    ref = f"{lib}:{pfx}_{rows}x{cols:02d}_P2.54mm_Vertical"
                if ref in idx.fps:
                    return ref

    # 6. Stock electromechanical libraries (exact MPN token first, then clean series prefix)
    mpn = str(part.get("mpn") or "").strip()
    tokens = [mpn] if len(mpn) >= 5 else []
    base = mpn.split("-", 1)[0]
    if len(base) >= 6 and base != mpn:
        tokens.append(base)
    if mpn.upper().startswith("PEC11R"):
        tokens.append("EC11E")
    for tok in tokens:
        pat = re.compile(rf"(?:^|_){re.escape(tok)}(?:_|$|-)", re.IGNORECASE)
        hits = []
        for lib in _ELECTROMECH_LIBS:
            for name in idx.by_lib.get(lib, ()):
                if pat.search(name):
                    ref = f"{lib}:{name}"
                    if pins and build_pin_map(t, pins, idx.read_pads(ref)) is None:
                        continue
                    clean_var = not any(x in name for x in ("CircularHoles", "HandSoldering"))
                    hits.append((ref in idx.steps, clean_var, -len(name), ref))
        if hits:
            return max(hits)[3]
    return None


def hydrate_part(part: dict, cspec: dict | None = None, idx: KiCadIndex | None = None) -> dict:
    idx = idx or index()
    fp_ref = find_footprint(part, cspec, idx)
    if not fp_ref:
        return {"footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "tier": 0}
    pins = list(((cspec or {}).get("pins") or {}).keys())
    pm = build_pin_map(str((cspec or {}).get("type") or ""), pins, idx.read_pads(fp_ref)) if pins else None
    if pins and pm is None:
        return {"footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "tier": 0}
    step = idx.steps.get(fp_ref)
    return {
        "footprint": fp_ref,
        "model_3d": str(step) if step else None,
        "pin_map": pm,
        "hydration": "stock_full" if step else "stock_fp",
        "tier": 3 if step else 2,
    }


def hydrate_project(project_dir: pathlib.Path) -> dict:
    t0 = time.monotonic()
    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    pj = project_dir / "parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    idx = index()
    cparts = circuit.get("parts") or {}
    counts: dict = {"stock_full": 0, "stock_fp": 0, "custom": 0}
    for mpn, info in (data.get("parts") or {}).items():
        if info.get("hydration") == "custom_ready" and info.get("footprint") and info.get("pin_map"):
            counts["custom"] += 1
            continue
        refs = info.get("refs") or []
        cspec = dict(cparts.get(refs[0]) or {}) if refs else None
        if cspec and len(refs) > 1:
            merged_pins = {}
            for r in refs:
                merged_pins.update((cparts.get(r) or {}).get("pins") or {})
            cspec["pins"] = merged_pins
        h = hydrate_part(info, cspec, idx)
        info.update({"footprint": h["footprint"], "model_3d": h["model_3d"], "pin_map": h["pin_map"], "hydration": h["hydration"]})
        counts[h["hydration"]] += 1
    pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    counts["det_sec"] = round(time.monotonic() - t0, 3)
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hydrate").add_argument("project", type=pathlib.Path)
    args = ap.parse_args(argv)
    counts = hydrate_project(args.project)
    data = json.loads((args.project / "parts.json").read_text(encoding="utf-8"))
    for mpn, info in (data.get("parts") or {}).items():
        print(f"{info['hydration']:10s} | {mpn:22s} | fp={info.get('footprint') or '-':55s} | step={'yes' if info.get('model_3d') else 'no ':3s} | pins={info.get('pin_map')}")
    print(f"SUMMARY: stock_full={counts['stock_full']} stock_fp={counts['stock_fp']} custom={counts['custom']} det={counts['det_sec']:.3f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
