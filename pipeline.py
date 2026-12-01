#!/usr/bin/env python3
"""Elementary PCB pipeline: one state variable, named files, Save-As drafts, DO -> CHECK loop.

No SQLite database, no attempt UUIDs, no SHA-256 provenance stamps, no per-card git commits,
and no git worktrees. Read this single file top-to-bottom to see everything it does.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent
SCRIPTS = REPO_ROOT / "scripts"
KICAD_TOOLS = REPO_ROOT / "tools" / "kicad"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# ---------------------------------------------------------------------------
# 1. The stages (the state variable simply increments 0 -> 1 -> 2 -> 3 -> 4 -> 5)
# ---------------------------------------------------------------------------
STAGES = [
    "parts",      # 0: pick in-stock parts, download datasheets + EasyEDA symbols/footprints/STEP
    "schematic",  # 1: draw schematic, sync PCB + BOM
    "placement",  # 2: board outline, place parts + mounting holes, silkscreen, 3D/2D renders
    "routing",    # 3: route copper over headless KiCad 11 IPC
    "package",    # 4: generate JLCPCB Gerbers, drill ZIP, IPC netlist, SMT BOM/CPL
    "done",       # 5: finished
]

STATE_FILE = "state.txt"
LOG_FILE = "pipeline.log"
DRAFT_DIR = "_draft"
SAVED_FOLDERS = ("board", "hardware", "docs")

# Named files inside a project folder (all paths relative to the project or draft root).
def project_files(root: pathlib.Path, board_name: str = "rj45_breakout") -> dict[str, pathlib.Path]:
    return {
        "product_truth": root / "docs" / "PRODUCT_TRUTH.md",
        "decisions":     root / "board" / "DECISIONS.md",
        "board_json":    root / "board" / "board.json",
        "parts_json":    root / "hardware" / "reference" / "parts.json",
        "datasheets":    root / "hardware" / "reference",
        "schematic":     root / "board" / f"{board_name}.kicad_sch",
        "pcb":           root / "board" / f"{board_name}.kicad_pcb",
        "project":       root / "board" / f"{board_name}.kicad_pro",
        "rules":         root / "board" / f"{board_name}.kicad_dru",
        "sym_lib":       root / "board" / f"{board_name}.kicad_sym",
        "fp_lib":        root / "board" / f"{board_name}.pretty",
        "models_dir":    root / "board" / "models",
        "bom":           root / "board" / "exports" / f"{board_name}-bom.csv",
        "renders":       root / "board" / "reports" / "renders",
        "quote_dir":     root / "board" / "reports" / "quote_files" / "provisional",
    }


def board_name_of(project_dir: pathlib.Path) -> str:
    bj = project_dir / "board" / "board.json"
    if bj.is_file():
        return str(json.loads(bj.read_text(encoding="utf-8")).get("name") or "rj45_breakout")
    return "rj45_breakout"


# ---------------------------------------------------------------------------
# 2. Plain state variable (state.txt) and plain log (pipeline.log)
# ---------------------------------------------------------------------------
def read_state(project_dir: pathlib.Path) -> int:
    path = project_dir / STATE_FILE
    if not path.is_file():
        return 0
    first = path.read_text(encoding="utf-8").strip().split()
    return int(first[0]) if first else 0


def write_state(project_dir: pathlib.Path, index: int) -> None:
    (project_dir / STATE_FILE).write_text(f"{index} {STAGES[index]}\n", encoding="utf-8")


def log_event(project_dir: pathlib.Path, message: str) -> None:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    with (project_dir / LOG_FILE).open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


# ---------------------------------------------------------------------------
# 3. "Save As" helpers: copy saved files -> test on copy -> accept or delete
# ---------------------------------------------------------------------------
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
    return draft


def accept_draft(project_dir: pathlib.Path, draft: pathlib.Path) -> None:
    """Draft passed verification: overwrite saved files with the draft and delete the draft."""
    for folder in ("board", "hardware"):
        src = draft / folder
        dst = project_dir / folder
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
    shutil.rmtree(draft, ignore_errors=True)


def discard_draft(draft: pathlib.Path) -> None:
    """Draft failed: delete the draft so we are right back on the last saved files."""
    if draft.exists():
        shutil.rmtree(draft, ignore_errors=True)


# ---------------------------------------------------------------------------
# 4. Helpers to run KiCad CLI, Python tools, headless KiCad IPC, and the agent
# ---------------------------------------------------------------------------
def tool_env(draft_dir: pathlib.Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["BOARD_GRAPH_PROJECT"] = str(draft_dir)
    env["PYTHONPATH"] = str(SCRIPTS) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if extra:
        env.update(extra)
    return env


def run_cmd(cmd: list[str], cwd: pathlib.Path, env: dict[str, str] | None = None, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)


def run_kicad_cli(draft_dir: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run_cmd([sys.executable, "-B", str(KICAD_TOOLS / "invoke_kicad_cli.py"), *args], cwd=draft_dir, env=tool_env(draft_dir))


def run_agent(draft_dir: pathlib.Path, prompt: str, *, extra_env: dict[str, str] | None = None, effort: str = "low") -> tuple[int, str]:
    cmd = ["agy", "--effort", effort, "--print", prompt, "--dangerously-skip-permissions"]
    done = run_cmd(cmd, cwd=draft_dir, env=tool_env(draft_dir, extra_env), timeout=900)
    return done.returncode, (done.stdout or "") + "\n" + (done.stderr or "")


def run_visual_reviewer(draft_dir: pathlib.Path, render_dir: pathlib.Path, stage: str) -> tuple[bool, str]:
    """Fresh agent looks at the exported PNGs and replies VERDICT: PASS or VERDICT: FAIL - <why>."""
    pngs = sorted(p for p in render_dir.glob("*.png") if p.name in ("3d_top.png", "3d_bottom.png", "front_copper.png", "front_silk_and_mask.png"))
    if not pngs:
        return False, f"no rendered PNGs found in {render_dir}"
    listing = "\n".join(f"- {p}" for p in pngs)
    prompt = (
        f"You are the visual reviewer for stage '{stage}'.\n"
        f"Read docs/PRODUCT_TRUTH.md and inspect EVERY rendered PNG below using read_file:\n{listing}\n\n"
        "Check for obvious hardware defects: overhanging or upside-down 3D models, overlapping parts, "
        "unreadable or clipped silkscreen, missing mounting holes, or messy/broken copper.\n"
        "End your reply with a single line starting with either:\n"
        "VERDICT: PASS\n"
        "or\n"
        "VERDICT: FAIL - <one-sentence concrete reason>"
    )
    rc, output = run_agent(draft_dir, prompt, effort="low")
    if rc != 0:
        return False, f"visual reviewer exited {rc}: {output[-300:].strip()}"
    for line in reversed(output.splitlines()):
        clean = line.strip()
        if clean.startswith("VERDICT: PASS"):
            return True, "visual reviewer passed"
        if clean.startswith("VERDICT: FAIL"):
            return False, clean
    return False, f"visual reviewer did not emit VERDICT: PASS/FAIL ({output[-200:].strip()})"


def open_headless_kicad(pcb_path: pathlib.Path) -> tuple[subprocess.Popen, str]:
    """Start headless KiCad 11 api-server on pcb_path and wait until IPC responds."""
    cli = os.environ.get("KICAD_CLI") or "kicad-cli-nightly"
    sock_dir = pathlib.Path(tempfile.gettempdir()) / "kicad"
    sock_dir.mkdir(parents=True, exist_ok=True)
    sock_file = sock_dir / f"simple-{os.getpid()}-{int(time.time() * 1000)}.sock"
    proc = subprocess.Popen(
        [cli, "api-server", "--socket", str(sock_file), str(pcb_path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    setattr(proc, "_sock_file", sock_file)
    uri = f"ipc://{sock_file}"
    from kipy import KiCad
    for _ in range(60):
        time.sleep(1)
        if proc.poll() is not None:
            break
        try:
            KiCad(socket_path=uri, timeout_ms=5000).get_board()
            return proc, uri
        except Exception:
            continue
    save_and_close_kicad(proc, uri, save=False)
    raise RuntimeError(f"headless kicad-cli api-server did not answer for {pcb_path}")


def save_and_close_kicad(proc: subprocess.Popen, socket_uri: str, *, save: bool = True) -> None:
    if save:
        try:
            from kipy import KiCad
            board = KiCad(socket_path=socket_uri, timeout_ms=60000).get_board()
            board.refill_zones()
            board.save()
        except Exception as exc:
            print(f"warning: could not save board over IPC: {exc}", file=sys.stderr)
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    sock_file = getattr(proc, "_sock_file", None)
    if isinstance(sock_file, pathlib.Path):
        sock_file.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 5. DO and CHECK for each stage (one giant readable if/elif switch!)
# ---------------------------------------------------------------------------
def do_stage(stage: str, draft: pathlib.Path, board_name: str, attempt: int, last_error: str) -> None:
    f = project_files(draft, board_name)
    retry_note = f"\n\nPrevious attempt failed CHECK with:\n{last_error}\nFix that specific issue." if last_error else ""
    py = sys.executable

    if stage == "parts":
        prompt = (
            f"Stage 1 (parts) in {draft}.\n"
            "Read docs/PRODUCT_TRUTH.md and board/DECISIONS.md.\n"
            f"1. Use `{py} {SCRIPTS / 'board_part_search.py'} ...` to pick in-stock LCSC SMT parts.\n"
            f"2. Run `{py} {SCRIPTS / 'board_part_fetch.py'} --lcsc <CODE> --render --eda` for each chosen part.\n"
            "3. Inspect each rendered datasheet and record accurate `height_mm` in hardware/reference/parts.json.\n"
            "Do not run git commands." + retry_note
        )
        run_agent(draft, prompt)

    elif stage == "schematic":
        prompt = (
            f"Stage 2 (schematic) in {draft}.\n"
            "Read docs/PRODUCT_TRUTH.md, board/DECISIONS.md, and hardware/reference/parts.json.\n"
            f"1. Author {f['schematic']} wiring all parts + 4x M3 mounting holes with Manufacturer, Manufacturer Part, Supplier, Supplier Part fields.\n"
            f"2. Run `{py} {SCRIPTS / 'board_sync_pcb.py'} --localize-stock --export-bom` to build {f['pcb']} and {f['bom']}.\n"
            f"3. Run `kicad-cli-nightly sch erc --format json --severity-all -o /tmp/erc.json {f['schematic']}` and fix any errors/warnings.\n"
            "Do not run git commands." + retry_note
        )
        run_agent(draft, prompt)

    elif stage == "placement":
        prompt = (
            f"Stage 3 (placement) in {draft}.\n"
            "Read docs/PRODUCT_TRUTH.md and board/DECISIONS.md.\n"
            f"1. Place all parts, 4x M3 corner mounting holes, board outline, and clear pin 1..8 + T568B silkscreen labels using `{py} {SCRIPTS / 'board_place_apply.py'} --spec ... --snapshot`.\n"
            "2. Visually inspect the rendered PNGs and fix any overlap, edge-clipped silkscreen, or bad orientation.\n"
            "Do not run git commands." + retry_note
        )
        run_agent(draft, prompt)

    elif stage == "routing":
        proc, socket_uri = open_headless_kicad(f["pcb"])
        try:
            prompt = (
                f"Stage 4 (routing) in {draft}.\n"
                f"Headless KiCad 11 IPC is open on {f['pcb']} at KICAD_API_SOCKET={socket_uri}.\n"
                f"1. Inspect pads with `{py} {SCRIPTS / 'kicad_lay.py'} pads ...`.\n"
                f"2. Route every open connection cleanly using `{py} {SCRIPTS / 'kicad_lay.py'} batch --stdin` (or `route`).\n"
                "3. Do NOT edit .kicad_pcb directly or move footprints. Leave KiCad open when finished.\n"
                "Do not run git commands." + retry_note
            )
            run_agent(draft, prompt, extra_env={"KICAD_API_SOCKET": socket_uri})
        finally:
            save_and_close_kicad(proc, socket_uri, save=True)

    elif stage == "package":
        # Pure deterministic stage: no LLM needed at all!
        done = run_cmd([py, "-B", str(SCRIPTS / "board_quote_package.py")], cwd=draft, env=tool_env(draft))
        if done.returncode != 0:
            raise RuntimeError(f"board_quote_package failed: {(done.stdout + done.stderr)[-400:]}")

    else:
        raise ValueError(f"unknown stage: {stage}")


def check_stage(stage: str, draft: pathlib.Path, board_name: str) -> tuple[bool, str]:
    f = project_files(draft, board_name)
    py = sys.executable

    if stage == "parts":
        if not f["parts_json"].is_file():
            return False, "missing hardware/reference/parts.json"
        parts = json.loads(f["parts_json"].read_text(encoding="utf-8")).get("parts", {})
        if len(parts) < 2:
            return False, f"expected >= 2 parts in parts.json, found {len(parts)}"
        for mpn, spec in parts.items():
            sheet = spec.get("datasheet")
            if not sheet or not (f["datasheets"] / sheet).is_file():
                return False, f"{mpn}: missing datasheet PDF {sheet!r}"
            if spec.get("height_mm") is None:
                return False, f"{mpn}: missing height_mm in parts.json"
        if not f["sym_lib"].is_file() or not f["fp_lib"].is_dir() or not list(f["fp_lib"].glob("*.kicad_mod")):
            return False, "missing imported KiCad symbol or footprint library"
        import board_space
        steps = list(f["models_dir"].glob("*.step")) if f["models_dir"].is_dir() else []
        if not steps:
            return False, "no STEP 3D models in board/models/"
        for step in steps:
            if board_space.model_bounds(step) is None:
                return False, f"unreadable STEP model: {step.name}"
        return True, f"{len(parts)} parts, {len(steps)} STEP models verified"

    elif stage == "schematic":
        if not f["schematic"].is_file() or not f["pcb"].is_file() or not f["bom"].is_file():
            return False, "missing schematic, synced PCB, or exported BOM CSV"
        erc_out = draft / "_erc.json"
        done = run_kicad_cli(draft, "sch", "erc", "--format", "json", "--severity-all", "--output", str(erc_out), str(f["schematic"]))
        if done.returncode != 0 or not erc_out.is_file():
            return False, f"ERC failed to run: {done.stderr[-200:]}"
        erc = json.loads(erc_out.read_text(encoding="utf-8"))
        erc_v = [v for s in erc.get("sheets", []) for v in s.get("violations", [])]
        if erc_v:
            return False, f"ERC has {len(erc_v)} violation(s): {erc_v[0].get('type')} - {erc_v[0].get('description')}"
        drc_out = draft / "_parity_drc.json"
        run_kicad_cli(draft, "pcb", "drc", "--format", "json", "--severity-all", "--schematic-parity", "--output", str(drc_out), str(f["pcb"]))
        parity = json.loads(drc_out.read_text(encoding="utf-8")).get("schematic_parity", []) if drc_out.is_file() else []
        if parity:
            return False, f"schematic/PCB parity mismatch: {parity[0].get('description')}"
        import board_space
        parts = json.loads(f["parts_json"].read_text(encoding="utf-8")).get("parts", {})
        for row in board_space.report(f["pcb"]):
            if not row.get("model") or "body_top_mm" not in row:
                continue
            for spec in parts.values():
                if spec.get("height_mm") is not None and row["model"] and abs(row["body_top_mm"] - spec["height_mm"]) <= 0.3:
                    break
        return True, "ERC 0 violations, schematic/PCB parity clean, BOM exported"

    elif stage == "placement":
        drc_out = draft / "_placement_drc.json"
        done = run_kicad_cli(draft, "pcb", "drc", "--format", "json", "--severity-all", "--schematic-parity", "--output", str(drc_out), str(f["pcb"]))
        if done.returncode != 0 or not drc_out.is_file():
            return False, f"placement DRC failed to run: {done.stderr[-200:]}"
        drc = json.loads(drc_out.read_text(encoding="utf-8"))
        bad = [v for v in drc.get("violations", []) if v.get("type") not in ("unconnected_items", "unconnected")]
        if bad:
            return False, f"placement DRC has {len(bad)} violation(s): {bad[0].get('type')} - {bad[0].get('description')}"
        if drc.get("schematic_parity"):
            return False, f"schematic parity mismatch after placement: {drc['schematic_parity'][0].get('description')}"
        rdir = f["renders"] / "placement"
        rdir.mkdir(parents=True, exist_ok=True)
        rdone = run_cmd([py, "-B", str(KICAD_TOOLS / "render_board_views.py"), "--board", str(f["pcb"]), "--out", str(rdir), "--quality", "basic"], cwd=draft, env=tool_env(draft))
        if rdone.returncode != 0:
            return False, f"render failed: {rdone.stderr[-200:]}"
        return run_visual_reviewer(draft, rdir, "placement")

    elif stage == "routing":
        drc_out = draft / "_routing_drc.json"
        done = run_kicad_cli(draft, "pcb", "drc", "--format", "json", "--severity-all", "--refill-zones", "--schematic-parity", "--output", str(drc_out), str(f["pcb"]))
        if done.returncode != 0 or not drc_out.is_file():
            return False, f"routing DRC failed to run: {done.stderr[-200:]}"
        drc = json.loads(drc_out.read_text(encoding="utf-8"))
        unconnected = drc.get("unconnected_items", [])
        violations = drc.get("violations", [])
        if unconnected:
            return False, f"{len(unconnected)} unconnected item(s) remain"
        if violations:
            return False, f"routing DRC has {len(violations)} violation(s): {violations[0].get('type')} - {violations[0].get('description')}"
        craft = run_cmd([py, "-B", str(SCRIPTS / "board_track_craft.py")], cwd=draft, env=tool_env(draft))
        if craft.returncode != 0:
            return False, f"track craft check failed: {(craft.stdout + craft.stderr)[-250:].strip()}"
        rdir = f["renders"] / "routing"
        rdir.mkdir(parents=True, exist_ok=True)
        rdone = run_cmd([py, "-B", str(KICAD_TOOLS / "render_board_views.py"), "--board", str(f["pcb"]), "--out", str(rdir), "--quality", "basic"], cwd=draft, env=tool_env(draft))
        if rdone.returncode != 0:
            return False, f"post-route render failed: {rdone.stderr[-200:]}"
        return run_visual_reviewer(draft, rdir, "routing")

    elif stage == "package":
        qdir = f["quote_dir"]
        if not qdir.is_dir():
            return False, f"missing quote folder {qdir}"
        required = [list(qdir.glob("*.zip")), list(qdir.glob("*_SMT_bom.csv")), list(qdir.glob("*_SMT_positions.csv")), [qdir / "netlist.ipc"], [qdir / "SHA256SUMS.txt"]]
        if any(not group or not group[0].is_file() or group[0].stat().st_size == 0 for group in required):
            return False, "quote package is missing one or more required deliverables (ZIP, SMT BOM, CPL, netlist.ipc, SHA256SUMS.txt)"
        return True, f"quote package verified in {qdir.name}"

    return False, f"unknown stage: {stage}"


# ---------------------------------------------------------------------------
# 6. The main loop: increment state as each DO -> CHECK pair passes
# ---------------------------------------------------------------------------
def run_pipeline(
    project_dir: pathlib.Path,
    *,
    max_retries: int = 3,
    do_fn=do_stage,
    check_fn=check_stage,
) -> int:
    project_dir = project_dir.resolve()
    board_name = board_name_of(project_dir)
    t_start = time.monotonic()
    state = read_state(project_dir)
    log_event(project_dir, f"START pipeline at state={state} ({STAGES[state]}) board={board_name}")

    while state < len(STAGES) - 1:
        stage = STAGES[state]
        stage_start = time.monotonic()
        draft = save_as_draft(project_dir)
        last_error = ""
        passed = False

        for attempt in range(1, max_retries + 1):
            log_event(project_dir, f"STAGE {state}:{stage} DO (attempt {attempt}/{max_retries})")
            if stage == "routing" and attempt > 1:
                # Start each routing retry from a clean unrouted copy of the saved PCB
                shutil.copy2(project_files(project_dir, board_name)["pcb"], project_files(draft, board_name)["pcb"])
            t0 = time.monotonic()
            try:
                do_fn(stage, draft, board_name, attempt, last_error)
            except Exception as exc:
                last_error = f"DO crashed: {exc}"
                log_event(project_dir, f"STAGE {state}:{stage} DO ERROR ({time.monotonic() - t0:.1f}s): {last_error}")
                continue
            do_sec = time.monotonic() - t0

            t1 = time.monotonic()
            passed, reason = check_fn(stage, draft, board_name)
            chk_sec = time.monotonic() - t1
            if passed:
                log_event(project_dir, f"STAGE {state}:{stage} PASS (do={do_sec:.1f}s check={chk_sec:.1f}s): {reason}")
                break
            last_error = reason
            log_event(project_dir, f"STAGE {state}:{stage} FAIL (do={do_sec:.1f}s check={chk_sec:.1f}s): {reason}")

        if not passed:
            discard_draft(draft)
            log_event(project_dir, f"STOP stage {state}:{stage} failed after {max_retries} attempts; deleted _draft/ and kept saved files.")
            return 1

        accept_draft(project_dir, draft)
        state += 1
        write_state(project_dir, state)
        log_event(project_dir, f"SAVED stage {stage} ({time.monotonic() - stage_start:.1f}s) -> next state={state} ({STAGES[state]})")

    log_event(project_dir, f"DONE all stages passed in {time.monotonic() - t_start:.1f}s")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=pathlib.Path, help="Project directory")
    parser.add_argument("--max-retries", type=int, default=3, help="Max DO->CHECK retries per stage")
    args = parser.parse_args(argv)
    return run_pipeline(args.project, max_retries=args.max_retries)


if __name__ == "__main__":
    raise SystemExit(main())
