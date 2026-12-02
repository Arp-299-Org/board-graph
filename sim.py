#!/usr/bin/env python3
"""Netlist sanity + optional ngspice DC/AC sim + parallel part sourcing from circuit.json."""
from __future__ import annotations

import argparse, concurrent.futures, json, pathlib, re, subprocess, sys, time

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import parts as parts_mod

PORT_TYPES = {"module", "header", "jack_1_4", "jack_3_5", "dc_jack", "xlr", "midi_din", "encoder", "rj45"}


def _node(net: str) -> str:
    if net.upper() in ("GND", "0", "AGND", "DGND"):
        return "0"
    return "n_" + re.sub(r"[^a-zA-Z0-9_]", "_", net.replace("+", "p").replace("-", "m")).lower()


def _spice_val(val: str) -> str:
    s = str(val).strip().replace("Ω", "").replace("Ohms", "").replace("Ohm", "").replace(" ", "")
    s = re.sub(r"[fF]$", "", s).replace("µ", "u")
    s = re.sub(r"([0-9.])M$", r"\1meg", s)
    return re.sub(r"([0-9.])[rR]$", r"\1", s)


def check_netlist(circuit: dict) -> list[str]:
    pts = circuit.get("parts") or {}
    if not pts:
        return ["circuit.json has no parts"]
    errs, net_pins = [], {}
    for ref, spec in pts.items():
        if not spec.get("type") or not isinstance(spec.get("pins"), dict) or not spec["pins"]:
            errs.append(f"{ref}: missing type or pins")
            continue
        for pin, net in spec["pins"].items():
            net_pins.setdefault(str(net), []).append((ref, str(spec["type"])))
    if circuit.get("sim") and not any(n.upper() in ("GND", "AGND", "0") for n in net_pins):
        errs.append("no GND net in circuit.json")
    sim = circuit.get("sim") or {}
    sim_nets = {str(s["net"]) for s in (sim.get("supplies") or [])} | {str(l["net"]) for l in (sim.get("loads") or [])}
    if (sim.get("input") or {}).get("net"):
        sim_nets.add(str(sim["input"]["net"]))
    for net, conns in net_pins.items():
        if len(conns) == 1 and not net.upper().startswith("NC") and net not in sim_nets and conns[0][1] not in PORT_TYPES:
            errs.append(f"floating single-pin net {net!r} on {conns[0][0]}")
    return errs


def compile_spice(circuit: dict) -> str:
    sim = circuit.get("sim") or {}
    lines = ["* Auto-generated from circuit.json",
             ".model D1N4148 D(IS=2.52n RS=0.568 N=1.752)",
             ".model DSCH D(IS=1u RS=0.2 N=1.05)",
             ".model DLED D(IS=1e-18 N=2.0 RS=5)",
             ".subckt OPAMP inp inm vp vm out",
             "Rin inp inm 10meg",
             "E1 mid 0 inp inm 100k",
             "R1 mid int 1k",
             "C1 int 0 15.9n",
             "E2 out0 0 int 0 1",
             "Rout out0 out 50",
             "Dhi out vp DSCH",
             "Dlo vm out DSCH",
             ".ends"]
    for ref, spec in (circuit.get("parts") or {}).items():
        t, pins = str(spec["type"]).lower(), {str(k): _node(str(v)) for k, v in spec["pins"].items()}
        vals = list(pins.values())
        if t == "resistor" and len(vals) >= 2:
            lines.append(f"R_{ref} {vals[0]} {vals[1]} {_spice_val(spec['value'])}")
        elif t in ("cap_cer", "cap_elec", "cap_film") and len(vals) >= 2:
            lines.append(f"C_{ref} {vals[0]} {vals[1]} {_spice_val(spec['value'])}")
        elif t == "ferrite" and len(vals) >= 2:
            lines.append(f"R_{ref} {vals[0]} {vals[1]} 1")
        elif t == "pot":
            cw, wip, ccw = pins.get("CW", pins.get("3", vals[0])), pins.get("Wiper", pins.get("2", vals[1])), pins.get("CCW", pins.get("1", vals[-1]))
            half = f"({_spice_val(spec['value'])}/2)"
            lines += [f"R_{ref}_A {cw} {wip} {{{half}}}", f"R_{ref}_B {wip} {ccw} {{{half}}}"]
        elif t == "diode" and len(vals) >= 2:
            a, k = pins.get("A", pins.get("1", vals[0])), pins.get("K", pins.get("2", vals[1]))
            mdl = "DSCH" if any(x in str(spec.get("part") or "").upper() for x in ("SS", "5819", "B140")) else "D1N4148"
            lines.append(f"D_{ref} {a} {k} {mdl}")
        elif t == "led" and len(vals) >= 2:
            a, k = pins.get("A", pins.get("1", vals[0])), pins.get("K", pins.get("2", vals[1]))
            lines.append(f"D_{ref} {a} {k} DLED")
        elif t == "opamp":
            vp, vm = pins.get("8", "0"), pins.get("4", "0")
            if all(k in pins for k in ("1", "2", "3")):
                lines.append(f"X_{ref}A {pins['3']} {pins['2']} {vp} {vm} {pins['1']} OPAMP")
            if all(k in pins for k in ("5", "6", "7")):
                lines.append(f"X_{ref}B {pins['5']} {pins['6']} {vp} {vm} {pins['7']} OPAMP")
        elif t == "ldo" and "IN" in pins and "OUT" in pins:
            vout = 3.3 if "3.3" in str(spec.get("part") or "") else 5.0
            lines.append(f"V_{ref} {pins['OUT']} 0 DC {vout}")
    for i, sup in enumerate(sim.get("supplies") or []):
        lines.append(f"V_SUP{i} {_node(sup['net'])} 0 DC {sup['v']}")
    if inp := sim.get("input"):
        n_in = _node(inp["net"])
        lines.append(f"V_IN n_src_in 0 DC 0 AC {inp.get('ac', 1.0)}")
        lines.append(f"R_IN n_src_in {n_in} {inp.get('src_r', 1000)}")
    for i, ld in enumerate(sim.get("loads") or []):
        lines.append(f"R_LD{i} {_node(ld['net'])} 0 {ld.get('r', 100000)}")
    lines += [".control", "set noaskquit", "op"]
    for chk in sim.get("checks") or []:
        if "dc" in chk:
            lines.append(f"echo DC_MEAS {chk['dc']} $&v({_node(chk['dc'])})")
    ac_checks = [c for c in (sim.get("checks") or []) if "ac_db" in c]
    if ac_checks:
        lines.append("ac dec 10 20 20000")
        for chk in ac_checks:
            nd = _node(chk["ac_db"])
            lines += [f"let g = db(v({nd}))", f"meas ac vmin min g from={chk.get('f_low', 20)} to={chk.get('f_high', 20000)}",
                      f"meas ac vmax max g from={chk.get('f_low', 20)} to={chk.get('f_high', 20000)}",
                      f"echo AC_MEAS {chk['ac_db']} $&vmin $&vmax"]
    lines += ["quit", ".endc", ".end"]
    return "\n".join(lines) + "\n"


def run_sim(project_dir: pathlib.Path, *, enabled: bool = True) -> tuple[bool, str, float]:
    t0 = time.monotonic()
    cj = project_dir / "circuit.json"
    if not cj.is_file():
        return False, "missing circuit.json", round(time.monotonic() - t0, 2)
    circuit = json.loads(cj.read_text(encoding="utf-8"))
    errs = check_netlist(circuit)
    if errs:
        return False, "; ".join(errs), round(time.monotonic() - t0, 2)
    sim = circuit.get("sim")
    if not enabled or not sim or not sim.get("checks"):
        dt = round(time.monotonic() - t0, 2)
        (project_dir / "sim_report.json").write_text(json.dumps({"ok": True, "skipped": True, "det_sim_sec": dt}, indent=2) + "\n", encoding="utf-8")
        return True, "netlist ok (sim skipped)", dt
    cir = project_dir / "sim.cir"
    cir.write_text(compile_spice(circuit), encoding="utf-8")
    proc = subprocess.run(["ngspice", "-b", str(cir)], capture_output=True, text=True, timeout=15, check=False)
    out = proc.stdout + "\n" + proc.stderr
    dc_vals = {m.group(1): float(m.group(2)) for m in re.finditer(r"DC_MEAS\s+(\S+)\s+([-+0-9.eE]+)", out)}
    ac_vals = {m.group(1): (float(m.group(2)), float(m.group(3))) for m in re.finditer(r"AC_MEAS\s+(\S+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)", out)}
    fails, notes = [], []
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
    rep = {"ok": not fails, "det_sim_sec": dt, "dc": dc_vals, "ac_db": ac_vals, "fails": fails}
    (project_dir / "sim_report.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    return (False, "; ".join(fails), dt) if fails else (True, "sim ok: " + ", ".join(notes), dt)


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
    parts_mod._load_dotenv()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_sim = pool.submit(run_sim, args.project, enabled=not args.no_sim)
        f_pts = pool.submit(parts_mod.resolve_circuit, args.project, supplier=args.supplier)
        sim_ok, sim_msg, sim_dt = f_sim.result()
        added, errs, pts_dt = f_pts.result()
    print(f"SIM ({sim_dt:.2f}s): {'OK' if sim_ok else 'FAIL'} - {sim_msg}")
    print(f"PARTS ({pts_dt:.2f}s): {len(added)} resolved, {len(errs)} error(s)")
    for err in errs:
        print(f"  ERR {err}", file=sys.stderr)
    return 0 if (sim_ok and not errs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
