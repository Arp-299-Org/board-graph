#!/usr/bin/env python3
"""Shared KiCad CLI/DRC/render core, local footprint/STEP index, and strict pin-map hydrator."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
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
    "diode": {"a": "2", "anode": "2", "k": "1", "cathode": "1"},
    "led": {"a": "2", "anode": "2", "k": "1", "cathode": "1"},
    "cap_elec": {"+": "1", "pos": "1", "-": "2", "neg": "2"},
    "jack_1_4": {"tip": "T", "ring": "R", "sleeve": "S", "tip_sw": "TN", "ring_sw": "RN", "sleeve_sw": "SN"},
    "jack_3_5": {"tip": "T", "ring": "R", "sleeve": "S", "tip_sw": "TN", "ring_sw": "RN", "sleeve_sw": "SN"},
    "dc_jack": {"center": "1", "sleeve": "2", "switch": "3"},
    "xlr": {"1": "1", "2": "2", "3": "3", "g": "G", "shield": "G", "hot": "2", "cold": "3"},
    "pot": {"ccw": "1", "wiper": "2", "cw": "3"},
    "encoder": {"a": "A", "b": "B", "c": "C", "sw1": "S1", "sw2": "S2"},
}
PART_TYPES: dict[str, dict] = {
    "resistor":   {"fields": "value, tol, pkg", "needs_value": True, "two_pin": True},
    "cap_cer":    {"fields": "value, v: number (volts), dielectric, pkg", "needs_value": True, "two_pin": True},
    "cap_elec":   {"fields": "value, v: number (volts), mount", "needs_value": True, "two_pin": True},
    "cap_film":   {"fields": "value, v: number (volts)", "needs_value": True, "two_pin": True},
    "pot":        {"fields": "value, taper: linear|log, size", "edge": "bottom", "needs_value": True, "allow_custom_pdf": True},
    "opamp":      {"fields": "part, pkg", "active": True, "active_ic": True},
    "ldo":        {"fields": "part, pkg", "active": True, "active_ic": True},
    "dac":        {"fields": "part, pkg", "active": True, "active_ic": True},
    "opto":       {"fields": "part, pkg", "active": True, "active_ic": True},
    "diode":      {"fields": "part, pkg", "two_pin": True, "active_ic": True},
    "ic":         {"fields": "part, pkg", "active": True, "active_ic": True, "allow_custom_pdf": True},
    "led":        {"fields": "color, mount", "edge": "bottom", "two_pin": True},
    "ferrite":    {"fields": "value, pkg", "two_pin": True},
    "jack_1_4":   {"fields": "poles: mono|stereo", "edge": "left", "connector": True, "port": True, "allow_custom_pdf": True},
    "jack_3_5":   {"fields": "poles: mono|stereo", "edge": "right", "connector": True, "port": True, "allow_custom_pdf": True},
    "dc_jack":    {"fields": "size", "edge": "top", "connector": True, "port": True, "allow_custom_pdf": True},
    "xlr":        {"fields": "gender: female|male", "edge": "top", "connector": True, "port": True, "allow_custom_pdf": True},
    "midi_din":   {"fields": "", "edge": "top", "connector": True, "port": True, "allow_custom_pdf": True},
    "rj45":       {"fields": "mount", "edge": "top", "connector": True, "active": True, "port": True, "allow_custom_pdf": True},
    "toggle":     {"fields": "poles", "edge": "bottom", "port": True, "allow_custom_pdf": True},
    "tactile":    {"fields": "mount", "port": True, "allow_custom_pdf": True},
    "footswitch": {"fields": "", "active": True, "port": True, "allow_custom_pdf": True},
    "encoder":    {"fields": "part", "edge": "bottom", "port": True, "allow_custom_pdf": True},
    "header":     {"fields": "positions: int, rows: int, mount", "active": True, "port": True},
    "module":     {"fields": "part, role", "port": True},
    "card_edge_500": {"fields": "", "edge": "right", "connector": True, "port": True},
}
HOLE_SPECS: dict[str, tuple[str, float, tuple[float, float, float, float]]] = {
    "4xM3": ("MountingHole:MountingHole_3.2mm_M3", 4.0, (-3.45, -3.45, 3.45, 3.45)),
    "4xM2.5": ("MountingHole:MountingHole_2.7mm_M2.5", 3.5, (-2.95, -2.95, 2.95, 2.95)),
    "4xM2": ("MountingHole:MountingHole_2.2mm_M2", 3.0, (-2.45, -2.45, 2.45, 2.45)),
}
_IEC_RADIAL_PITCH: dict[float, float] = {4.0: 1.5, 5.0: 2.0, 6.3: 2.5, 8.0: 3.5, 10.0: 5.0, 12.5: 5.0}
_SEXP_RE = re.compile(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()"]+')
_LOCK = threading.Lock()
_INDEX: KiCadIndex | None = None


def _quote(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
        return tok[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return tok


def parse_sexp(text: str) -> list:
    stack: list[list] = [[]]
    for tok in _SEXP_RE.findall(text):
        if tok == "(":
            node: list = []
            stack[-1].append(node)
            stack.append(node)
        elif tok == ")":
            if len(stack) == 1:
                raise ValueError("unbalanced S-expression: unexpected ')'")
            stack.pop()
        else:
            stack[-1].append(tok)
    if len(stack) != 1 or not stack[0]:
        raise ValueError("unbalanced S-expression")
    return stack[0][0]


def dump_sexp(node, indent: int = 0) -> str:
    if not isinstance(node, list):
        return str(node)
    if not any(isinstance(c, list) for c in node):
        return "(" + " ".join(str(c) for c in node) + ")"
    pad = "\t" * indent
    cpad = "\t" * (indent + 1)
    head = []
    i = 0
    while i < len(node) and not isinstance(node[i], list):
        head.append(str(node[i]))
        i += 1
    lines = ["(" + " ".join(head)]
    for child in node[i:]:
        if isinstance(child, list):
            lines.append(cpad + dump_sexp(child, indent + 1))
        else:
            lines.append(cpad + str(child))
    lines.append(pad + ")")
    return "\n".join(lines)


def _is_num(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _is_int(x: object) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def validate_circuit_schema(circuit: object) -> list[str]:
    """Single-source upfront schema validator for circuit.json (runs at 0.00s before sourcing or SPICE)."""
    if not isinstance(circuit, dict):
        return ["circuit.json root must be a JSON object"]
    pts = circuit.get("parts")
    if not isinstance(pts, dict) or not pts:
        return ["circuit.json has no parts"]
    errs: list[str] = []
    for ref, spec in pts.items():
        if not isinstance(spec, dict):
            errs.append(f"{ref}: part spec must be an object")
            continue
        t = str(spec.get("type") or "").lower()
        pins = spec.get("pins")
        if not t or not isinstance(pins, dict) or not pins:
            errs.append(f"{ref}: missing type or pins")
            continue
        if t not in PART_TYPES:
            errs.append(f"{ref}: unknown part type {t!r}")
            continue
        if "v" in spec and spec["v"] is not None:
            if not _is_num(spec["v"]) or spec["v"] <= 0:
                errs.append(f"{ref}: v must be a positive number in volts (e.g. 25), got {spec['v']!r}")
        if t == "header":
            if "positions" in spec and spec["positions"] is not None and (not _is_int(spec["positions"]) or spec["positions"] <= 0):
                errs.append(f"{ref}: header positions must be a positive integer, got {spec['positions']!r}")
            if "rows" in spec and spec["rows"] is not None and (not _is_int(spec["rows"]) or spec["rows"] <= 0):
                errs.append(f"{ref}: header rows must be a positive integer, got {spec['rows']!r}")
        for pin, net in pins.items():
            if not isinstance(net, str) or not net.strip():
                errs.append(f"{ref}.{pin}: net name must be a non-empty string")
    if "board" in circuit and circuit["board"] is not None:
        brd = circuit["board"]
        if not isinstance(brd, dict):
            errs.append("board must be an object")
        else:
            for dim in ("width_mm", "height_mm", "max_width_mm", "max_height_mm"):
                if dim in brd and brd[dim] is not None and (not _is_num(brd[dim]) or brd[dim] <= 0):
                    errs.append(f"board.{dim} must be a positive number, got {brd[dim]!r}")
    if "sim" in circuit and circuit["sim"] is not None:
        sim = circuit["sim"]
        if not isinstance(sim, dict):
            errs.append("sim must be an object")
            return errs
        if "supplies" in sim and sim["supplies"] is not None:
            sups = sim["supplies"]
            if not isinstance(sups, list):
                errs.append('sim.supplies must be a list of objects (e.g. [{"net": "V9_IN", "v": 9.0}])')
            else:
                for i, s in enumerate(sups):
                    if not isinstance(s, dict) or not isinstance(s.get("net"), str) or not s["net"].strip() or not _is_num(s.get("v")):
                        errs.append(f'sim.supplies[{i}] must be {{"net": "<name>", "v": <number>}}')
        if "loads" in sim and sim["loads"] is not None:
            lds = sim["loads"]
            if not isinstance(lds, list):
                errs.append('sim.loads must be a list of objects (e.g. [{"net": "OUT", "r": 100000}])')
            else:
                for i, ld in enumerate(lds):
                    if not isinstance(ld, dict) or not isinstance(ld.get("net"), str) or not ld["net"].strip():
                        errs.append(f'sim.loads[{i}] must be {{"net": "<name>", "r": <number_or_spice_str>}}')
                    elif "r" in ld and ld["r"] is not None and not ((_is_num(ld["r"]) and ld["r"] > 0) or (isinstance(ld["r"], str) and ld["r"].strip())):
                        errs.append(f"sim.loads[{i}].r must be a positive number or SPICE value string")
        if "input" in sim and sim["input"] is not None:
            inp = sim["input"]
            if not isinstance(inp, dict) or not isinstance(inp.get("net"), str) or not inp["net"].strip():
                errs.append('sim.input must be {"net": "<name>", "ac": 1.0, "src_r": 1000}')
            else:
                if "ac" in inp and inp["ac"] is not None and (not _is_num(inp["ac"]) or inp["ac"] <= 0):
                    errs.append("sim.input.ac must be a positive number")
                if "src_r" in inp and inp["src_r"] is not None and not ((_is_num(inp["src_r"]) and inp["src_r"] >= 0) or (isinstance(inp["src_r"], str) and inp["src_r"].strip())):
                    errs.append("sim.input.src_r must be a non-negative number or SPICE value string")
        if "checks" in sim and sim["checks"] is not None:
            chks = sim["checks"]
            if not isinstance(chks, list):
                errs.append("sim.checks must be a list of check objects")
            else:
                for idx, chk in enumerate(chks):
                    if not isinstance(chk, dict):
                        errs.append(f"sim.checks[{idx}] must be an object")
                        continue
                    if "dc" in chk:
                        if not isinstance(chk["dc"], str) or not chk["dc"].strip() or not _is_num(chk.get("min")) or not _is_num(chk.get("max")) or chk["min"] > chk["max"]:
                            errs.append(f'sim.checks[{idx}] (dc) requires {{"dc": "<net>", "min": <num>, "max": <num>}} with min <= max')
                    elif "ac_db" in chk:
                        fl, fh = chk.get("f_low", 20), chk.get("f_high", 20000)
                        if not isinstance(chk["ac_db"], str) or not chk["ac_db"].strip() or not _is_num(fl) or not _is_num(fh) or fl <= 0 or fl > fh or not _is_num(chk.get("min_db")) or not _is_num(chk.get("max_db")) or chk["min_db"] > chk["max_db"]:
                            errs.append(f'sim.checks[{idx}] (ac_db) requires valid net, f_low <= f_high, and min_db <= max_db')
                    elif "tran_vpp" in chk:
                        amp, freq = chk.get("amp", 0.2), chk.get("freq", 1000)
                        if not isinstance(chk["tran_vpp"], str) or not chk["tran_vpp"].strip() or not _is_num(amp) or amp <= 0 or not _is_num(freq) or freq <= 0 or not _is_num(chk.get("min_vpp")) or not _is_num(chk.get("max_vpp")) or chk["min_vpp"] < 0 or chk["min_vpp"] > chk["max_vpp"]:
                            errs.append(f'sim.checks[{idx}] (tran_vpp) requires valid net, amp > 0, freq > 0, and 0 <= min_vpp <= max_vpp')
                    else:
                        errs.append(f"sim.checks[{idx}] has unknown check type {sorted(chk.keys())} (expected dc, ac_db, or tran_vpp)")
    return errs


def format_doer_contract(*, include_sim: bool = True) -> str:
    """Render canonical part types, pin aliases, board options, and sim schema directly from code constants."""
    types_s = ", ".join(f"{t} ({m['fields']})" if m.get("fields") else t for t, m in PART_TYPES.items())
    pin_rules = ", ".join(f"{t}: {'/'.join(sorted(a.keys()))}" for t, a in _PIN_ALIASES.items())
    holes_s = "|".join([*HOLE_SPECS.keys(), "none"])
    sim_block = (
        '   - For analog audio circuits, include `"sim"` using this exact schema (lists of objects for `supplies`, `loads`, and `checks`):\n'
        '     `{"supplies": [{"net": "V9_IN", "v": 9.0}], "input": {"net": "IN", "ac": 1.0, "src_r": 1000}, "loads": [{"net": "OUT", "r": 100000}], '
        '"checks": [{"dc": "VREF", "min": 4.2, "max": 4.8}, {"ac_db": "OUT", "f_low": 20, "f_high": 20000, "min_db": -2.0, "max_db": 2.0}]}` '
        '(add `{"tran_vpp": "OUT", "amp": 0.2, "freq": 1000, "min_vpp": 0.3, "max_vpp": 2.0}` for nonlinear/clipping stages).\n'
        if include_sim else ""
    )
    return (
        f"   - Valid types: {types_s}.\n"
        "   - Numeric fields (`v`, `positions`, `rows`, `min`/`max`, `amp`, `freq`, `max_width_mm`/`max_height_mm`) MUST be bare JSON numbers (e.g. `\"v\": 25`), NEVER strings with units like `\"25V\"`.\n"
        f"   - Semantic pin names ({pin_rules}). ALWAYS use `A`/`K` for diode and led (NEVER numeric `1`/`2`). ALWAYS use `+`/`-` for cap_elec (NEVER numeric `1`/`2`).\n"
        "   - Use exact datasheet numeric pin numbers for all ICs, LDOs, DACs, and optocouplers (e.g. dual op-amp 1..8: 1=OUTA, 2=INA-, 3=INA+, 4=V-, 5=INB+, 6=INB-, 7=OUTB, 8=V+; LM1117 SOT-223: 1=GND/ADJ, 2=OUT, 3=IN; 78xx: 1=IN, 2=GND, 3=OUT; 79xx: 1=GND, 2=IN, 3=OUT). NEVER use IN/OUT/GND on LDOs.\n"
        '   - For API 500-series modules, use type `"card_edge_500"` with pins `"1"`..`"15"` (VPR Alliance: 1=CHASSIS_GND, 2=OUT+, 4=OUT-, 5=AUDIO_GND, 8=IN-, 10=IN+, 12=+16V, 13=PWR_GND, 14=-16V, 15=+48V).\n'
        "   - For Daisy Seed (2x 1x20) or Teensy 4.1 (2x 1x24) carrier headers, use two 1-row 2.54mm THT headers (`pcb.py` locks them as a 15.24mm carrier pair).\n"
        f'   - Optional `"board"`: `{{"holes": "{holes_s}", "edges": {{"top": [...], "bottom": [...]}}}}` (omit `width_mm`/`height_mm`; if `docs/PRODUCT_TRUTH.md` mandates an enclosure or max size, set `"max_width_mm"` and `"max_height_mm"` as the envelope ceiling, e.g. 1590B: 52x95mm, 1590BB: 85x110mm, API 500: 114x150mm, so `pcb.py` solves the compact size inside it).\n'
        f"{sim_block}"
    )


def select_pcb(project_dir: pathlib.Path) -> pathlib.Path:
    board_dir = project_dir / "board"
    slug = board_slug(project_dir)
    preferred = board_dir / f"{slug}.kicad_pcb"
    if preferred.is_file():
        return preferred
    pcbs = sorted(board_dir.glob("*.kicad_pcb"))
    if len(pcbs) == 1:
        return pcbs[0]
    if not pcbs:
        raise FileNotFoundError(f"no .kicad_pcb found in {board_dir}")
    raise RuntimeError(f"ambiguous .kicad_pcb files in {board_dir}: {[p.name for p in pcbs]}")


def is_virtual_part(part: dict) -> bool:
    return (
        str(part.get("supplier") or "").lower() in ("module", "pcb_feature")
        or str(part.get("assembly") or "").lower() in ("module", "pcb_feature")
    )


def is_valid_pdf(path: pathlib.Path | None) -> bool:
    if not path or not path.is_file():
        return False
    try:
        with path.open("rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def resolve_datasheet_path(project_dir: pathlib.Path, ds_name: str | None) -> pathlib.Path | None:
    raw = str(ds_name or "").strip()
    if not raw:
        return None
    name = pathlib.PurePosixPath(raw.replace("\\", "/")).name
    if name in ("", ".", ".."):
        return None
    return project_dir / "datasheets" / name


def is_buildable(part: dict, project_dir: pathlib.Path | None = None, part_type: str | None = None) -> tuple[bool, str]:
    """Single source of truth for whether a sourced part can be built onto a PCB."""
    sup = str(part.get("supplier") or "").lower()
    if sup == "module":
        return True, "module"
    if sup == "pcb_feature" and part.get("footprint") and part.get("pin_map"):
        return True, "pcb_feature"
    if herr := part.get("hydration_error"):
        return False, str(herr)
    if part.get("footprint") and part.get("pin_map"):
        return True, "hydrated"
    ds_name = str(part.get("datasheet") or "").strip()
    if ds_name:
        if project_dir is None:
            return True, "custom_pdf"
        ds_path = resolve_datasheet_path(project_dir, ds_name)
        if is_valid_pdf(ds_path):
            return True, "custom_pdf"
    if part_type and PART_TYPES.get(part_type.lower(), {}).get("allow_custom_pdf") and part.get("mpn") and part.get("manufacturer"):
        return True, "custom_fetch"
    return False, "missing stock footprint and no local datasheet PDF"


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
    moved_old = False
    if target_dir.exists():
        target_dir.rename(old_dir)
        moved_old = True
    try:
        stage_dir.rename(target_dir)
    except Exception:
        if moved_old and old_dir.exists() and not target_dir.exists():
            old_dir.rename(target_dir)
        raise
    if moved_old and old_dir.exists():
        shutil.rmtree(old_dir, ignore_errors=True)


def eval_drc_dict(drc: dict, *, allow_unconnected: bool = False) -> dict:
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


_eval_drc_dict = eval_drc_dict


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
    dvar = ["-D", f"KICAD10_3DMODEL_DIR={m_dir}", "-D", f"KICAD11_3DMODEL_DIR={m_dir}"] if m_dir else []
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


def extract_ast_pads(ast: list) -> set[str]:
    """Extract all non-empty electrical pad numbers from a parsed footprint S-expr AST (skipping NPTH)."""
    pads: set[str] = set()
    def _walk(node: list) -> None:
        for c in node:
            if isinstance(c, list) and c:
                if c[0] == "pad" and len(c) >= 2 and isinstance(c[1], str):
                    if len(c) >= 3 and c[2] == "np_thru_hole":
                        continue
                    num = _unquote(c[1])
                    if num:
                        pads.add(num)
                else:
                    _walk(c)
    _walk(ast)
    return pads


def validate_pin_map(
    pin_map: object,
    fp_pads: set[str],
    expected_pins: list[str] | set[str] | None = None,
    *,
    label: str = "",
) -> dict[str, str]:
    """Single source of truth for 1-to-1 circuit-pin -> electrical-pad binding."""
    pfx = f"{label}: " if label else ""
    if not isinstance(pin_map, dict) or not pin_map:
        raise ValueError(f"{pfx}pin_map must be a non-empty dict")
    norm: dict[str, str] = {str(k): str(v) for k, v in pin_map.items()}
    missing_targets = [f"{k}->{v}" for k, v in norm.items() if not v or v not in fp_pads]
    if missing_targets:
        raise ValueError(f"{pfx}pin_map targets not in electrical pads: {missing_targets}")
    by_pad: dict[str, list[str]] = {}
    for k, v in norm.items():
        by_pad.setdefault(v, []).append(k)
    dups = {pad: ks for pad, ks in by_pad.items() if len(ks) > 1}
    if dups:
        raise ValueError(f"{pfx}pin_map maps multiple pins to the same pad: {dups}")
    if expected_pins:
        unmapped = [str(p) for p in expected_pins if str(p) not in norm]
        if unmapped:
            raise ValueError(f"{pfx}pin_map missing circuit pins: {unmapped}")
    return norm


def parse_ldo_spec(text: str) -> tuple[float, bool] | None:
    """Parse linear regulator output voltage & fixed-vs-ADJ flag -> (signed_vout, is_fixed) or None."""
    u = str(text or "").upper()
    if not u:
        return None
    if re.search(r"(?<![A-Z0-9])ADJ(?:USTABLE)?(?![A-Z0-9])", u):
        return (0.0, False)
    m78 = re.search(r"(?<![A-Z0-9])(?:L?M?C?|UA|MC|KA|NJ?M)?(78|79)[LM]?(\d{2})(?![0-9])", u)
    if m78:
        v = float(int(m78.group(2)))
        if 3.0 <= v <= 24.0:
            return (-v if m78.group(1) == "79" else v, True)
    m_suf = re.search(r"(?:1117|MCP1700|AP2112|LP2950|LP2985|XC6206|MIC5205)[A-Z0-9]*?[-_V](1\.2|1\.5|1\.8|2\.5|2\.8|3\.0|3\.3|5\.0|5|12|15|18|25|28|30|33|50)(?:[A-Z]|$)", u)
    if m_suf:
        tok = m_suf.group(1)
        code_v = {"18": 1.8, "25": 2.5, "28": 2.8, "30": 3.0, "33": 3.3, "50": 5.0}
        return (code_v[tok] if tok in code_v else float(tok), True)
    m_v = re.search(r"(?<![0-9.])(1\.2|1\.5|1\.8|2\.5|2\.8|3\.0|3\.3|5\.0|5|9\.0|9|12|15)\s*V\b", u)
    if m_v:
        return (float(m_v.group(1)), True)
    m_d = re.search(r"[-_ ](1\.2|1\.5|1\.8|2\.5|2\.8|3\.0|3\.3|5\.0)(?:[^0-9.]|$)", u)
    if m_d:
        return (float(m_d.group(1)), True)
    return None


class KiCadIndex:
    def __init__(self, fp_dir: pathlib.Path | None = None, model_dir: pathlib.Path | None = None):
        self.fp_dir = fp_dir
        self.model_dir = model_dir
        self.fps: dict[str, pathlib.Path] = {}
        self.by_lib: dict[str, list[str]] = {}
        self.steps: dict[str, pathlib.Path] = {}
        self._pads: dict[str, set[str]] = {}
        self._models: dict[str, str | None] = {}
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
        pads: set[str] = set()
        if txt.strip():
            try:
                pads = extract_ast_pads(parse_sexp(f"(root {txt})"))
            except ValueError:
                pads = set(re.findall(r'\(pad\s+"([^"]+)"', txt))
        with _LOCK:
            self._pads[fp_ref] = pads
        return pads

    def resolve_model(self, fp_ref: str) -> str | None:
        with _LOCK:
            if fp_ref in self._models:
                return self._models[fp_ref]
        res: str | None = None
        if step := self.steps.get(fp_ref):
            res = f"${{KICAD10_3DMODEL_DIR}}/{step.parent.name}/{step.name}"
        elif self.model_dir and (fp_path := self.fps.get(fp_ref)):
            txt = fp_path.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'\(model\s+"([^"]+)"', txt):
                rel = re.sub(r"^\$\{KICAD\d*_3DMODEL_DIR\}/", "", m.group(1).replace("\\", "/")).lstrip("/")
                cand = self.model_dir / rel
                if cand.is_file():
                    res = f"${{KICAD10_3DMODEL_DIR}}/{rel}"
                    break
                if cand.suffix.lower() == ".wrl" and cand.with_suffix(".step").is_file():
                    rel_step = str(pathlib.PurePosixPath(rel).with_suffix(".step"))
                    res = f"${{KICAD10_3DMODEL_DIR}}/{rel_step}"
                    break
        with _LOCK:
            self._models[fp_ref] = res
        return res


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
    aliases = _PIN_ALIASES.get(part_type.lower(), {})
    out = {}
    for pin in circuit_pins:
        if pin in fp_pads:
            out[pin] = pin
        elif (target := aliases.get(pin.lower())) and target in fp_pads:
            out[pin] = target
        else:
            return None
    try:
        return validate_pin_map(out, fp_pads, circuit_pins)
    except ValueError:
        return None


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
        if not d:
            dx_src = f"{params.get('Size / Dimension', '')} {desc} {part.get('mpn', '')}"
            for m_dx in re.finditer(r"(?<![0-9.xX\u00d7])(\d+(?:\.\d+)?)\s*(?:mm)?\s*[xX\u00d7]\s*(\d+(?:\.\d+)?)(?:\s*mm)?(?![0-9.xX\u00d7])", dx_src):
                cand_d = round(float(m_dx.group(1)), 1)
                if cand_d in _IEC_RADIAL_PITCH:
                    d = cand_d
                    break
        if d and not p:
            p = _IEC_RADIAL_PITCH.get(round(d, 1))
        if d and p:
            ref = f"Capacitor_THT:CP_Radial_D{d:.1f}mm_P{p:.2f}mm"
            if ref in idx.fps:
                return ref
    if asm == "tht" and t == "cap_film":
        m = re.search(r"(\d+(?:\.\d+)?)mm\s*x\s*(\d+(?:\.\d+)?)mm", str(params.get("Size / Dimension") or ""))
        p = _mm_val(str(params.get("Lead Spacing") or ""))
        if not p:
            if pm := re.search(r"(?:LS[\s=:]?|lead\s*spacing\s*)(\d+(?:\.\d+)?)\s*mm", desc, re.I):
                p = float(pm.group(1))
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
        elif p:
            best = []
            for name in idx.by_lib.get("Capacitor_THT", ()):
                fm = re.match(r"^C_Rect_L(\d+(?:\.\d+)?)mm_W(\d+(?:\.\d+)?)mm_P(\d+(?:\.\d+)?)mm", name)
                if fm:
                    fl, fw, fp_ = float(fm.group(1)), float(fm.group(2)), float(fm.group(3))
                    if abs(fp_ - p) <= 0.25:
                        ref = f"Capacitor_THT:{name}"
                        std_pref = abs(fl - (p + 2.2)) + abs(fw - 3.5)
                        best.append((ref in idx.steps, -std_pref, -fl, ref))
            if best:
                return max(best)[3]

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

    # 5b. Verified stock potentiometer orientation mapping (Bourns PTV09A, Alpha RD901F)
    mpn = str(part.get("mpn") or "").strip()
    mpn_u = mpn.upper()
    if m_ptv := re.match(r"^PTV09A-([1-8])", mpn_u):
        ref = "Potentiometer_THT:Potentiometer_Bourns_PTV09A-1_Single_Vertical" if m_ptv.group(1) in "1456" else "Potentiometer_THT:Potentiometer_Bourns_PTV09A-2_Single_Horizontal"
        return ref if ref in idx.fps else None
    if mpn_u.startswith("RD901F-"):
        if mpn_u.startswith("RD901F-40"):
            ref = "Potentiometer_THT:Potentiometer_Alpha_RD901F-40-00D_Single_Vertical"
            return ref if ref in idx.fps else None
        return None

    # 6. Stock electromechanical libraries (exact MPN token first, then clean series prefix)
    tokens = [mpn] if len(mpn) >= 5 else []
    base = mpn.split("-", 1)[0]
    if len(base) >= 6 and base != mpn:
        tokens.append(base)
    if mpn.upper().startswith("PEC11R"):
        tokens.append("EC11E")
    for tok in tokens:
        pat = re.compile(rf"(?:^|_){re.escape(tok)}(?:_|$|-)", re.IGNORECASE)
        mapped_hits, unmapped_hits = [], []
        for lib in _ELECTROMECH_LIBS:
            for name in idx.by_lib.get(lib, ()):
                if pat.search(name):
                    ref = f"{lib}:{name}"
                    clean_var = not any(x in name for x in ("CircularHoles", "HandSoldering"))
                    entry = (ref in idx.steps, clean_var, -len(name), ref)
                    if pins and build_pin_map(t, pins, idx.read_pads(ref)) is None:
                        unmapped_hits.append(entry)
                    else:
                        mapped_hits.append(entry)
        if mapped_hits:
            return max(mapped_hits)[3]
        if unmapped_hits:
            return max(unmapped_hits)[3]
    return None


def hydrate_part(part: dict, cspec: dict | None = None, idx: KiCadIndex | None = None) -> dict:
    idx = idx or index()
    fp_ref = find_footprint(part, cspec, idx)
    if not fp_ref:
        return {"footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "tier": 0}
    t = str((cspec or {}).get("type") or "").lower()
    pins = list(((cspec or {}).get("pins") or {}).keys())
    fp_pads = idx.read_pads(fp_ref)
    pm = build_pin_map(t, pins, fp_pads) if pins else None
    if pins and pm is None:
        aliases = sorted(_PIN_ALIASES.get(t, {}).keys())
        hint = f"aliases {aliases}" if aliases else "numeric pad numbers"
        return {
            "footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "tier": 0,
            "matched_fp": fp_ref,
            "hydration_error": f"pins {pins} do not match stock {fp_ref} pads {sorted(fp_pads)} (expected {hint})",
        }
    step_ref = idx.resolve_model(fp_ref)
    return {
        "footprint": fp_ref,
        "model_3d": step_ref,
        "pin_map": pm,
        "hydration": "stock_full" if step_ref else "stock_fp",
        "tier": 3 if step_ref else 2,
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
        if is_virtual_part(info):
            continue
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
        if h.get("hydration_error"):
            info["hydration_error"] = h["hydration_error"]
        else:
            info.pop("hydration_error", None)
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
