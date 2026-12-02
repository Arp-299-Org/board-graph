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


def _v_expr(node: str) -> str:
    return "0" if node == "0" else f"$&v({node})"


def _opamp_pins(part_u: str, pins_ci: dict[str, str]) -> tuple[str | None, str | None, tuple[tuple[str, str, str, str], ...]]:
    if "11" in pins_ci or "14" in pins_ci or any(k in part_u for k in ("TL074", "TL084", "LM324", "OPA4134", "OPA416")):
        return pins_ci.get("4"), pins_ci.get("11"), (("A", "3", "2", "1"), ("B", "5", "6", "7"), ("C", "10", "9", "8"), ("D", "12", "13", "14"))
    if "5" in pins_ci and "8" not in pins_ci and "7" not in pins_ci and "6" not in pins_ci:
        return pins_ci.get("5"), pins_ci.get("2"), (("A", "3", "4", "1"),)
    if "6" in pins_ci and "7" in pins_ci and "8" not in pins_ci and "5" not in pins_ci:
        return pins_ci.get("7"), pins_ci.get("4"), (("A", "3", "2", "6"),)
    return pins_ci.get("8"), pins_ci.get("4"), (("A", "3", "2", "1"), ("B", "5", "6", "7"))


def _ldo_pins(part_u: str, pins_ci: dict[str, str]) -> tuple[str | None, str | None, str | None]:
    inp = _pin(pins_ci, "in", "vin")
    outp = _pin(pins_ci, "out", "vout")
    gndp = _pin(pins_ci, "gnd", "adj", "common")
    if not (inp and outp):
        if "1117" in part_u:
            inp, outp, gndp = inp or pins_ci.get("3"), outp or pins_ci.get("2"), gndp or pins_ci.get("1")
        elif "MCP1700" in part_u:
            inp, outp, gndp = inp or pins_ci.get("2"), outp or pins_ci.get("3"), gndp or pins_ci.get("1")
        elif re.search(r"79\d\d|79L", part_u):
            inp, outp, gndp = inp or pins_ci.get("2"), outp or pins_ci.get("3"), gndp or pins_ci.get("1")
        elif "5" in pins_ci:
            inp, outp, gndp = inp or pins_ci.get("1"), outp or pins_ci.get("5"), gndp or pins_ci.get("2")
        else:
            inp, outp, gndp = inp or pins_ci.get("1"), outp or pins_ci.get("3"), gndp or pins_ci.get("2")
    return inp, outp, gndp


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
        if t in ("diode", "led"):
            allowed = {"a", "k", "anode", "cathode"}
            if any(str(k).strip() in ("1", "2") for k in pins) or not all(str(k).strip().lower() in allowed for k in pins):
                errs.append(f"{ref}: {t} must use semantic pins A/K (or anode/cathode), never numeric 1/2")
        if t == "cap_elec":
            allowed = {"+", "-", "pos", "neg", "p", "n"}
            if any(str(k).strip() in ("1", "2") for k in pins) or not all(str(k).strip().lower() in allowed for k in pins):
                errs.append(f"{ref}: cap_elec must use semantic pins +/- (or pos/neg), never numeric 1/2")
        if t in _VALUE_TYPES and not spec.get("value"):
            errs.append(f"{ref}: missing value for {t}")
        if t in _TWO_PIN_TYPES and len(pins) != 2:
            errs.append(f"{ref}: {t} requires exactly 2 pins (got {len(pins)})")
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
    inp_cfg = sim.get("input") or {}
    if inp_cfg.get("net"):
        sim_nets.add(str(inp_cfg["net"]))
        if float(inp_cfg.get("ac", 1.0)) <= 0:
            errs.append("sim.input.ac must be > 0")
    for net, conns in net_pins.items():
        if len(conns) == 1 and not net.upper().startswith("NC") and net not in sim_nets and conns[0][1] not in PORT_TYPES:
            errs.append(f"floating single-pin net {net!r} on {conns[0][0]}")
    for idx, chk in enumerate(sim.get("checks") or []):
        if not isinstance(chk, dict):
            errs.append(f"sim check[{idx}] must be a dict")
            continue
        if "dc" in chk:
            cnet = str(chk["dc"])
            if cnet not in net_pins:
                errs.append(f"sim check[{idx}] references unknown net {cnet!r}")
        elif "ac_db" in chk:
            cnet = str(chk["ac_db"])
            if cnet not in net_pins:
                errs.append(f"sim check[{idx}] references unknown net {cnet!r}")
            if not inp_cfg.get("net"):
                errs.append(f"sim check[{idx}] (ac_db) requires sim.input.net")
            fl, fh = float(chk.get("f_low", 20)), float(chk.get("f_high", 20000))
            if fl <= 0 or fl > fh:
                errs.append(f"sim check[{idx}] invalid frequency range [{fl}, {fh}]")
        elif "tran_vpp" in chk:
            cnet = str(chk["tran_vpp"])
            if cnet not in net_pins:
                errs.append(f"sim check[{idx}] references unknown net {cnet!r}")
            if not inp_cfg.get("net"):
                errs.append(f"sim check[{idx}] (tran_vpp) requires sim.input.net")
            if float(chk.get("amp", 0.2)) <= 0 or float(chk.get("freq", 1000)) <= 0:
                errs.append(f"sim check[{idx}] tran_vpp amp and freq must be > 0")
        else:
            errs.append(f"sim check[{idx}] has unknown check type {sorted(chk.keys())} (expected dc, ac_db, or tran_vpp)")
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
    auto_dc_nets: set[str] = set()
    for ref, spec in (circuit.get("parts") or {}).items():
        t = str(spec["type"]).lower()
        pins_raw = {str(k).lower(): str(v) for k, v in spec["pins"].items()}
        pins_ci = {k: nd(v) for k, v in pins_raw.items()}
        vals = list(pins_ci.values())
        if t == "resistor" and len(vals) >= 2:
            lines.append(f"R_{ref} {vals[0]} {vals[1]} {_spice_val(spec['value'])}")
        elif t == "cap_elec" and len(vals) >= 2:
            pos, neg = _pin(pins_ci, "+", "pos", "p"), _pin(pins_ci, "-", "neg", "n")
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
                part_u = str(spec.get("part") or "").upper()
                mdl = "DSCH" if re.search(r"\b(?:1N581[789]|1N582[012]|BAT(?:4[1236]|54|85)|MBR|SS[1235]\d|SB[1235]\d|SD103|B140)\b|SCHOTTKY", part_u) else "D1N4148"
                lines.append(f"D_{ref} {a} {k} {mdl}")
        elif t == "led" and len(vals) >= 2:
            a, k = _pin(pins_ci, "a", "anode"), _pin(pins_ci, "k", "cathode")
            if a and k:
                lines.append(f"D_{ref} {a} {k} DLED")
        elif t == "opamp":
            part_u = str(spec.get("part") or "").upper()
            sub_mdl = "OPAMP_STD" if re.search(r"TL07|NE553|LM358|JRC4558|NJM4558|RC4558|OPA2134|OPA134|LM4562", part_u) else "OPAMP"
            vp_r, vm_r, chans = _opamp_pins(part_u, pins_raw)
            if vp_r:
                auto_dc_nets.add(vp_r)
            if vm_r:
                auto_dc_nets.add(vm_r)
            vp, vm = (nd(vp_r) if vp_r else "0"), (nd(vm_r) if vm_r else "0")
            for ch, ip, im, outp in chans:
                if ip in pins_ci and im in pins_ci and outp in pins_ci:
                    lines.append(f"X_{ref}{ch} {pins_ci[ip]} {pins_ci[im]} {vp} {vm} {pins_ci[outp]} {sub_mdl}")
        elif t == "ldo":
            part_u = str(spec.get("part") or "").upper()
            in_r, out_r, gnd_r = _ldo_pins(part_u, pins_raw)
            if in_r:
                auto_dc_nets.add(in_r)
            if out_r:
                auto_dc_nets.add(out_r)
            inp, outp, gndp = (nd(in_r) if in_r else None), (nd(out_r) if out_r else None), (nd(gnd_r) if gnd_r else "0")
            if inp and outp and inp != outp:
                parsed = kicad_lib.parse_ldo_spec(part_u)
                vout = parsed[0] if (parsed and parsed[1]) else 5.0
                if vout < 0:
                    lines.append(f"B_{ref} {outp} {gndp} V=v({inp})<{vout - 0.5:.2f}?{vout:.2f}:min(0,v({inp})+0.5)")
                else:
                    lines.append(f"B_{ref} {outp} {gndp} V=v({inp})>{vout + 0.5:.2f}?{vout:.2f}:max(0,v({inp})-0.5)")

    for i, sup in enumerate(sim.get("supplies") or []):
        lines.append(f"V_SUP{i} {nd(sup['net'])} 0 DC {sup['v']}")

    checks = sim.get("checks") or []
    tran_groups: dict[tuple[float, float], list[tuple[int, dict]]] = {}
    for idx, chk in enumerate(checks):
        if "tran_vpp" in chk:
            key = (float(chk.get("amp", 0.2)), float(chk.get("freq", 1000)))
            tran_groups.setdefault(key, []).append((idx, chk))

    ac_mag = 1.0
    if inp := sim.get("input"):
        ac_mag = float(inp.get("ac", 1.0))
        if tran_groups:
            amp0, freq0 = next(iter(tran_groups))
            lines.append(f"V_IN n_src_in 0 DC 0 AC {ac_mag:g} SIN(0 {amp0:g} {freq0:g})")
        else:
            lines.append(f"V_IN n_src_in 0 DC 0 AC {ac_mag:g}")
        lines.append(f"R_IN n_src_in {nd(inp['net'])} {_spice_val(str(inp.get('src_r', 1000)))}")
    for i, ld in enumerate(sim.get("loads") or []):
        lines.append(f"R_LD{i} {nd(ld['net'])} 0 {_spice_val(str(ld.get('r', 100000)))}")

    lines += [".control", "set noaskquit", "op"]
    for ref, pos, neg in cap_elec_nodes:
        lines.append(f"echo CAP_POL {ref} {_v_expr(pos)} {_v_expr(neg)}")
    for net in sorted(auto_dc_nets):
        lines.append(f"echo DC_NODE {net} {_v_expr(nd(net))}")
    for idx, chk in enumerate(checks):
        if "dc" in chk:
            lines.append(f"echo DC_MEAS {idx} {chk['dc']} {_v_expr(nd(chk['dc']))}")
    ac_checks = [(idx, c) for idx, c in enumerate(checks) if "ac_db" in c]
    if ac_checks:
        f_min = min(float(c.get("f_low", 20)) for _, c in ac_checks)
        f_max = max(float(c.get("f_high", 20000)) for _, c in ac_checks)
        if f_min == f_max:
            lines.append(f"ac dec 20 {f_min * 0.5:g} {f_max * 2.0:g}")
        else:
            lines.append(f"ac dec 20 {f_min:g} {f_max:g}")
        for idx, chk in ac_checks:
            n_ac = nd(chk["ac_db"])
            fl, fh = float(chk.get("f_low", 20)), float(chk.get("f_high", 20000))
            lines.append(f"let g_{idx} = db(v({n_ac})/{ac_mag:g})")
            if fl == fh:
                lines += [
                    f"meas ac vmin_{idx} find g_{idx} at={fl:g}",
                    f"meas ac vmax_{idx} find g_{idx} at={fh:g}",
                ]
            else:
                lines += [
                    f"meas ac vmin_{idx} min g_{idx} from={fl:g} to={fh:g}",
                    f"meas ac vmax_{idx} max g_{idx} from={fl:g} to={fh:g}",
                ]
            lines.append(f"echo AC_MEAS {idx} {chk['ac_db']} $&vmin_{idx} $&vmax_{idx}")
    for g_i, ((amp, freq), items) in enumerate(tran_groups.items()):
        if g_i > 0:
            lines.append(f"alter @v_in[sin] = [ 0 {amp:g} {freq:g} ]")
        T = 1.0 / freq
        tstep = T / 50.0
        tstart = max(10.0 * T, 0.01)
        tstop = tstart + 5.0 * T
        lines.append(f"tran {tstep:g} {tstop:g} {tstart:g}")
        for idx, chk in items:
            n_tr = nd(chk["tran_vpp"])
            lines += [
                f"meas tran vpp_{idx} pp v({n_tr}) from={tstart:g} to={tstop:g}",
                f"echo TRAN_MEAS {idx} {chk['tran_vpp']} $&vpp_{idx}",
            ]
    lines += ["quit", ".endc", ".end"]
    return "\n".join(lines) + "\n"


def run_sim(project_dir: pathlib.Path, *, enabled: bool = True) -> tuple[bool, str, float]:
    t0 = time.monotonic()
    cj = project_dir / "circuit.json"
    if not cj.is_file():
        return False, "missing circuit.json", round(time.monotonic() - t0, 2)
    try:
        circuit = json.loads(cj.read_text(encoding="utf-8"))
    except ValueError as exc:
        return False, f"invalid circuit.json: {exc}", round(time.monotonic() - t0, 2)
    cj_sha = kicad_lib.file_sha256(cj)
    errs = check_netlist(circuit)
    if errs:
        return False, "; ".join(errs), round(time.monotonic() - t0, 2)
    sim = circuit.get("sim")
    if not enabled or not sim or not sim.get("checks"):
        (project_dir / "sim.cir").unlink(missing_ok=True)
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
    dc_by_net: dict[str, float] = {m.group(1): float(m.group(2)) for m in re.finditer(r"DC_NODE\s+(\S+)\s+([-+0-9.eE]+)", out)}
    dc_by_idx: dict[int, float] = {}
    for m in re.finditer(r"DC_MEAS\s+(\d+)\s+(\S+)\s+([-+0-9.eE]+)", out):
        dc_by_idx[int(m.group(1))] = float(m.group(3))
        dc_by_net[m.group(2)] = float(m.group(3))
    ac_by_idx: dict[int, tuple[float, float]] = {}
    ac_by_net: dict[str, tuple[float, float]] = {}
    for m in re.finditer(r"AC_MEAS\s+(\d+)\s+(\S+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)", out):
        pair = (float(m.group(3)), float(m.group(4)))
        ac_by_idx[int(m.group(1))] = pair
        ac_by_net[m.group(2)] = pair
    tran_by_idx: dict[int, float] = {}
    for m in re.finditer(r"TRAN_MEAS\s+(\d+)\s+(\S+)\s+([-+0-9.eE]+)", out):
        tran_by_idx[int(m.group(1))] = float(m.group(3))
    cap_pol = {m.group(1): (float(m.group(2)), float(m.group(3))) for m in re.finditer(r"CAP_POL\s+(\S+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)", out)}
    fails, notes, check_rows = [], [], []
    if proc.returncode != 0 or re.search(r"(?im)^error:", out):
        err_lines = [ln.strip() for ln in out.splitlines() if ln.strip().upper().startswith("ERROR:")]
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
    for idx, chk in enumerate(sim["checks"]):
        if "dc" in chk:
            net = chk["dc"]
            if idx not in dc_by_idx:
                fails.append(f"DC {net}: ngspice produced no reading")
                check_rows.append({"idx": idx, "kind": "dc", "net": net, "ok": False})
            else:
                v = dc_by_idx[idx]
                ok_c = float(chk["min"]) <= v <= float(chk["max"])
                notes.append(f"DC {net}={v:.2f}V")
                if not ok_c:
                    fails.append(f"DC {net}={v:.2f}V outside [{chk['min']}, {chk['max']}]V")
                check_rows.append({"idx": idx, "kind": "dc", "net": net, "val": v, "min": chk["min"], "max": chk["max"], "ok": ok_c})
        elif "ac_db" in chk:
            net = chk["ac_db"]
            fl, fh = chk.get("f_low", 20), chk.get("f_high", 20000)
            if idx not in ac_by_idx:
                fails.append(f"AC {net} ({fl}-{fh}Hz): ngspice produced no reading")
                check_rows.append({"idx": idx, "kind": "ac_db", "net": net, "f_low": fl, "f_high": fh, "ok": False})
            else:
                lo, hi = ac_by_idx[idx]
                ok_c = lo >= float(chk["min_db"]) and hi <= float(chk["max_db"])
                notes.append(f"AC {net}({fl}-{fh}Hz)=[{lo:.1f}, {hi:.1f}]dB")
                if not ok_c:
                    fails.append(f"AC {net} ({fl}-{fh}Hz) [{lo:.1f}, {hi:.1f}]dB outside [{chk['min_db']}, {chk['max_db']}]dB")
                check_rows.append({"idx": idx, "kind": "ac_db", "net": net, "f_low": fl, "f_high": fh, "lo": lo, "hi": hi, "min_db": chk["min_db"], "max_db": chk["max_db"], "ok": ok_c})
        elif "tran_vpp" in chk:
            net = chk["tran_vpp"]
            amp, freq = float(chk.get("amp", 0.2)), float(chk.get("freq", 1000))
            if idx not in tran_by_idx:
                fails.append(f"TRAN {net} ({amp:g}V@{freq:g}Hz): ngspice produced no reading")
                check_rows.append({"idx": idx, "kind": "tran_vpp", "net": net, "amp": amp, "freq": freq, "ok": False})
            else:
                vpp = tran_by_idx[idx]
                ok_c = float(chk["min_vpp"]) <= vpp <= float(chk["max_vpp"])
                notes.append(f"TRAN {net}({amp:g}V@{freq:g}Hz)={vpp:.2f}Vpp")
                if not ok_c:
                    fails.append(f"TRAN {net} ({amp:g}V@{freq:g}Hz)={vpp:.2f}Vpp outside [{chk['min_vpp']}, {chk['max_vpp']}]Vpp")
                check_rows.append({"idx": idx, "kind": "tran_vpp", "net": net, "amp": amp, "freq": freq, "vpp": vpp, "min_vpp": chk["min_vpp"], "max_vpp": chk["max_vpp"], "ok": ok_c})
        else:
            fails.append(f"sim check[{idx}]: unknown check type {sorted(chk.keys())}")
    dt = round(time.monotonic() - t0, 2)
    rep = {"ok": not fails, "det_sim_sec": dt, "dc": dc_by_net, "ac_db": ac_by_net, "tran_vpp": {str(k): v for k, v in tran_by_idx.items()}, "checks": check_rows, "cap_pol": cap_pol, "fails": fails, "circuit_sha256": cj_sha}
    (project_dir / "sim_report.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    return (False, "; ".join(fails), dt) if fails else (True, "sim ok: " + ", ".join(notes), dt)


_OPAMP_LIMITS: tuple[tuple[str, float, float], ...] = (
    ("TL07", 7.0, 36.0), ("NE553", 10.0, 44.0), ("OPA2134", 5.0, 36.0), ("OPA134", 5.0, 36.0),
    ("OPA1656", 4.5, 36.0), ("OPA1612", 4.5, 36.0), ("LM4562", 5.0, 34.0), ("LM358", 3.0, 32.0),
    ("4558", 8.0, 36.0), ("MCP600", 1.8, 6.0),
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
    cj_sha = kicad_lib.file_sha256(cj)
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
        sr_data = json.loads(sr_p.read_text(encoding="utf-8"))
        if not sr_data.get("circuit_sha256") or sr_data.get("circuit_sha256") == cj_sha:
            for k, v in (sr_data.get("dc") or {}).items():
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
            vp_n, vm_n, _ = _opamp_pins(ident, pins_ci)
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
                    spans = []
                    for clause in sup_txt.split(","):
                        c_vs = [float(m.group(1)) for m in re.finditer(r"(\d+(?:\.\d+)?)\s*V", clause, re.I)]
                        if c_vs:
                            spans.append(max(c_vs) * (2.0 if "±" in clause else 1.0))
                    if spans:
                        max_sup = max(spans)
                        if span > max_sup + 0.1:
                            errs.append(f"{ref} ({pinfo.get('mpn')}): supply span {span:.1f}V exceeds DigiKey max {max_sup:.1f}V ({sup_txt})")

        elif t == "ldo":
            want_p = str(spec.get("part") or "").upper()
            parsed = kicad_lib.parse_ldo_spec(want_p)
            is_fixed = bool(parsed and parsed[1])
            vout = abs(parsed[0]) if (parsed and parsed[1]) else 5.0
            if is_fixed and "adjustable" in str(params.get("Output Configuration") or "").lower():
                errs.append(f"{ref} ({pinfo.get('mpn')}): DigiKey Output Configuration is Adjustable, expected fixed {want_p}")
            if is_fixed and (dk_vo := str(params.get("Voltage - Output (Min/Fixed)") or "")):
                if m := re.search(r"(\d+(?:\.\d+)?)\s*V", dk_vo, re.I):
                    got_v = float(m.group(1))
                    if abs(got_v - vout) / max(vout, 0.1) > 0.06:
                        errs.append(f"{ref} ({pinfo.get('mpn')}): DigiKey fixed output {got_v}V != expected {vout}V")
            in_net, _, _ = _ldo_pins(ident, pins_ci)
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


def build_design(
    project_dir: pathlib.Path,
    *,
    use_sim: bool = True,
    resolve_parts: bool = True,
    supplier: str | None = None,
) -> dict:
    """Single deterministic owner of JSON/netlist -> optional (parts || sim) -> parts.check_project -> ratings."""
    t0 = time.monotonic()
    cj = project_dir / "circuit.json"
    if not cj.is_file():
        return {"ok": False, "summary": "missing circuit.json", "errors": ["missing circuit.json"], "resolved": 0, "det_sim_sec": 0.0, "det_parts_sec": 0.0, "det_check_sec": 0.0, "det_sec": round(time.monotonic() - t0, 3)}
    try:
        circuit = json.loads(cj.read_text(encoding="utf-8"))
    except ValueError as exc:
        msg = f"invalid circuit.json: {exc}"
        return {"ok": False, "summary": msg, "errors": [msg], "resolved": 0, "det_sim_sec": 0.0, "det_parts_sec": 0.0, "det_check_sec": 0.0, "det_sec": round(time.monotonic() - t0, 3)}
    if net_errs := check_netlist(circuit):
        return {"ok": False, "summary": "; ".join(net_errs), "errors": net_errs, "resolved": 0, "det_sim_sec": 0.0, "det_parts_sec": 0.0, "det_check_sec": 0.0, "det_sec": round(time.monotonic() - t0, 3)}

    added: list[dict] = []
    res_errs: list[str] = []
    pts_dt = 0.0
    if resolve_parts:
        kicad_lib.load_dotenv()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_sim = pool.submit(run_sim, project_dir, enabled=use_sim)
            f_pts = pool.submit(parts_mod.resolve_circuit, project_dir, supplier=supplier)
            sim_ok, sim_msg, sim_dt = f_sim.result()
            added, res_errs, pts_dt = f_pts.result()
    else:
        sim_ok, sim_msg, sim_dt = run_sim(project_dir, enabled=use_sim)

    t_chk = time.monotonic()
    p_ok, p_msg = (False, "; ".join(res_errs)) if res_errs else parts_mod.check_project(project_dir)
    r_errs = check_electrical_ratings(project_dir) if (p_ok and sim_ok) else []
    chk_dt = round(time.monotonic() - t_chk, 3)

    all_errs: list[str] = []
    if not p_ok:
        all_errs.append(p_msg)
    if not sim_ok:
        all_errs.append(sim_msg)
    all_errs.extend(r_errs)
    ok = not all_errs
    summary = f"{p_msg}; {sim_msg}" if ok else "; ".join(all_errs)
    return {
        "ok": ok,
        "summary": summary,
        "errors": all_errs,
        "resolved": len(added),
        "det_sim_sec": sim_dt,
        "det_parts_sec": pts_dt,
        "det_check_sec": chk_dt,
        "det_sec": round(time.monotonic() - t0, 3),
    }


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

    rep = build_design(args.project, use_sim=not args.no_sim, resolve_parts=True, supplier=args.supplier)
    print(f"BUILD ({rep['det_sec']:.2f}s, sim={rep['det_sim_sec']:.2f}s, parts={rep['det_parts_sec']:.2f}s): {'OK' if rep['ok'] else 'FAIL'} - {rep['summary']}")
    for err in rep["errors"]:
        print(f"  ERR {err}", file=sys.stderr)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
