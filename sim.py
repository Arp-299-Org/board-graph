#!/usr/bin/env python3
"""Netlist sanity + optional ngspice DC/AC sim + parallel part sourcing from circuit.json."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import pathlib
import re
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib
import parts as parts_mod

PORT_TYPES = frozenset(t for t, m in kicad_lib.PART_TYPES.items() if m.get("port"))
_VALUE_TYPES = frozenset(t for t, m in kicad_lib.PART_TYPES.items() if m.get("needs_value"))
_TWO_PIN_TYPES = frozenset(t for t, m in kicad_lib.PART_TYPES.items() if m.get("two_pin"))


def _spice_val(val: str) -> str:
    s = str(val).strip().replace("\u00b5", "u").replace("\u03bc", "u").replace("\u03a9", "")
    s = re.sub(r"(?i)ohms?$", "", s).replace(" ", "")
    if m := re.match(r"^(\d+)([rRkKmMuUnNpP])(\d+)$", s):
        u = m.group(2)
        unit = "" if u.lower() == "r" else ("meg" if u == "M" else u.lower())
        return f"{m.group(1)}.{m.group(3)}{unit}"
    s = re.sub(r"(?i)f$", "", s)
    s = re.sub(r"([0-9.])M$", r"\1meg", s)
    return re.sub(r"([0-9.])[rR]$", r"\1", s)


def _node_mapper() -> tuple[dict[str, str], set[str]]:
    return {}, {"0"}


def _node_of(net: str, mapping: dict[str, str], used: set[str], primary_gnd: str | None = None) -> str:
    if primary_gnd is None:
        if kicad_lib.is_gnd(net):
            return "0"
    elif net == primary_gnd or str(net).strip() == "0":
        return "0"
    if net in mapping:
        return mapping[net]
    base = "n_" + re.sub(r"[^a-zA-Z0-9_]", "_", net.replace("+", "p").replace("-", "m")).lower()
    cand = base
    n = 2
    while cand in used:
        cand = f"{base}_{n}"
        n += 1
    mapping[net] = cand
    used.add(cand)
    return cand


def _pin(pins_ci: dict[str, str], *names: str) -> str | None:
    for nm in names:
        if (v := pins_ci.get(nm.lower())) is not None:
            return v
    return None


def _ldo_vout(part: str) -> float:
    s = str(part or "")
    if m := re.search(r"7[89]L?(05|09|12|15)\b", s, re.I):
        return float(int(m.group(1)))
    if re.search(r"3[._-]?3|3v3|33\b", s, re.I):
        return 3.3
    if re.search(r"(?:\b|[^0-9])15(?:v|\b)", s, re.I):
        return 15.0
    if re.search(r"(?:\b|[^0-9])12(?:v|\b)", s, re.I):
        return 12.0
    if re.search(r"(?:\b|[^0-9])9(?:v|\b)", s, re.I):
        return 9.0
    return 5.0


def check_netlist(circuit: dict) -> list[str]:
    pts = circuit.get("parts") or {}
    if not pts:
        return ["circuit.json has no parts"]
    errs, net_pins = [], {}
    for ref, spec in pts.items():
        t = str(spec.get("type") or "").lower()
        pins = spec.get("pins")
        if not t or not isinstance(pins, dict) or not pins:
            errs.append(f"{ref}: missing type or pins")
            continue
        if t not in kicad_lib.PART_TYPES:
            errs.append(f"{ref}: unknown part type {t!r}")
            continue
        if t in ("diode", "led") and any(str(k).strip() in ("1", "2") for k in pins):
            errs.append(f"{ref}: {t} must use semantic pins A/K, never numeric 1/2 (KiCad vs SPICE polarity mismatch)")
        if t == "cap_elec" and any(str(k).strip() in ("1", "2") for k in pins):
            errs.append(f"{ref}: cap_elec must use semantic pins +/- (or pos/neg), never numeric 1/2")
        if t in _VALUE_TYPES and not spec.get("value"):
            errs.append(f"{ref}: missing value for {t}")
        if t in _TWO_PIN_TYPES and len(pins) < 2:
            errs.append(f"{ref}: {t} requires at least 2 pins")
        for pin, net in pins.items():
            ns = str(net).strip()
            if not ns:
                errs.append(f"{ref}.{pin}: empty net name")
                continue
            net_pins.setdefault(ns, []).append((ref, t))
    sim = circuit.get("sim") or {}
    if sim and not any(kicad_lib.is_gnd(n) for n in net_pins):
        errs.append("no GND net in circuit.json")
    sim_nets = {str(s["net"]) for s in (sim.get("supplies") or []) if "net" in s} | {str(l["net"]) for l in (sim.get("loads") or []) if "net" in l}
    if (sim.get("input") or {}).get("net"):
        sim_nets.add(str(sim["input"]["net"]))
    for net, conns in net_pins.items():
        if len(conns) == 1 and not net.upper().startswith("NC") and net not in sim_nets and conns[0][1] not in PORT_TYPES:
            errs.append(f"floating single-pin net {net!r} on {conns[0][0]}")
    for chk in sim.get("checks") or []:
        cnet = str(chk.get("dc") or chk.get("ac_db") or "")
        if cnet and cnet not in net_pins:
            errs.append(f"sim check references unknown net {cnet!r}")
    gnd_names = sorted({n for n in net_pins if kicad_lib.is_gnd(n)})
    if len(gnd_names) > 1:
        gset = set(gnd_names)
        adj: dict[str, set[str]] = {g: set() for g in gnd_names}
        for spec in pts.values():
            if str(spec.get("type") or "").lower() in ("resistor", "ferrite"):
                gn = [str(v).strip() for v in (spec.get("pins") or {}).values() if str(v).strip() in gset]
                for a in gn:
                    for b in gn:
                        if a != b:
                            adj[a].add(b)
        seen = {gnd_names[0]}
        q = [gnd_names[0]]
        while q:
            cur = q.pop()
            for nxt in adj[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
        if len(seen) < len(gnd_names):
            errs.append(f"split ground nets {gnd_names} have no bridging resistor/ferrite tie")
    return errs


def compile_spice(circuit: dict) -> str:
    sim = circuit.get("sim") or {}
    gnd_names = sorted({
        str(v).strip()
        for spec in (circuit.get("parts") or {}).values()
        for v in (spec.get("pins") or {}).values()
        if kicad_lib.is_gnd(str(v).strip())
    })
    primary_gnd = ("GND" if "GND" in gnd_names else gnd_names[0]) if len(gnd_names) > 1 else None
    nmap, used = _node_mapper()
    nd = lambda net: _node_of(str(net), nmap, used, primary_gnd=primary_gnd)

    lines = [
        "* Auto-generated from circuit.json",
        ".model D1N4148 D(IS=2.52n RS=0.568 N=1.752)",
        ".model DSCH D(IS=1u RS=0.2 N=1.05)",
        ".model DLED D(IS=1e-18 N=2.0 RS=5)",
        ".subckt OPAMP inp inm vp vm out",
        "Rin inp inm 10meg",
        "E1 mid 0 inp inm 100k",
        "R1 mid int 1k",
        "C1 int 0 15.9n",
        "Bclamp out0 0 V=min(v(vp)-0.2,max(v(vm)+0.2,v(int)))",
        "Rout out0 out 50",
        ".ends",
        ".subckt OPAMP_STD inp inm vp vm out",
        "Rin inp inm 10meg",
        "E1 mid 0 inp inm 100k",
        "R1 mid int 1k",
        "C1 int 0 15.9n",
        "Bclamp out0 0 V=min(v(vp)-1.5,max(v(vm)+1.5,v(int)))",
        "Rout out0 out 50",
        ".ends",
    ]
    cap_elec_nodes: list[tuple[str, str, str]] = []
    for ref, spec in (circuit.get("parts") or {}).items():
        t = str(spec["type"]).lower()
        pins_ci = {str(k).lower(): nd(str(v)) for k, v in spec["pins"].items()}
        vals = list(pins_ci.values())
        if t == "resistor" and len(vals) >= 2:
            lines.append(f"R_{ref} {vals[0]} {vals[1]} {_spice_val(spec['value'])}")
        elif t == "cap_elec" and len(vals) >= 2:
            pos, neg = _pin(pins_ci, "+", "pos"), _pin(pins_ci, "-", "neg")
            if pos and neg:
                lines.append(f"C_{ref} {pos} {neg} {_spice_val(spec['value'])}")
                cap_elec_nodes.append((ref, pos, neg))
            else:
                lines.append(f"C_{ref} {vals[0]} {vals[1]} {_spice_val(spec['value'])}")
        elif t in ("cap_cer", "cap_film") and len(vals) >= 2:
            lines.append(f"C_{ref} {vals[0]} {vals[1]} {_spice_val(spec['value'])}")
        elif t == "ferrite" and len(vals) >= 2:
            lines.append(f"R_{ref} {vals[0]} {vals[1]} 1")
        elif t == "pot" and len(vals) >= 2:
            cw = _pin(pins_ci, "cw", "3")
            wip = _pin(pins_ci, "wiper", "2")
            ccw = _pin(pins_ci, "ccw", "1")
            half = f"({_spice_val(spec['value'])}/2)"
            if cw and wip and ccw:
                lines += [f"R_{ref}_A {cw} {wip} {{{half}}}", f"R_{ref}_B {wip} {ccw} {{{half}}}"]
            elif wip and (cw or ccw):
                lines.append(f"R_{ref} {wip} {cw or ccw} {{{half}}}")
        elif t == "diode" and len(vals) >= 2:
            a, k = _pin(pins_ci, "a", "anode"), _pin(pins_ci, "k", "cathode")
            if a and k:
                mdl = "DSCH" if any(x in str(spec.get("part") or "").upper() for x in ("SS", "5819", "B140")) else "D1N4148"
                lines.append(f"D_{ref} {a} {k} {mdl}")
        elif t == "led" and len(vals) >= 2:
            a, k = _pin(pins_ci, "a", "anode"), _pin(pins_ci, "k", "cathode")
            if a and k:
                lines.append(f"D_{ref} {a} {k} DLED")
        elif t == "opamp":
            sub_mdl = "OPAMP_STD" if re.search(r"TL07|NE553|LM358|JRC4558|NJM4558", str(spec.get("part") or ""), re.I) else "OPAMP"
            if "11" in pins_ci and "14" in pins_ci:
                vp, vm = pins_ci.get("4", "0"), pins_ci.get("11", "0")
                chans = (("A", "3", "2", "1"), ("B", "5", "6", "7"), ("C", "10", "9", "8"), ("D", "12", "13", "14"))
            elif "6" in pins_ci and "7" in pins_ci and "5" not in pins_ci:
                vp, vm = pins_ci.get("7", "0"), pins_ci.get("4", "0")
                chans = (("A", "3", "2", "6"),)
            else:
                vp, vm = pins_ci.get("8", "0"), pins_ci.get("4", "0")
                chans = (("A", "3", "2", "1"), ("B", "5", "6", "7"))
            for ch, ip, im, outp in chans:
                if ip in pins_ci and im in pins_ci and outp in pins_ci:
                    lines.append(f"X_{ref}{ch} {pins_ci[ip]} {pins_ci[im]} {vp} {vm} {pins_ci[outp]} {sub_mdl}")
        elif t == "ldo":
            part_u = str(spec.get("part") or "").upper()
            inp = _pin(pins_ci, "in", "vin")
            outp = _pin(pins_ci, "out", "vout")
            if not (inp and outp):
                if "1117" in part_u:
                    inp, outp = inp or pins_ci.get("3"), outp or pins_ci.get("2")
                elif re.search(r"79\d\d|79L", part_u):
                    inp, outp = inp or pins_ci.get("2"), outp or pins_ci.get("3")
                elif "5" in pins_ci:
                    inp, outp = inp or pins_ci.get("1"), outp or pins_ci.get("5")
                else:
                    inp, outp = inp or pins_ci.get("1"), outp or pins_ci.get("3")
            if inp and outp and inp != outp:
                vout = _ldo_vout(part_u)
                lines.append(f"B_{ref} {outp} 0 V=v({inp})>{vout + 0.5:.2f}?{vout:.2f}:max(0,v({inp})-0.5)")

    for i, sup in enumerate(sim.get("supplies") or []):
        lines.append(f"V_SUP{i} {nd(sup['net'])} 0 DC {sup['v']}")
    ac_mag = 1.0
    if inp := sim.get("input"):
        ac_mag = float(inp.get("ac", 1.0))
        lines.append(f"V_IN n_src_in 0 DC 0 AC {ac_mag}")
        lines.append(f"R_IN n_src_in {nd(inp['net'])} {inp.get('src_r', 1000)}")
    for i, ld in enumerate(sim.get("loads") or []):
        lines.append(f"R_LD{i} {nd(ld['net'])} 0 {ld.get('r', 100000)}")

    lines += [".control", "set noaskquit", "op"]
    for ref, pos, neg in cap_elec_nodes:
        pe = "0" if pos == "0" else f"$&v({pos})"
        ne = "0" if neg == "0" else f"$&v({neg})"
        lines.append(f"echo CAP_POL {ref} {pe} {ne}")
    for chk in sim.get("checks") or []:
        if "dc" in chk:
            lines.append(f"echo DC_MEAS {chk['dc']} $&v({nd(chk['dc'])})")
    ac_checks = [c for c in (sim.get("checks") or []) if "ac_db" in c]
    if ac_checks:
        f_min = min(float(c.get("f_low", 20)) for c in ac_checks)
        f_max = max(float(c.get("f_high", 20000)) for c in ac_checks)
        lines.append(f"ac dec 10 {f_min:g} {f_max:g}")
        for i, chk in enumerate(ac_checks):
            n_ac = nd(chk["ac_db"])
            lines += [
                f"let g_{i} = db(v({n_ac})/{ac_mag:g})",
                f"meas ac vmin_{i} min g_{i} from={chk.get('f_low', 20)} to={chk.get('f_high', 20000)}",
                f"meas ac vmax_{i} max g_{i} from={chk.get('f_low', 20)} to={chk.get('f_high', 20000)}",
                f"echo AC_MEAS {chk['ac_db']} $&vmin_{i} $&vmax_{i}",
            ]
    lines += ["quit", ".endc", ".end"]
    return "\n".join(lines) + "\n"


def run_sim(project_dir: pathlib.Path, *, enabled: bool = True) -> tuple[bool, str, float]:
    t0 = time.monotonic()
    cj = project_dir / "circuit.json"
    if not cj.is_file():
        return False, "missing circuit.json", round(time.monotonic() - t0, 2)
    circuit = json.loads(cj.read_text(encoding="utf-8"))
    cj_sha = kicad_lib.file_sha256(cj)
    errs = check_netlist(circuit)
    if errs:
        return False, "; ".join(errs), round(time.monotonic() - t0, 2)
    sim = circuit.get("sim")
    if not enabled or not sim or not sim.get("checks"):
        dt = round(time.monotonic() - t0, 2)
        (project_dir / "sim_report.json").write_text(json.dumps({"ok": True, "skipped": True, "det_sim_sec": dt, "circuit_sha256": cj_sha}, indent=2) + "\n", encoding="utf-8")
        return True, "netlist ok (sim skipped)", dt
    cir = project_dir / "sim.cir"
    cir.write_text(compile_spice(circuit), encoding="utf-8")
    try:
        proc = subprocess.run(["ngspice", "-b", str(cir)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return False, f"ngspice error: {exc}", round(time.monotonic() - t0, 2)
    out = proc.stdout + "\n" + proc.stderr
    dc_vals = {m.group(1): float(m.group(2)) for m in re.finditer(r"DC_MEAS\s+(\S+)\s+([-+0-9.eE]+)", out)}
    ac_vals = {m.group(1): (float(m.group(2)), float(m.group(3))) for m in re.finditer(r"AC_MEAS\s+(\S+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)", out)}
    cap_pol = {m.group(1): (float(m.group(2)), float(m.group(3))) for m in re.finditer(r"CAP_POL\s+(\S+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)", out)}
    fails, notes = [], []
    if proc.returncode != 0 or re.search(r"(?m)^Error:", out):
        err_lines = [ln.strip() for ln in out.splitlines() if ln.strip().startswith(("Error:", "ERROR:"))]
        fails.append(f"ngspice exited {proc.returncode}: {'; '.join(err_lines[:2]) or out[-150:].strip()}")
    cparts = circuit.get("parts") or {}
    for ref, (vp, vn) in cap_pol.items():
        if vp - vn < -0.15:
            fails.append(f"CAP {ref} reverse-biased: V(+)={vp:.2f}V < V(-)={vn:.2f}V")
        rated = cparts.get(ref, {}).get("v")
        if rated is not None:
            try:
                rv = float(rated)
                if rv > 0 and abs(vp - vn) > 0.85 * rv:
                    fails.append(f"CAP {ref} exceeds 85% voltage derating: {abs(vp - vn):.2f}V > {0.85 * rv:.1f}V ({rv:g}V rated)")
            except (TypeError, ValueError):
                pass
    for chk in sim["checks"]:
        if "dc" in chk:
            net = chk["dc"]
            if net not in dc_vals:
                fails.append(f"DC {net}: ngspice produced no reading")
            else:
                v = dc_vals[net]
                notes.append(f"DC {net}={v:.2f}V")
                if v < float(chk["min"]) or v > float(chk["max"]):
                    fails.append(f"DC {net}={v:.2f}V outside [{chk['min']}, {chk['max']}]V")
        elif "ac_db" in chk:
            net = chk["ac_db"]
            if net not in ac_vals:
                fails.append(f"AC {net}: ngspice produced no reading")
            else:
                lo, hi = ac_vals[net]
                notes.append(f"AC {net}=[{lo:.1f}, {hi:.1f}]dB")
                if lo < float(chk["min_db"]) or hi > float(chk["max_db"]):
                    fails.append(f"AC {net} [{lo:.1f}, {hi:.1f}]dB outside [{chk['min_db']}, {chk['max_db']}]dB")
    dt = round(time.monotonic() - t0, 2)
    rep = {"ok": not fails, "det_sim_sec": dt, "dc": dc_vals, "ac_db": ac_vals, "cap_pol": cap_pol, "fails": fails, "circuit_sha256": cj_sha}
    (project_dir / "sim_report.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    return (False, "; ".join(fails), dt) if fails else (True, "sim ok: " + ", ".join(notes), dt)


_OPAMP_LIMITS: tuple[tuple[str, float, float], ...] = (
    ("TL07", 7.0, 36.0), ("NE553", 10.0, 44.0), ("OPA2134", 5.0, 36.0), ("OPA134", 5.0, 36.0),
    ("OPA1656", 4.5, 36.0), ("OPA1612", 4.5, 36.0), ("LM4562", 5.0, 34.0), ("LM358", 3.0, 32.0), ("MCP600", 1.8, 6.0),
)
_LDO_LIMITS: tuple[tuple[str, float, float], ...] = (
    ("1117", 15.0, 1.2), ("78", 35.0, 2.0), ("79", 35.0, 2.0), ("MCP1700", 6.0, 0.25), ("AP2112", 6.0, 0.4),
)


def check_electrical_ratings(project_dir: pathlib.Path) -> list[str]:
    """Deterministic active-IC supply span, dropout, and DigiKey structured parameter checks."""
    cj = project_dir / "circuit.json"
    if not cj.is_file():
        return []
    circuit = json.loads(cj.read_text(encoding="utf-8"))
    pj = project_dir / "parts.json"
    ref_to_part: dict[str, dict] = {}
    if pj.is_file():
        for info in (json.loads(pj.read_text(encoding="utf-8")).get("parts") or {}).values():
            for r in info.get("refs") or []:
                ref_to_part[r] = info
    sr_p = project_dir / "sim_report.json"
    dc_map: dict[str, float] = {}
    for sup in ((circuit.get("sim") or {}).get("supplies") or []):
        if "net" in sup and "v" in sup:
            dc_map[str(sup["net"])] = float(sup["v"])
    if sr_p.is_file():
        for k, v in (json.loads(sr_p.read_text(encoding="utf-8")).get("dc") or {}).items():
            dc_map[str(k)] = float(v)

    def _net_v(net: str | None) -> float | None:
        if not net:
            return None
        if kicad_lib.is_gnd(net):
            return 0.0
        return dc_map.get(net)

    errs: list[str] = []
    for ref, spec in (circuit.get("parts") or {}).items():
        t = str(spec.get("type") or "").lower()
        pins_ci = {str(k).lower(): str(v) for k, v in (spec.get("pins") or {}).items()}
        pinfo = ref_to_part.get(ref) or {}
        params = pinfo.get("parameters") or {}
        ident = f"{spec.get('part', '')} {pinfo.get('mpn', '')}".upper()

        if t == "opamp":
            if "11" in pins_ci and "14" in pins_ci:
                vp_n, vm_n = pins_ci.get("4"), pins_ci.get("11")
            elif "6" in pins_ci and "7" in pins_ci and "5" not in pins_ci:
                vp_n, vm_n = pins_ci.get("7"), pins_ci.get("4")
            else:
                vp_n, vm_n = pins_ci.get("8"), pins_ci.get("4")
            vp, vm = _net_v(vp_n), _net_v(vm_n)
            if vp is not None and vm is not None:
                span = vp - vm
                for pfx, lo_v, hi_v in _OPAMP_LIMITS:
                    if pfx in ident:
                        if span > hi_v + 0.1:
                            errs.append(f"{ref} ({spec.get('part') or pinfo.get('mpn')}): supply span {span:.1f}V exceeds max {hi_v:.1f}V")
                        if span < lo_v - 0.1:
                            errs.append(f"{ref} ({spec.get('part') or pinfo.get('mpn')}): supply span {span:.1f}V below min {lo_v:.1f}V")
                        break
                sup_txt = str(params.get("Voltage - Supply Span (Max)") or params.get("Voltage - Supply, Single/Dual (±)") or "")
                if sup_txt:
                    vs = [float(m.group(1)) for m in re.finditer(r"(\d+(?:\.\d+)?)\s*V", sup_txt, re.I)]
                    if vs:
                        max_sup = max(vs) * (2.0 if "±" in sup_txt and max(vs) <= 24.0 else 1.0)
                        if span > max_sup + 0.1:
                            errs.append(f"{ref} ({pinfo.get('mpn')}): supply span {span:.1f}V exceeds DigiKey max {max_sup:.1f}V ({sup_txt})")

        elif t == "ldo":
            want_p = str(spec.get("part") or "").upper()
            is_fixed = bool(re.search(r"[-_ ]?(1\.8|2\.5|3\.3|5\.0|5|9|12|15)(?:V|\b)", want_p)) and "ADJ" not in want_p
            vout = _ldo_vout(want_p)
            if is_fixed and "adjustable" in str(params.get("Output Configuration") or "").lower():
                errs.append(f"{ref} ({pinfo.get('mpn')}): DigiKey Output Configuration is Adjustable, expected fixed {want_p}")
            if is_fixed and (dk_vo := str(params.get("Voltage - Output (Min/Fixed)") or "")):
                if m := re.search(r"(\d+(?:\.\d+)?)\s*V", dk_vo, re.I):
                    got_v = float(m.group(1))
                    if abs(got_v - vout) / max(vout, 0.1) > 0.06:
                        errs.append(f"{ref} ({pinfo.get('mpn')}): DigiKey fixed output {got_v}V != expected {vout}V")
            in_net = _pin(pins_ci, "in", "vin")
            if not in_net:
                if "1117" in ident:
                    in_net = pins_ci.get("3")
                elif re.search(r"79\d\d|79L", ident):
                    in_net = pins_ci.get("2")
                else:
                    in_net = pins_ci.get("1")
            vin = _net_v(in_net)
            if vin is not None:
                vin_abs = abs(vin)
                for pfx, max_vin, dropout in _LDO_LIMITS:
                    if pfx in ident:
                        if vin_abs > max_vin + 0.1:
                            errs.append(f"{ref} ({spec.get('part') or pinfo.get('mpn')}): Vin {vin_abs:.1f}V exceeds max {max_vin:.1f}V")
                        if vin_abs < vout + dropout - 0.1:
                            errs.append(f"{ref} ({spec.get('part') or pinfo.get('mpn')}): Vin {vin_abs:.1f}V below Vout+dropout ({vout + dropout:.1f}V)")
                        break
                if dk_vin := str(params.get("Voltage - Input (Max)") or ""):
                    if m := re.search(r"(\d+(?:\.\d+)?)\s*V", dk_vin, re.I):
                        if vin_abs > float(m.group(1)) + 0.1:
                            errs.append(f"{ref} ({pinfo.get('mpn')}): Vin {vin_abs:.1f}V exceeds DigiKey max {m.group(1)}V")
    return errs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "build"):
        p = sub.add_parser(name)
        p.add_argument("project", type=pathlib.Path)
        p.add_argument("--no-sim", action="store_true")
        if name == "build":
            p.add_argument("--supplier", choices=("digikey", "mouser"), default=None)
    args = ap.parse_args(argv)
    if args.cmd == "check":
        ok, msg, dt = run_sim(args.project, enabled=not args.no_sim)
        print(f"{msg} (det_sim={dt:.2f}s)")
        return 0 if ok else 1

    # Fail fast on netlist errors BEFORE burning supplier API quota
    cj = args.project / "circuit.json"
    if not cj.is_file():
        print("SIM: FAIL - missing circuit.json", file=sys.stderr)
        return 1
    if net_errs := check_netlist(json.loads(cj.read_text(encoding="utf-8"))):
        print(f"SIM: FAIL - {'; '.join(net_errs)}", file=sys.stderr)
        return 1

    kicad_lib.load_dotenv()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_sim = pool.submit(run_sim, args.project, enabled=not args.no_sim)
        f_pts = pool.submit(parts_mod.resolve_circuit, args.project, supplier=args.supplier)
        sim_ok, sim_msg, sim_dt = f_sim.result()
        added, errs, pts_dt = f_pts.result()
    print(f"SIM ({sim_dt:.2f}s): {'OK' if sim_ok else 'FAIL'} - {sim_msg}")
    print(f"PARTS ({pts_dt:.2f}s): {len(added)} resolved, {len(errs)} error(s)")
    for err in errs:
        print(f"  ERR {err}", file=sys.stderr)
    chk_ok, chk_msg = (True, "")
    if not errs:
        chk_ok, chk_msg = parts_mod.check_project(args.project)
        if not chk_ok:
            print(f"PARTS CHECK FAIL: {chk_msg}", file=sys.stderr)
    return 0 if (sim_ok and not errs and chk_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
