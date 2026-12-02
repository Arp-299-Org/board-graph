# Simple PCB Pipeline (`exp/simple-graph`)

Minimal 5-stage KiCad 11 + PCBWay pipeline built and stripped one stage at a time against 6 real audio hardware circuits.

## Files
- `pipeline.py`: Single-file 5-stage orchestrator (`parts -> schematic -> placement -> routing -> package -> done`) using `state.txt`, Save-As `_draft/` copies, and per-stage `DOER` / `REVIEWER` `agy` sessions.
- `parts.py`: Stage 1 DigiKey v4 parametric + parallel batch sourcing engine (`~234` lines, stdlib only).
- `scripts/` and `tools/kicad/`: Existing KiCad 11 helpers (to be slimmed down stage by stage).

## What We Verified So Far

### Stage 1 (`parts`): 6/6 Audio Circuits Passing
- **Live DigiKey v4 API facts (verified against production, not guessed):**
  - `StatusFilter: [{"Id": "0"}]` selects Active parts (string `"Active"` returns 0).
  - `MarketPlaceFilter: "ExcludeMarketPlace"` restricts to real DigiKey stock.
  - Leaf `CategoryFilter` IDs (`CATS` in `parts.py`) unlock `FilterOptions.ParametricFilters` and `ParameterFilterRequest` (for example, `cat="pot"` (`84`) excludes trimpots).
  - DigiKey indexes `100nF` as `0.1uF` and `1/4 inch` as `6.35mm`.
  - Resistors require exact unit values (`"Resistance": "220 Ohms"`, never bare `"220"`, which matches `220 kOhms`).
  - PCB-mount electromechanicals (pots, switches, jacks, XLRs, encoders) require `"Mounting Type": "Through Hole"` so solder-lug `panel_only` parts are rejected.
  - `max_workers=3` with 1 cached OAuth token and 5xx retry prevents DigiKey `HTTP 500` bursts when running 6 boards in parallel.
  - `parts.py check` is fail-closed on non-empty `unresolved` errors and invalid `assembly` values.
- **Measured Stage 1 performance:** `47s` to `136s` per board (`det` ~13s to 35s, `llm` ~33s to 61s), `136.7s` total wall time for all 6 boards in parallel (88/88 verified parts, 0 dropped parts).

## Next Frontier (Not Yet Hardened)
- **Stage 2 (`schematic`):** Clean KiCad 11 schematics + ERC across all 6 audio circuits, then strip unused sync/BOM code.
- **Stage 3 (`placement`):** Footprints + `.step` 3D models (including audio electromechanicals missing from `kicad-nightly-packages3d`) + 3D/2D visual review.
- **Stage 4 (`routing`):** Clean copper over headless KiCad 11 IPC.
- **Stage 5 (`package`):** PCBWay Gerbers, drill ZIP, BOM, and CPL.
