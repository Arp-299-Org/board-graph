---
name: hardware-contracts
description: Runbook for editing DigiKey/Mouser API clients, KiCad 11 CLI/IPC/S-expr, STEP models, ngspice decks, or PCBWay fabrication exports. Enforces primary-source probing and single-source contract sync.
---

# Hardware Contracts Runbook

Use this sequence before changing any external API, CAD format, or fabrication export:

1. **Probe the Primary Source First:**
   - **Supplier APIs (DigiKey/Mouser):** Dump 1 full raw JSON `Part` object live before writing or changing parsers/filters. Never assume attributes exist or URLs return `%PDF-` bytes without checking `Content-Type` and magic bytes.
   - **KiCad 11 CLI / IPC:** Run `kicad-cli <subcmd> --help` and inspect a real `.kicad_mod` or `.kicad_pcb` S-expression before changing flags, pad rotations, or layer names.
   - **STEP / 3D:** Remember KiCad 2D is `+Y` down and STEP 3D is `+Y` up (`flip_y=True`).
   - **PCBWay Fab:** Verify Gerber, Excellon drill, and SMT CPL share `--use-drill-file-origin` / `--drill-origin plot` and that every BOM `smt` ref appears in CPL.
2. **Keep Contracts Single-Source in `kicad_lib.py`:**
   - Update `PART_TYPES`, `_PIN_ALIASES`, `HOLE_SPECS`, `is_buildable()`, or `format_doer_contract()` in `kicad_lib.py` rather than duplicating tables in `parts.py`, `sim.py`, `pcb.py`, or prose prompts.
   - Verify polarity parity between `kicad_lib._PIN_ALIASES` and `sim.compile_spice()` (`diode`/`led` ALWAYS semantic `A`/`K`).
3. **Record Verified Findings:**
   - Add any newly discovered API quirk, CLI flag, or format invariant to `README.md` under `Live-Verified Findings`.
4. **Verify Live:**
   - Run Rung 0 (`test_pipeline.py`) + Rung 1 (`pipeline.py verify`) or Rung 2 canary before claiming the boundary works.
