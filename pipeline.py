#!/usr/bin/env python3
"""Lean end-to-end circuit runner: Save-As drafts, persistent agy session, speculative execution."""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
import kicad_lib

LOG_FILE = "pipeline.log"
DRAFT_DIR = "_draft"
FAILED_DIR = "_last_failed"
INPUT_FOLDERS = ("docs",)
SAVED_FOLDERS = ("board", "datasheets")
SAVED_FILES = ("circuit.json", "parts.json", "sim_report.json", "sim.cir", "placement.json")


def _git_rev() -> str:
    try:
        r = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return "unknown"
        rev = r.stdout.strip() or "unknown"
        st = subprocess.run(["git", "-C", str(REPO_ROOT), "status", "--porcelain"], capture_output=True, text=True, timeout=5)
        return f"{rev}-dirty" if (st.returncode == 0 and st.stdout.strip()) else rev
    except Exception:
        return "unknown"


def _dir_fingerprint(root: pathlib.Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    return {
        str(p.relative_to(root).as_posix()): kicad_lib.file_sha256(p)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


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
    for folder in (*INPUT_FOLDERS, *SAVED_FOLDERS):
        src = project_dir / folder
        if src.is_dir():
            shutil.copytree(src, draft / folder)
    for fname in SAVED_FILES:
        src = project_dir / fname
        if src.is_file():
            shutil.copy2(src, draft / fname)
    return draft


def accept_draft(project_dir: pathlib.Path, draft: pathlib.Path) -> None:
    """Draft passed verification: atomically promote outputs (never overwriting INPUT_FOLDERS or DECISIONS.md)."""
    # Preserve owner-authored board/DECISIONS.md inside board/
    owner_dec = project_dir / "board" / "DECISIONS.md"
    if owner_dec.is_file() and (draft / "board").is_dir():
        shutil.copy2(owner_dec, draft / "board" / "DECISIONS.md")
    # Atomically replace SAVED_FILES before swapping folders to minimize torn-read window
    for fname in SAVED_FILES:
        src = draft / fname
        dst = project_dir / fname
        if src.is_file():
            tmp = project_dir / f".{fname}.tmp.{os.getpid()}"
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        elif dst.is_file():
            dst.unlink(missing_ok=True)
    for folder in SAVED_FOLDERS:
        src = draft / folder
        dst = project_dir / folder
        if src.is_dir():
            kicad_lib.atomic_swap_dir(src, dst)
    shutil.rmtree(draft, ignore_errors=True)
    shutil.rmtree(project_dir / FAILED_DIR, ignore_errors=True)


def discard_draft(draft: pathlib.Path, *, keep_dir: pathlib.Path | None = None) -> None:
    """Draft failed: remove _draft/ (optionally archiving raw failure artifacts to keep_dir)."""
    if not draft.exists():
        return
    if keep_dir is not None:
        shutil.rmtree(draft / "docs", ignore_errors=True)
        kicad_lib.atomic_swap_dir(draft, keep_dir)
    else:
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
    session = doer or AgentSession("DOER", draft)
    if session.turns > 0 and last_error:
        rc, reply = session.say(
            f"Verification rejected your work:\n{last_error}\n\n"
            f"Fix ONLY those exact points in {draft / 'circuit.json'} without redoing what already worked. "
            "Do not edit docs/PRODUCT_TRUTH.md, and do not run shell or git commands."
        )
        if rc != 0:
            raise RuntimeError(f"DOER exited {rc}: {reply[-200:].strip()}")
        return

    sim_hint = (
        'For analog audio circuits, include a `"sim"` block with `"supplies"`, `"input"`, `"loads"`, and `"checks"` '
        '(e.g. DC bias `{"dc": "VREF", "min": 4.2, "max": 4.8}`, AC passband `{"ac_db": "OUT", "f_low": 20, "f_high": 20000, "min_db": -2.0, "max_db": 2.0}`, '
        'and for nonlinear/clipping stages a transient swing check `{"tran_vpp": "OUT", "amp": 0.2, "freq": 1000, "min_vpp": 0.3, "max_vpp": 2.0}`).\n'
        if use_sim else ""
    )
    prompt = (
        f"Design the circuit in {draft}.\n"
        "Read docs/PRODUCT_TRUTH.md (read-only; do NOT modify it) and board/DECISIONS.md if present.\n"
        f"Write `{draft / 'circuit.json'}` in pure electrical-engineering terms (no supplier SKUs, no KiCad syntax):\n"
        '- `"parts"`: map of ref (`U1`, `R1`, `C1`, `RV1`, `J1`, ...) -> `{"type": ..., "pins": {...}, ...}`.\n'
        f"{kicad_lib.format_doer_contract()}"
        f"{sim_hint}"
        "Stop immediately once `circuit.json` is written. Python runs electrical simulation, part sourcing, and rating verification automatically and will return any exact errors. Do not run shell or git commands."
    )
    rc, reply = session.say(prompt)
    if rc != 0:
        raise RuntimeError(f"DOER exited {rc}: {reply[-200:].strip()}")


def check_design(draft: pathlib.Path, *, use_sim: bool = True, resolve_parts: bool = False, supplier: str | None = None) -> tuple[bool, str]:
    import sim

    rep = sim.build_design(draft, use_sim=use_sim, resolve_parts=resolve_parts, supplier=supplier)
    return rep["ok"], rep["summary"]


def speculate(gate_fn, downstream_fn, *, cancel_wait: float = 1.5):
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
            d_fut.result(timeout=cancel_wait)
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
    """Common-sense visual LLM gaze over rendered 3D PNGs + 2D SVG + placement.json."""
    views = [renders_dir / n for n in ("3d_top.png", "3d_iso.png", "3d_bottom.png", "2d_top.svg") if (renders_dir / n).is_file()]
    if not any(p.suffix == ".png" for p in views):
        return False, f"no rendered PNGs in {renders_dir}", None
    gazer = session or AgentSession("GAZE", draft)
    listing = "\n".join(f"- {p}" for p in views)
    geom_note = ""
    pl_path = draft / "placement.json"
    if pl_path.is_file():
        try:
            pl = json.loads(pl_path.read_text(encoding="utf-8"))
            b = pl.get("board") or {}
            W, H, holes = b.get("width_mm"), b.get("height_mm"), b.get("holes", "4xM3")
            if W and H:
                geom_note = f"Board bounds: {W}x{H}mm (KiCad coordinates: (0,0) top-left, +X right, +Y down, CCW rotation; x/y is footprint origin). Corner mounting holes: {holes}.\n"
                if cpairs := b.get("carrier_pairs"):
                    geom_note += f"Locked dual-header carrier pairs (keep exact spacing and matching rotation): {cpairs}.\n"
        except Exception:
            pass
    prompt = (
        f"Inspect the PCB placement in {draft}.\n"
        f"{geom_note}"
        f"Read docs/PRODUCT_TRUTH.md, {pl_path}, and view EVERY file below with read_file:\n{listing}\n\n"
        "Check physical common sense: connectors facing outward off board edges, knob/jack clearance, "
        "3D model orientation, clean audio signal flow, and readable silkscreen. "
        "(Note: some stock KiCad connectors/pots lack upstream 3D STEP meshes and render as pads + silkscreen in 3D; judge their orientation from silkscreen and 2d_top.svg rather than flagging missing 3D meshes.)\n"
        "If everything makes physical sense, end with:\nVERDICT: PASS\n"
        "Otherwise end with:\nVERDICT: ADJUST - <short reason>\n"
        'followed by a JSON block with only the coordinate overrides to apply (keep all parts inside board bounds and clear of H1..H4), e.g.:\n```json\n{"parts": {"J1": {"x": 25.0, "y": 4.0, "rot": 180}}}\n```'
    )
    for turn in range(2):
        rc, output = gazer.say(prompt if turn == 0 else "Please end with an explicit `VERDICT: PASS` or `VERDICT: ADJUST - <reason>` followed by valid JSON.")
        if rc != 0:
            return False, f"gaze exited {rc}: {output[-200:].strip()}", None
        for line in reversed(output.splitlines()):
            clean = line.strip().strip("#*` ")
            if m := re.search(r"VERDICT\s*:\s*(PASS|ADJUST)", clean):
                if m.group(1) == "PASS":
                    return True, "gaze passed", None
                patch = kicad_lib.extract_json_block(output)
                return False, clean, patch
    return False, f"gaze did not emit VERDICT: PASS/ADJUST ({output[-180:].strip()})", None


def _merge_placement_patch(pl: dict, patch: dict) -> dict:
    cand = json.loads(json.dumps(pl))
    ov = cand.setdefault("overrides", {})
    if isinstance(patch.get("board"), dict):
        ov["board"] = {**(ov.get("board") or {}), **patch["board"]}
    p_patch = patch.get("parts") if isinstance(patch.get("parts"), dict) else patch
    for ref, coords in p_patch.items():
        if ref != "board" and isinstance(coords, dict):
            ov[ref] = {**(ov.get(ref) or {}), **coords}
    return cand


def build_board(
    project_dir: pathlib.Path,
    work_dir: pathlib.Path,
    *,
    gaze: bool = True,
    speculative: bool = True,
    render: bool = True,
    rehydrate_stock: bool = False,
    allow_llm: bool = True,
    log: bool = True,
) -> dict:
    """Single deterministic CAD/route/package path shared by live runs and Rung 1 replay."""
    import custom_fp
    import package
    import pcb
    import route

    llm_total, det_total = 0.0, 0.0
    hyd: dict = {"custom_built": [], "llm_s": 0.0, "det_s": 0.0}
    custom_fp.ensure_pcb_features(work_dir)
    if rehydrate_stock:
        hyd_s = kicad_lib.hydrate_project(work_dir)
        det_total += float(hyd_s["det_sec"])
        hyd["det_s"] = hyd_s["det_sec"]
    if allow_llm:
        hyd = custom_fp.hydrate_custom_parts(work_dir)
        llm_total += float(hyd["llm_s"])
        det_total += float(hyd["det_s"])
        if log:
            log_event(project_dir, f"HYDRATE custom={hyd['custom_built']} llm={hyd['llm_s']}s det={hyd['det_s']}s")

    renders_dir = work_dir / "board" / "renders"
    meta: dict = {}
    dt_emit = 0.0
    rep_pcb: dict = {}
    r_rep: dict = {}

    if not gaze:
        pcb_path, meta, dt_emit = pcb.emit_pcb(work_dir)
        rep_pcb = pcb.check_and_render(pcb_path, renders_dir, render=render)
        det_total += dt_emit + float(rep_pcb["det_drc_sec"]) + float(rep_pcb["det_render_sec"])
        if not rep_pcb["ok"]:
            raise RuntimeError(f"PCB DRC/render failed: {'; '.join(rep_pcb['errors'][:3])}")
        r_rep = route.route_pcb(pcb_path, render=render, stage_renders=False)
        if not r_rep["ok"]:
            raise RuntimeError(f"Routing failed: unconn={r_rep['unconnected']} errors={r_rep['errors'][:3]}")
        det_total += float(r_rep["det_route_sec"]) + float(r_rep["det_drc_sec"]) + float(r_rep.get("det_render_sec") or 0.0)
    else:
        gazer = AgentSession("GAZE", work_dir, transcript=project_dir / "chat_gaze.txt")
        for g_attempt in range(1, 3):
            pcb_path, meta, dt_emit = pcb.emit_pcb(work_dir)
            rep_pcb = pcb.check_and_render(pcb_path, renders_dir, render=render)
            det_total += dt_emit + float(rep_pcb["det_drc_sec"]) + float(rep_pcb["det_render_sec"])
            if log:
                log_event(project_dir, f"PCB ({meta['width_mm']}x{meta['height_mm']}mm) ok={rep_pcb['ok']} det_emit={dt_emit}s det_drc={rep_pcb['det_drc_sec']}s det_render={rep_pcb['det_render_sec']}s")
            if not rep_pcb["ok"]:
                raise RuntimeError(f"PCB DRC/render failed: {'; '.join(rep_pcb['errors'][:3])}")

            patch_holder: list[dict | None] = [None]
            gaze_sec = [0.0]
            def _gaze_gate() -> tuple[bool, str]:
                tg = time.monotonic()
                ok, msg, patch = gaze_placement(work_dir, renders_dir, session=gazer)
                gaze_sec[0] = round(time.monotonic() - tg, 2)
                patch_holder[0] = patch
                return ok, msg

            if speculative:
                g_ok, g_msg, r_rep_opt = speculate(_gaze_gate, lambda cancel: route.route_pcb(pcb_path, render=render, cancel=cancel, stage_renders=True))
            else:
                g_ok, g_msg = _gaze_gate()
                r_rep_opt = route.route_pcb(pcb_path, render=render, stage_renders=False) if g_ok else None
            llm_total += gaze_sec[0]

            if g_ok:
                r_rep = r_rep_opt or {}
                if not r_rep.get("ok"):
                    raise RuntimeError(f"Routing failed: {r_rep}")
                if r_rep.get("renders_stage") and pathlib.Path(r_rep["renders_stage"]).is_dir():
                    kicad_lib.atomic_swap_dir(pathlib.Path(r_rep["renders_stage"]), renders_dir)
                det_total += float(r_rep["det_route_sec"]) + float(r_rep["det_drc_sec"]) + float(r_rep.get("det_render_sec") or 0.0)
                if log:
                    log_event(project_dir, f"ROUTE ok=True tracks={r_rep['tracks']} vias={r_rep['vias']} det_route={r_rep['det_route_sec']}s det_drc={r_rep['det_drc_sec']}s det_render={r_rep.get('det_render_sec', 0.0)}s llm_gaze={gaze_sec[0]}s")
                break
            shutil.rmtree(work_dir / "board" / "_renders_routed", ignore_errors=True)
            if log:
                log_event(project_dir, f"GAZE attempt {g_attempt} (llm_gaze={gaze_sec[0]}s): {g_msg}")
            if g_attempt == 2 or not patch_holder[0]:
                raise RuntimeError(f"GAZE rejected placement: {g_msg}")
            pl_path = work_dir / "placement.json"
            pl = json.loads(pl_path.read_text(encoding="utf-8"))
            cand_pl = _merge_placement_patch(pl, patch_holder[0])
            idx = kicad_lib.index()
            circuit, items = pcb.load_design(work_dir, idx)
            try:
                board_cfg = {**(circuit.get("board") or {}), **((cand_pl.get("overrides") or {}).get("board") or {})}
                pcb.auto_place(items, board_cfg, cand_pl)
                pl_path.write_text(json.dumps(cand_pl, indent=2) + "\n", encoding="utf-8")
            except ValueError as exc:
                if log:
                    log_event(project_dir, f"GAZE override invalid: {exc}")
                tf = time.monotonic()
                rc_fix, out_fix = gazer.say(f"Your coordinate override failed placement validation:\n{exc}\nProvide a corrected JSON block that stays inside board bounds and avoids courtyard/hole overlaps.")
                llm_total += round(time.monotonic() - tf, 2)
                fix_patch = kicad_lib.extract_json_block(out_fix) if rc_fix == 0 else None
                if not fix_patch:
                    raise RuntimeError(f"GAZE invalid override: {exc}") from None
                cand2 = _merge_placement_patch(pl, fix_patch)
                board_cfg2 = {**(circuit.get("board") or {}), **((cand2.get("overrides") or {}).get("board") or {})}
                pcb.auto_place(items, board_cfg2, cand2)
                pl_path.write_text(json.dumps(cand2, indent=2) + "\n", encoding="utf-8")

    pkg = package.package_project(work_dir)
    det_total += float(pkg["det_pkg_sec"])
    if log:
        log_event(project_dir, f"PACKAGE zip={pkg['gerbers_zip']} bom={pkg['bom_rows']} cpl={pkg['cpl_rows']} det_pkg={pkg['det_pkg_sec']}s")
    return {
        "meta": meta, "hyd": hyd, "dt_emit": dt_emit, "rep_pcb": rep_pcb, "r_rep": r_rep, "pkg": pkg,
        "llm_sec": round(llm_total, 2), "det_sec": round(det_total, 2),
    }


def _run_downstream(project_dir: pathlib.Path, draft: pathlib.Path, *, speculative: bool) -> tuple[float, float]:
    res = build_board(project_dir, draft, gaze=True, speculative=speculative, render=True, rehydrate_stock=False, allow_llm=True, log=True)
    return res["llm_sec"], res["det_sec"]


def run_pipeline(
    project_dir: pathlib.Path,
    *,
    max_retries: int = 5,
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
    if pid_file.is_file():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _pid_alive(old_pid):
                raise RuntimeError(f"pipeline already running for {project_dir.name} (pid={old_pid})")
        except ValueError:
            pass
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
    import sim

    log_event(project_dir, f"START project={project_dir.name} rev={_git_rev()} sim={'on' if use_sim else 'off'} supplier={supplier or 'default'}")

    docs_fp = _dir_fingerprint(project_dir / "docs")
    draft = save_as_draft(project_dir)
    transcript = project_dir / "chat_design.txt"
    doer = AgentSession("DOER", draft, transcript=transcript)
    last_error = ""
    passed = False

    llm_design_total, det_design_total = 0.0, 0.0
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
        llm_turn = time.monotonic() - t0
        llm_design_total += llm_turn

        if docs_fp and _dir_fingerprint(draft / "docs") != docs_fp:
            last_error = "DOER modified read-only docs/ (PRODUCT_TRUTH.md is immutable)"
            log_event(project_dir, f"FAIL (llm={llm_turn:.1f}s): {last_error}")
            shutil.rmtree(draft / "docs", ignore_errors=True)
            shutil.copytree(project_dir / "docs", draft / "docs")
            continue

        t1 = time.monotonic()
        det_parts = det_sim = 0.0
        try:
            if check_fn is check_design:
                rep = sim.build_design(draft, use_sim=use_sim, resolve_parts=True, supplier=supplier)
                passed, reason = rep["ok"], rep["summary"]
                det_parts, det_sim = float(rep["det_parts_sec"]), float(rep["det_sim_sec"])
            else:
                passed, reason = check_fn(draft)
        except Exception as exc:
            passed, reason = False, f"CHECK crashed: {exc}"
        det_turn = time.monotonic() - t1
        det_design_total += det_turn
        timing = f"llm={llm_turn:.1f}s det={det_turn:.2f}s det_parts={det_parts:.2f}s det_sim={det_sim:.2f}s"
        if passed:
            log_event(project_dir, f"PASS ({timing}): {reason}")
            break
        last_error = reason
        log_event(project_dir, f"FAIL ({timing}): {reason}")

    if not passed:
        discard_draft(draft, keep_dir=project_dir / FAILED_DIR)
        log_event(project_dir, f"STOP failed after {max_retries} attempts; archived _draft/ to {FAILED_DIR}/ and kept saved files (llm_total={llm_design_total:.1f}s det_total={det_design_total:.1f}s).")
        return 1

    llm_down, det_down = 0.0, 0.0
    if run_full:
        try:
            llm_down, det_down = _run_downstream(project_dir, draft, speculative=speculative)
        except Exception as exc:
            discard_draft(draft, keep_dir=project_dir / FAILED_DIR)
            log_event(project_dir, f"STOP downstream failed: {exc} (llm_total={llm_design_total + llm_down:.1f}s det_total={det_design_total + det_down:.1f}s)")
            return 1

    accept_draft(project_dir, draft)
    log_event(project_dir, f"DONE saved in {time.monotonic() - t_start:.1f}s (llm_total={llm_design_total + llm_down:.1f}s det_total={det_design_total + det_down:.1f}s)")
    return 0


def verify_project(saved_project: pathlib.Path, *, use_sim: bool = True, render: bool = False) -> int:
    """Rung 1 deterministic real-circuit replay (0 API calls, 0 LLM calls) on a disposable copy."""
    import sim
    import watch

    src = saved_project.resolve()
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bg_verify_") as td:
        work = pathlib.Path(td) / src.name
        work.mkdir(parents=True)
        for fn in ("circuit.json", "parts.json"):
            p = src / fn
            if not p.is_file():
                print(f"VERIFY FAIL: missing {p}", file=sys.stderr)
                return 1
            shutil.copy2(p, work / fn)
        if (src / "placement.json").is_file():
            shutil.copy2(src / "placement.json", work / "placement.json")
        for rel in ("datasheets", "board/local.pretty", "board/models"):
            sp = src / rel
            if sp.is_dir():
                shutil.copytree(sp, work / rel)
        design = sim.build_design(work, use_sim=use_sim, resolve_parts=False)
        if not design["ok"]:
            print(f"VERIFY FAIL (design {design['det_sec']:.2f}s): {design['summary']}", file=sys.stderr)
            return 1
        try:
            res = build_board(work, work, gaze=False, speculative=False, render=render, rehydrate_stock=True, allow_llm=False, log=False)
        except Exception as exc:
            print(f"VERIFY FAIL (board): {exc}", file=sys.stderr)
            return 1
        pkg = res["pkg"]
        if not pkg.get("ok"):
            print(f"VERIFY FAIL (package): {pkg}", file=sys.stderr)
            return 1
        w = watch.inspect_board(work)
        fab_state = w["chain"]["fab"]["state"]
        if fab_state != "verified":
            print(f"VERIFY FAIL (watch fab={fab_state}): {w['chain']['fab']['detail']}", file=sys.stderr)
            return 1
        meta, r_rep = res["meta"], res["r_rep"]
        total_det = round(time.monotonic() - t0, 2)
        print(
            f"VERIFY PASS {src.name} ({meta['width_mm']}x{meta['height_mm']}mm): "
            f"sim={design['det_sim_sec']:.2f}s hyd={res['hyd']['det_s']}s emit={res['dt_emit']}s route={r_rep['det_route_sec']}s "
            f"drc={r_rep['det_drc_sec']}s pkg={pkg['det_pkg_sec']}s total_det={total_det}s "
            f"bom={pkg['bom_rows']} cpl={pkg['cpl_rows']} tracks={r_rep['tracks']} vias={r_rep['vias']} fab=verified"
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    kicad_lib.load_dotenv()
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "verify":
        vp = argparse.ArgumentParser(prog="pipeline.py verify", description="Rung 1 deterministic real-circuit replay")
        vp.add_argument("project", type=pathlib.Path, help="Saved project directory with circuit.json and parts.json")
        vp.add_argument("--no-sim", action="store_true", help="Skip ngspice simulation")
        vp.add_argument("--render", action="store_true", help="Export 3D/2D renders during replay")
        vargs = vp.parse_args(raw[1:])
        return verify_project(vargs.project, use_sim=not vargs.no_sim, render=vargs.render)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=pathlib.Path, help="Project directory")
    parser.add_argument("--max-retries", type=int, default=5, help="Max DO->CHECK retries")
    parser.add_argument("--no-sim", action="store_true", help="Skip ngspice electrical simulation")
    parser.add_argument("--supplier", choices=("digikey", "mouser"), default=None, help="Part supplier")
    parser.add_argument("--no-speculative", action="store_true", help="Wait for gates instead of charging ahead speculatively")
    parser.add_argument("--design-only", action="store_true", help="Stop after design, parts sourcing, and simulation")
    args = parser.parse_args(raw)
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
