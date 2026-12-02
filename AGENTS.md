# Agent Instructions (`exp/simple-graph`)

## Mission & Ground Truth
Build the leanest KiCad 11 + PCBWay hardware flow, validated on 6 real audio circuits:
1. `01_pedal_power` (9V guitar pedal power & buffer)
2. `02_overdrive` (1590B analog overdrive pedal)
3. `03_balanced_xlr` (rackmount balanced XLR line I/O)
4. `04_500_series` (API 500-series line driver / preamp front-end)
5. `05_daisy_seed` (Daisy Seed pedal carrier)
6. `06_teensy_audio` (Teensy 4.1 audio & MIDI board)

The 6 real circuits are the truth. Mocked unit tests prove code invariants only, never real CAD, API, or fabrication behavior.

## Architecture
`circuit.json` (pure EE intent: no supplier SKUs, no KiCad syntax) -> parallel `parts.py` + `sim.py` -> `custom_fp.py` -> `pcb.py` -> speculative `GAZE` || `route.py` -> `package.py` -> `watch.py`.

## Cognitive Gates (Before Proposing or Editing)
1. **Primary-Source First:** Before proposing a fix or editing code for DigiKey, Mouser, KiCad 11, STEP, ngspice, PCBWay, or any `STOP`/`FAIL` run, inspect the raw failing artifact (`chat_*.txt`, `circuit.json`, `parts.json`, `drc*.json`, real payload, or CLI `--help`). Never diagnose or propose a fix from a 1-line error summary.
2. **Subtractive Root-Cause First (Anti-Patch):** Name the broken invariant, which module owns the wrong responsibility, sibling files with the same flaw, and what brittle branch or lookup table can be deleted or unified. Check whether the premise itself is broken before building machinery around it. "Surgical" means minimal edits at the structural cause, never layering regexes or exceptions. Never cut working code without reading it and proving the invariant still holds.
3. **2nd/3rd-Order Trace:** Check concurrent workers (`speculate`, threads), live observers (`watch.py`), `_draft/` atomicity, and downstream consumers before committing.
4. **Single Source of Truth, Zero Fallbacks:** Part types, pin aliases, buildability predicates, and geometry rules live ONCE in `kicad_lib.py` and generate runtime prompts (`DOER`/`GAZE`/`CUSTOM_FP`). Fail loudly; never silently demote or fabricate physical data.

## 4-Rung Verification Ladder
- **Rung 0 (`<1s`):** `python3 -m unittest test_pipeline.py` (contract sync + parser/boundary invariants). Always required.
- **Rung 1 (`~10s`, 0 API/LLM):** `python3 pipeline.py verify <saved_project>` (disposable real-circuit replay: `sim -> hydrate -> pcb -> route -> package -> watch` on live KiCad 11 + `ngspice`). Mandatory for CAD, router, sim, packager, or watch edits.
- **Rung 2 (1 live canary board):** Mandatory before any 6-board run and for sourcing or prompt edits.
- **Rung 3 (All 6 circuits):** Required before claiming a pipeline milestone done.

## Operational Rules
- **Honest receipts:** Report exact rung passed, measured `llm` vs `det` seconds, and what was NOT tested.
- **Fix every error before advancing:** Never ignore dropped parts, wrong values, wrong packages, or silent passes.
- **Owner authority:** A question or audit is not permission to edit. Keep replies direct, plain, and honest.
- **Git & secrets:** Work only on `exp/simple-graph`; never touch `main`. No co-author or attribution footers in commits. Never read or print `.env` secrets.
