#!/usr/bin/env python3
"""Local KiCad footprint + 3D STEP index and deterministic part hydrator. Stdlib only."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import threading
import time

_SMD_METRIC = {
    "0402": "0402_1005Metric",
    "0603": "0603_1608Metric",
    "0805": "0805_2012Metric",
    "1206": "1206_3216Metric",
    "1210": "1210_3225Metric",
}
_IC_PKGS = (
    ("20-TSSOP", "Package_SO:TSSOP-20_4.4x6.5mm_P0.65mm"),
    ("16-TSSOP", "Package_SO:TSSOP-16_4.4x5mm_P0.65mm"),
    ("16-SOIC", "Package_SO:SOIC-16_3.9x9.9mm_P1.27mm"),
    ("14-SOIC", "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm"),
    ("8-SOIC", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"),
    ("16-DIP", "Package_DIP:DIP-16_W7.62mm"),
    ("14-DIP", "Package_DIP:DIP-14_W7.62mm"),
    ("8-DIP", "Package_DIP:DIP-8_W7.62mm"),
    ("SOT-223", "Package_TO_SOT_SMD:SOT-223-3_TabPin2"),
    ("SOT-23-5", "Package_TO_SOT_SMD:SOT-23-5"),
    ("SOT-23", "Package_TO_SOT_SMD:SOT-23"),
    ("TO-220-3", "Package_TO_SOT_THT:TO-220-3_Vertical"),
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
    "Connector_Audio",
    "Connector_BarrelJack",
    "Connector_DIN",
    "Connector_RJ",
    "Potentiometer_THT",
    "Button_Switch_THT",
    "Button_Switch_SMD",
    "Rotary_Encoder",
)
_PIN_ALIASES: dict[str, dict[str, str]] = {
    "diode": {"a": "2", "k": "1", "1": "1", "2": "2"},
    "led": {"a": "2", "k": "1", "1": "1", "2": "2"},
    "cap_elec": {"+": "1", "-": "2", "1": "1", "2": "2"},
    "jack_1_4": {"tip": "T", "ring": "R", "sleeve": "S", "tip_sw": "TN", "ring_sw": "RN", "sleeve_sw": "SN"},
    "jack_3_5": {"tip": "T", "ring": "R", "sleeve": "S", "tip_sw": "TN", "ring_sw": "RN", "sleeve_sw": "SN"},
    "dc_jack": {"center": "1", "sleeve": "2", "switch": "3"},
    "pot": {"ccw": "1", "wiper": "2", "cw": "3"},
    "encoder": {"a": "A", "b": "B", "c": "C", "sw1": "S1", "sw2": "S2"},
}
_LOCK = threading.Lock()
_INDEX: KiCadIndex | None = None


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
        if fp_ref not in self._pads:
            p = self.fps.get(fp_ref)
            txt = p.read_text(encoding="utf-8", errors="ignore") if p else ""
            self._pads[fp_ref] = set(re.findall(r'\(pad\s+"([^"]+)"', txt))
        return self._pads[fp_ref]


def index() -> KiCadIndex:
    global _INDEX
    with _LOCK:
        if _INDEX is None:
            _INDEX = KiCadIndex(
                _first_dir("KICAD_FP_DIR", ("/usr/share/kicad-nightly/footprints", "/usr/share/kicad/footprints")),
                _first_dir("KICAD_3D_DIR", ("/usr/share/kicad-nightly/3dmodels", "/usr/share/kicad/3dmodels")),
            )
        return _INDEX


def reset_index() -> None:
    global _INDEX
    with _LOCK:
        _INDEX = None


def _mm_val(text: str) -> float | None:
    m = re.search(r"\((\d+(?:\.\d+)?)mm\)", text) or re.search(r"(\d+(?:\.\d+)?)\s*mm", text)
    return float(m.group(1)) if m else None


def find_footprint(part: dict, cspec: dict | None, idx: KiCadIndex) -> str | None:
    if not idx.fps or part.get("supplier") == "module":
        return None
    t = str((cspec or {}).get("type") or "").lower()
    pkg = str(part.get("package") or "")
    pkg_u = pkg.upper()
    asm = str(part.get("assembly") or "").lower()
    desc = str(part.get("description") or "")
    params = part.get("parameters") or {}

    # 1. Standard SMD passives (0402..1210)
    if asm == "smt" and t in ("resistor", "cap_cer", "ferrite", "led"):
        src = f"{pkg} {(cspec or {}).get('pkg', '')}"
        for code, metric in _SMD_METRIC.items():
            if re.search(rf"\b{code}\b", src):
                ref = {
                    "resistor": f"Resistor_SMD:R_{metric}",
                    "cap_cer": f"Capacitor_SMD:C_{metric}",
                    "ferrite": f"Inductor_SMD:L_{metric}",
                    "led": f"LED_SMD:LED_{metric}",
                }[t]
                if ref in idx.fps:
                    return ref

    # 2. Standard diodes & THT 2-lead LEDs
    for tok, ref in _DIODE_PKGS:
        if re.search(rf"(?:^|[^A-Z0-9]){re.escape(tok)}(?:[^A-Z0-9]|$)", pkg_u) and ref in idx.fps:
            return ref
    if t == "led" and asm == "tht":
        if any(k in pkg_u.lower() for k in ("3 lead", "4 lead", "tri-lead")):
            return None
        sz = f"{params.get('Lens Size', '')} {desc}".lower()
        for mm, ref in (("3mm", "LED_THT:LED_D3.0mm"), ("5mm", "LED_THT:LED_D5.0mm")):
            if mm in sz and ref in idx.fps:
                return ref

    # 3. Radial electrolytic & film capacitors
    if t == "cap_elec" or "radial, can" in pkg.lower():
        d, p = _mm_val(str(params.get("Size / Dimension") or "")), _mm_val(str(params.get("Lead Spacing") or ""))
        if d and p:
            ref = f"Capacitor_THT:CP_Radial_D{d:.1f}mm_P{p:.2f}mm"
            if ref in idx.fps:
                return ref
    if t == "cap_film":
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

    # 4. Standard IC & regulator packages
    for tok, ref in _IC_PKGS:
        if re.search(rf"(?:^|[^A-Z0-9]){re.escape(tok)}(?:[^A-Z0-9]|$)", pkg_u) and ref in idx.fps:
            return ref

    # 5. 2.54mm pin headers & sockets
    if t == "header" or ("2.54mm" in str(params.get("Pitch - Mating") or "") and params.get("Number of Positions") and params.get("Number of Rows")):
        try:
            pos = int(str(params.get("Number of Positions") or (cspec or {}).get("positions") or 0))
            rows = int(str(params.get("Number of Rows") or (cspec or {}).get("rows") or 1))
        except ValueError:
            pos, rows = 0, 0
        if pos > 0 and rows > 0 and pos % rows == 0:
            cols = pos // rows
            is_sock = any(w in f"{params.get('Contact Type', '')} {desc}".lower() for w in ("socket", "receptacle"))
            if asm == "smt" and rows == 1 and not is_sock:
                ref = f"Connector_PinHeader_2.54mm:PinHeader_1x{cols:02d}_P2.54mm_Vertical_SMD_Pin1Left"
                if ref in idx.fps:
                    return ref
            lib = "Connector_PinSocket_2.54mm" if is_sock else "Connector_PinHeader_2.54mm"
            pfx = "PinSocket" if is_sock else "PinHeader"
            ref = f"{lib}:{pfx}_{rows}x{cols:02d}_P2.54mm_Vertical"
            if ref in idx.fps:
                return ref

    # 6. Exact MPN match in stock electromechanical libraries
    mpn = str(part.get("mpn") or "").strip()
    if mpn.upper().startswith("PEC11R") and ("switch" in desc.lower() or "SW1" in ((cspec or {}).get("pins") or {})):
        ref = "Rotary_Encoder:RotaryEncoder_Alps_EC11E-Switch_Vertical_H20mm"
        if ref in idx.fps:
            return ref
    if len(mpn) >= 5:
        pat = re.compile(rf"(?:^|_){re.escape(mpn)}(?:_|$)", re.IGNORECASE)
        hits = []
        for lib in _ELECTROMECH_LIBS:
            for name in idx.by_lib.get(lib, ()):
                if pat.search(name):
                    ref = f"{lib}:{name}"
                    clean_var = not any(x in name for x in ("CircularHoles", "HandSoldering"))
                    hits.append((ref in idx.steps, clean_var, -len(name), ref))
        if hits:
            return max(hits)[3]
    return None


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


def hydrate_part(part: dict, cspec: dict | None = None, idx: KiCadIndex | None = None) -> dict:
    idx = idx or index()
    fp_ref = find_footprint(part, cspec, idx)
    if not fp_ref:
        return {"footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "tier": 0}
    step = idx.steps.get(fp_ref)
    pins = list(((cspec or {}).get("pins") or {}).keys())
    pm = build_pin_map(str((cspec or {}).get("type") or ""), pins, idx.read_pads(fp_ref)) if pins else None
    return {
        "footprint": fp_ref,
        "model_3d": str(step) if step else None,
        "pin_map": pm,
        "hydration": "stock_full" if step else "stock_fp",
        "tier": 3 if step else 2,
    }


def hydrate_project(project_dir: pathlib.Path) -> dict[str, int]:
    t0 = time.monotonic()
    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    pj = project_dir / "parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    idx = index()
    counts = {"stock_full": 0, "stock_fp": 0, "custom": 0}
    for mpn, info in (data.get("parts") or {}).items():
        refs = info.get("refs") or []
        cspec = (circuit.get("parts") or {}).get(refs[0]) if refs else None
        h = hydrate_part(info, cspec, idx)
        info["footprint"] = h["footprint"]
        info["model_3d"] = h["model_3d"]
        info["pin_map"] = h["pin_map"]
        info["hydration"] = h["hydration"]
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
