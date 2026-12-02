#!/usr/bin/env python3
"""Lean end-to-end circuit runner: Save-As drafts, persistent agy session, speculative execution."""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
import kicad_lib

LOG_FILE = "pipeline.log"
DRAFT_DIR = "_draft"
SAVED_FOLDERS = ("docs", "board", "datasheets")
SAVED_FILES = ("circuit.json", "parts.json", "sim_report.json", "sim.cir", "placement.json")


def log_event(project_dir: pathlib.Path, message: str) -> None:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    with (project_dir / LOG_FILE).open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def save_as_draft(project_dir: pathlib.Path) -> pathlib.Path:
    """Make a fresh Save-As copy in _draft/ so saved files stay untouched while testing."""
    draft = project_dir / DRAFT_DIR
    if draft.exists():
        shutil.rmtree(draft)
    draft.mkdir(parents=True)
    for folder in SAVED_FOLDERS:
        src = project_dir / folder
        if src.is_dir():
            shutil.copytree(src, draft / folder)
    for fname in SAVED_FILES:
        src = project_dir / fname
        if src.is_file():
            shutil.copy2(src, draft / fname)
    return draft


def accept_draft(project_dir: pathlib.Path, draft: pathlib.Path) -> None:
    """Draft passed verification: overwrite saved files with the draft and delete the draft."""
    for folder in SAVED_FOLDERS:
        src = draft / folder
        dst = project_dir / folder
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
    for fname in SAVED_FILES:
        src = draft / fname
        dst = project_dir / fname
        if src.is_file():
            shutil.copy2(src, dst)
        elif dst.is_file():
            dst.unlink(missing_ok=True)
    shutil.rmtree(draft, ignore_errors=True)


def discard_draft(draft: pathlib.Path) -> None:
    """Draft failed: delete the draft so we are right back on the last saved files."""
    if draft.exists():
        shutil.rmtree(draft, ignore_errors=True)


def run_cmd(cmd: list[str], cwd: pathlib.Path, env: dict[str, str] | None = None, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)


class CancelToken:
    """Thread-safe cancellation event that also terminates tracked child subprocesses."""

    def __init__(self) -> None:
        self._ev = threading.Event()
        self._lock = threading.Lock()
        self._procs: list[subprocess.Popen] = []

    def is_set(self) -> bool:
        return self._ev.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._ev.wait(timeout)

    def track(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.append(proc)
        if self._ev.is_set():
            self.kill_all()

    def kill_all(self) -> None:
        with self._lock:
            procs = list(self._procs)
        for p in procs:
            if p.poll() is None:
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(p.pid, signal.SIGKILL)
                    else:
                        p.kill()
                except Exception:
                    pass

    def set(self) -> None:
        self._ev.set()
        self.kill_all()


class AgentSession:
    """One persistent agy conversation (remembers earlier turns via --resume)."""

    def __init__(self, role: str, cwd: pathlib.Path, *, effort: str = "low", transcript: pathlib.Path | None = None):
        self.role = role
        self.cwd = cwd
        self.effort = effort
        self.transcript = transcript
        self.conversation_id: str | None = None
        self.turns = 0

    def say(self, prompt: str, *, extra_env: dict[str, str] | None = None) -> tuple[int, str]:
        agy_bin = shutil.which("agy") or next((str(p) for p in (pathlib.Path.home() / ".local" / "bin" / "agy", pathlib.Path("/usr/local/bin/agy")) if p.is_file()), "agy")
        cmd = [agy_bin, "--effort", self.effort, "--output-format", "json", "--dangerously-skip-permissions"]
        if self.conversation_id:
            cmd += ["--resume", self.conversation_id]
        cmd += ["--print", prompt]
        env = os.environ.copy()
        local_bin = str(pathlib.Path.home() / ".local" / "bin")
        env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
        if extra_env:
            env.update(extra_env)
        done = run_cmd(cmd, cwd=self.cwd, env=env, timeout=900)
        self.turns += 1
        raw_out = (done.stdout or "").strip()
        reply = raw_out or (done.stderr or "").strip()
        dur = None
        try:
            data = json.loads(raw_out)
            if isinstance(data, dict):
                if data.get("conversation_id"):
                    self.conversation_id = str(data["conversation_id"])
                if isinstance(data.get("response"), str):
                    reply = data["response"]
                dur = data.get("duration_seconds")
        except ValueError:
            pass
        if self.transcript is not None:
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%SZ")
            dur_s = f" {dur:.1f}s" if isinstance(dur, (int, float)) else ""
            cid_s = (self.conversation_id or "none")[:8]
            entry = f"\n=== [{stamp}] {self.role} turn {self.turns} (cid={cid_s}{dur_s}) ===\nPROMPT:\n{prompt.strip()}\n\nREPLY:\n{reply.strip()}\n"
            with self.transcript.open("a", encoding="utf-8") as handle:
                handle.write(entry)
        return done.returncode, reply


def do_design(
    draft: pathlib.Path,
    attempt: int,
    last_error: str,
    *,
    doer: AgentSession | None = None,
    use_sim: bool = True,
    supplier: str | None = None,
) -> None:
    py = sys.executable
    session = doer or AgentSession("DOER", draft)
    if session.turns > 0 and last_error:
        rc, reply = session.say(
            f"Verification rejected your work:\n{last_error}\n\n"
            f"Fix those exact points in {draft} without redoing what already worked. Do not run git commands."
        )
        if rc != 0:
            raise RuntimeError(f"DOER exited {rc}: {reply[-200:].strip()}")
        return

    sim_flag = "" if use_sim else " --no-sim"
    sup_flag = f" --supplier {supplier}" if supplier else ""
    sim_hint = (
        'For analog audio circuits, include a `"sim"` block with `"supplies"`, `"input"`, `"loads"`, and `"checks"` '
        '(e.g. DC bias `{"dc": "VREF", "min": 4.2, "max": 4.8}` and AC passband `{"ac_db": "OUT", "f_low": 20, "f_high": 20000, "min_db": -2.0, "max_db": 2.0}`).\n'
        if use_sim else ""
    )
    prompt = (
        f"Design the circuit in {draft}.\n"
        "Read docs/PRODUCT_TRUTH.md (and board/DECISIONS.md if present).\n"
        f"1. Write `{draft / 'circuit.json'}` in pure electrical-engineering terms (no supplier SKUs, no KiCad syntax):\n"
        '   - `"parts"`: map of ref (`U1`, `R1`, `C1`, `RV1`, `J1`, ...) -> `{"type": ..., "pins": {...}, ...}`.\n'
        "   - Valid types: resistor (value, tol, pkg), cap_cer (value, v, dielectric, pkg), cap_elec (value, v, mount), cap_film (value, v), pot (value, taper: linear|log, size), opamp/ldo/dac/opto/diode (part, pkg), led (color, mount), ferrite (value, pkg), jack_1_4/jack_3_5 (poles: mono|stereo), dc_jack (size), xlr (gender: female|male), midi_din, rj45 (mount), toggle (poles), tactile (mount), footswitch, encoder (part), header (positions, rows, mount), module (part, role).\n"
        "   - Use standard pin numbers for ICs (e.g. dual op-amp 1..8: 1=OUTA, 2=INA-, 3=INA+, 4=V-, 5=INB+, 6=INB-, 7=OUTB, 8=V+) and semantic pin names for electromechanicals (CW/Wiper/CCW, Tip/Sleeve, A/K, IN/OUT/GND).\n"
        '   - Optional `"board"`: `{"width_mm": ..., "height_mm": ..., "holes": "4xM3", "edges": {"top": [...], "bottom": [...]}}`.\n'
        f"   {sim_hint}"
        f"2. Run `{py} {REPO_ROOT / 'sim.py'} build {draft}{sim_flag}{sup_flag}` (runs electrical sim + part sourcing in parallel). "
        "If anything fails, fix ONLY the failing part/net in `circuit.json` and re-run until exit 0. Do not run git commands."
    )
    rc, reply = session.say(prompt)
    if rc != 0:
        raise RuntimeError(f"DOER exited {rc}: {reply[-200:].strip()}")


def check_design(draft: pathlib.Path, *, use_sim: bool = True) -> tuple[bool, str]:
    import parts
    import sim

    p_ok, p_msg = parts.check_project(draft)
    s_ok, s_msg, _ = sim.run_sim(draft, enabled=use_sim)
    if not p_ok or not s_ok:
        return False, "; ".join(m for ok, m in ((p_ok, p_msg), (s_ok, s_msg)) if not ok)
    return True, f"{p_msg}; {s_msg}"


def speculate(gate_fn, downstream_fn):
    """Charge ahead with downstream_fn while gate_fn runs; cancel & return immediately if gate fails."""
    cancel = CancelToken()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    g_fut = pool.submit(gate_fn)
    d_fut = pool.submit(downstream_fn, cancel)
    try:
        gate_ok, gate_msg = g_fut.result()
    except Exception:
        cancel.set()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    if not gate_ok:
        cancel.set()
        try:
            d_fut.result(timeout=1.5)
        except Exception:
            pass
        pool.shutdown(wait=False, cancel_futures=True)
        return False, gate_msg, None
    try:
        res = d_fut.result()
    finally:
        pool.shutdown(wait=True)
    return True, gate_msg, res


def gaze_placement(draft: pathlib.Path, renders_dir: pathlib.Path, session: AgentSession | None = None) -> tuple[bool, str, dict | None]:
    """Common-sense visual LLM gaze over rendered 3D PNGs + placement.json."""
    pngs = [renders_dir / n for n in ("3d_top.png", "3d_iso.png", "3d_bottom.png") if (renders_dir / n).is_file()]
    if not pngs:
        return False, f"no rendered PNGs in {renders_dir}", None
    gazer = session or AgentSession("GAZE", draft)
    listing = "\n".join(f"- {p}" for p in pngs)
    prompt = (
        f"Inspect the PCB placement in {draft}.\n"
        f"Read docs/PRODUCT_TRUTH.md, {draft / 'placement.json'}, and view EVERY PNG below with read_file:\n{listing}\n\n"
        "Check physical common sense: connectors facing outward off board edges, knob/jack clearance, "
        "3D model orientation, clean audio signal flow, and readable silkscreen.\n"
        "If everything makes physical sense, end with:\nVERDICT: PASS\n"
        "Otherwise end with:\nVERDICT: ADJUST - <short reason>\n"
        'followed by a JSON block with only the coordinate overrides to apply, e.g.:\n```json\n{"parts": {"J1": {"x": 25.0, "y": 4.0, "rot": 180}}}\n```'
    )
    for turn in range(2):
        rc, output = gazer.say(prompt if turn == 0 else "Please end with an explicit `VERDICT: PASS` or `VERDICT: ADJUST - <reason>` followed by valid JSON.")
        if rc != 0:
            return False, f"gaze exited {rc}: {output[-200:].strip()}", None
        for line in reversed(output.splitlines()):
            clean = line.strip().strip("*` ")
            if clean.startswith("VERDICT: PASS"):
                return True, "gaze passed", None
            if clean.startswith("VERDICT: ADJUST"):
                patch = kicad_lib.extract_json_block(output)
                return False, clean, patch
    return False, f"gaze did not emit VERDICT: PASS/ADJUST ({output[-180:].strip()})", None


def _run_downstream(project_dir: pathlib.Path, draft: pathlib.Path, *, speculative: bool) -> None:
    import custom_fp
    import package
    import pcb
    import route

    hyd = custom_fp.hydrate_custom_parts(draft)
    log_event(project_dir, f"HYDRATE custom={hyd['custom_built']} steps={hyd['steps_filled']} llm={hyd['llm_s']}s det={hyd['det_s']}s")

    gazer = AgentSession("GAZE", draft, transcript=project_dir / "chat_gaze.txt")
    renders_dir = draft / "board" / "renders"
    for g_attempt in range(1, 3):
        pcb_path, meta, dt_emit = pcb.emit_pcb(draft)
        rep_pcb = pcb.check_and_render(pcb_path, renders_dir)
        log_event(project_dir, f"PCB ({meta['width_mm']}x{meta['height_mm']}mm) ok={rep_pcb['ok']} det_emit={dt_emit}s det_drc={rep_pcb['det_drc_sec']}s det_render={rep_pcb['det_render_sec']}s")
        if not rep_pcb["ok"]:
            raise RuntimeError(f"PCB DRC/render failed: {'; '.join(rep_pcb['errors'][:3])}")

        patch_holder: list[dict | None] = [None]
        def _gaze_gate() -> tuple[bool, str]:
            ok, msg, patch = gaze_placement(draft, renders_dir, session=gazer)
            patch_holder[0] = patch
            return ok, msg

        if speculative:
            g_ok, g_msg, r_rep = speculate(_gaze_gate, lambda cancel: route.route_pcb(pcb_path, render=True, cancel=cancel, stage_renders=True))
        else:
            g_ok, g_msg = _gaze_gate()
            r_rep = route.route_pcb(pcb_path, render=True, stage_renders=False) if g_ok else None

        if g_ok:
            if not r_rep or not r_rep["ok"]:
                raise RuntimeError(f"Routing failed: {r_rep}")
            if r_rep.get("renders_stage") and pathlib.Path(r_rep["renders_stage"]).is_dir():
                kicad_lib.atomic_swap_dir(pathlib.Path(r_rep["renders_stage"]), renders_dir)
            log_event(project_dir, f"ROUTE ok=True tracks={r_rep['tracks']} vias={r_rep['vias']} det_route={r_rep['det_route_sec']}s det_drc={r_rep['det_drc_sec']}s")
            break
        shutil.rmtree(draft / "board" / "_renders_routed", ignore_errors=True)
        log_event(project_dir, f"GAZE attempt {g_attempt}: {g_msg}")
        if g_attempt == 2 or not patch_holder[0]:
            raise RuntimeError(f"GAZE rejected placement: {g_msg}")
        pl_path = draft / "placement.json"
        pl = json.loads(pl_path.read_text(encoding="utf-8"))
        ov = pl.setdefault("overrides", {})
        for ref, coords in (patch_holder[0].get("parts") or patch_holder[0]).items():
            if isinstance(coords, dict):
                ov[ref] = coords
        pl_path.write_text(json.dumps(pl, indent=2) + "\n", encoding="utf-8")

    pkg = package.package_project(draft)
    log_event(project_dir, f"PACKAGE zip={pkg['gerbers_zip']} bom={pkg['bom_rows']} cpl={pkg['cpl_rows']} det_pkg={pkg['det_pkg_sec']}s")


def run_pipeline(
    project_dir: pathlib.Path,
    *,
    max_retries: int = 3,
    use_sim: bool = True,
    supplier: str | None = None,
    speculative: bool = True,
    full: bool | None = None,
    do_fn=do_design,
    check_fn=check_design,
) -> int:
    project_dir = project_dir.resolve()
    t_start = time.monotonic()
    run_full = (do_fn is do_design and check_fn is check_design) if full is None else full
    pid_file = project_dir / "pipeline.pid"
    pid_file.write_text(str(os.getpid()) + "\n", encoding="utf-8")
    try:
        return _run_pipeline_body(project_dir, t_start, max_retries=max_retries, use_sim=use_sim, supplier=supplier, speculative=speculative, run_full=run_full, do_fn=do_fn, check_fn=check_fn)
    finally:
        pid_file.unlink(missing_ok=True)


def _run_pipeline_body(
    project_dir: pathlib.Path,
    t_start: float,
    *,
    max_retries: int,
    use_sim: bool,
    supplier: str | None,
    speculative: bool,
    run_full: bool,
    do_fn,
    check_fn,
) -> int:
    log_event(project_dir, f"START project={project_dir.name} sim={'on' if use_sim else 'off'}")

    draft = save_as_draft(project_dir)
    transcript = project_dir / "chat_design.txt"
    doer = AgentSession("DOER", draft, transcript=transcript)
    last_error = ""
    passed = False

    for attempt in range(1, max_retries + 1):
        log_event(project_dir, f"DO (attempt {attempt}/{max_retries})")
        t0 = time.monotonic()
        try:
            if do_fn is do_design:
                do_design(draft, attempt, last_error, doer=doer, use_sim=use_sim, supplier=supplier)
            else:
                do_fn(draft, attempt, last_error)
        except Exception as exc:
            last_error = f"DO crashed: {exc}"
            log_event(project_dir, f"DO ERROR ({time.monotonic() - t0:.1f}s): {last_error}")
            continue
        do_sec = time.monotonic() - t0
        det_parts = det_sim = 0.0
        if (draft / "parts.json").is_file():
            try:
                det_parts = float(json.loads((draft / "parts.json").read_text(encoding="utf-8")).get("det_sec") or 0.0)
            except Exception:
                pass
        if (draft / "sim_report.json").is_file():
            try:
                det_sim = float(json.loads((draft / "sim_report.json").read_text(encoding="utf-8")).get("det_sim_sec") or 0.0)
            except Exception:
                pass
        det_wall = max(det_parts, det_sim)
        timing = f"do={do_sec:.1f}s llm={max(0.0, do_sec - det_wall):.1f}s det_parts={det_parts:.2f}s det_sim={det_sim:.2f}s"

        t1 = time.monotonic()
        try:
            passed, reason = check_design(draft, use_sim=use_sim) if check_fn is check_design else check_fn(draft)
        except Exception as exc:
            passed, reason = False, f"CHECK crashed: {exc}"
        chk_sec = time.monotonic() - t1
        if passed:
            log_event(project_dir, f"PASS ({timing} check={chk_sec:.1f}s): {reason}")
            break
        last_error = reason
        log_event(project_dir, f"FAIL ({timing} check={chk_sec:.1f}s): {reason}")

    if not passed:
        discard_draft(draft)
        log_event(project_dir, f"STOP failed after {max_retries} attempts; deleted _draft/ and kept saved files.")
        return 1

    if run_full:
        try:
            _run_downstream(project_dir, draft, speculative=speculative)
        except Exception as exc:
            discard_draft(draft)
            log_event(project_dir, f"STOP downstream failed: {exc}")
            return 1

    accept_draft(project_dir, draft)
    log_event(project_dir, f"DONE saved in {time.monotonic() - t_start:.1f}s")
    return 0


def main(argv: list[str] | None = None) -> int:
    kicad_lib.load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=pathlib.Path, help="Project directory")
    parser.add_argument("--max-retries", type=int, default=3, help="Max DO->CHECK retries")
    parser.add_argument("--no-sim", action="store_true", help="Skip ngspice electrical simulation")
    parser.add_argument("--supplier", choices=("digikey", "mouser"), default=None, help="Part supplier")
    parser.add_argument("--no-speculative", action="store_true", help="Wait for gates instead of charging ahead speculatively")
    parser.add_argument("--design-only", action="store_true", help="Stop after design, parts sourcing, and simulation")
    args = parser.parse_args(argv)
    return run_pipeline(
        args.project,
        max_retries=args.max_retries,
        use_sim=not args.no_sim,
        supplier=args.supplier,
        speculative=not args.no_speculative,
        full=not args.design_only,
    )


if __name__ == "__main__":
    raise SystemExit(main())
