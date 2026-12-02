# Board Graph (`exp/simple-graph`)

Lean, dependency-driven KiCad 11 + PCBWay hardware flow validated against 6 real audio circuits.

## Files
- `pipeline.py`: Save-As `_draft/` runner with persistent `agy` sessions (`DOER`, `GAZE`), speculative `GAZE || route`, `llm` vs `det` timing, and `verify` deterministic Rung 1 replay.
- `kicad_lib.py`: Single-source `PART_TYPES`, `_PIN_ALIASES`, `HOLE_SPECS`, `is_buildable()`, `format_doer_contract()`, S-expr AST (`parse_sexp`/`dump_sexp`), KiCad CLI/DRC/render core, and local footprint/STEP index.
- `parts.py`: DigiKey v4 + Mouser v1 parallel sourcing (`--supplier digikey|mouser`), shared search/PDF caches, redirect PDF unwrapping, and buildability-aware candidate ranking.
- `sim.py`: Netlist sanity check + optional `ngspice` DC/AC simulation + parallel `parts.py` build (`sim.py build <project> [--no-sim]`).
- `custom_fp.py`: Custom KiCad 11 `.kicad_mod` + ASCII ISO-10303-21 `.step` solid generator and datasheet hydrator for non-stock parts.
- `pcb.py`: Deterministic KiCad 11 `.kicad_pcb` emitter, occupied-box auto-placer, DRC checker, and parallel 3D/2D renderer.
- `route.py`: Deterministic 2-layer octilinear A* grid router (`0.125mm`) + solid `B.Cu` `GND` pour over headless KiCad 11 IPC (`kipy`) + `drc --refill-zones` verifier.
- `package.py`: Deterministic PCBWay fabrication packager (Gerbers + drill ZIP, BOM CSV, SMT CPL CSV, IPC-D-356 netlist, `SHA256SUMS.txt`).
- `watch.py`: Minimal zero-stale live observability dashboard reading OS `pipeline.pid` and hash/lineage-verified circuit artifacts.
- `test_pipeline.py`: Offline unit, single-source contract-sync, and cross-module boundary tests (Rung 0).

## Usage
```bash
python3 pipeline.py /path/to/project [--supplier digikey|mouser] [--no-sim] [--no-speculative] [--design-only]
python3 pipeline.py verify /path/to/saved_project    # Rung 1 deterministic real-circuit replay (0 API/LLM)
python3 sim.py build /path/to/project [--no-sim]     # parallel sim + parts on existing circuit.json
python3 watch.py /path/to/bench_root --port 8001     # live zero-stale truth dashboard
```

## Live-Verified Findings
- **DigiKey v4 API:**
  - `StatusFilter: [{"Id": "0"}]` selects Active parts; `MarketPlaceFilter: "ExcludeMarketPlace"` restricts to real DigiKey stock.
  - Leaf `CategoryFilter` IDs (`CATS` in `parts.py`) unlock `FilterOptions.ParametricFilters` and `ParameterFilterRequest`; category menus cache in `.dk_filters_cache.json`.
  - Film capacitors (`cat="film"`, `62`) use `"Voltage Rating - DC"`. DigiKey indexes `100nF` as `0.1uF`, `1/4 inch` as `6.35mm`, and resistors as exact `"220 Ohms"` / `"10 kOhms"`.
  - `type="ic"` omits `cat` so non-opamp ICs search all DigiKey categories. TI redirect URLs (`gotoUrl=...`) unwrap cleanly to direct PDFs.
  - `max_workers=3` with 1 cached OAuth token, search cache (`.parts_search_cache.json`), and PDF cache (`.parts_pdf_cache/`) keeps 6 boards under ~5% of the `1,000 req/day` free tier.
- **Mouser v1/v2 API:**
  - No server-side parametric filters; `ProductAttributes` returns only Packaging and Standard Pack Qty on most parts; `www.mouser.com` datasheet URLs return bot-gated HTML (0% direct PDFs).
  - `/api/v1/search/partnumber` batches up to 10 pipe-delimited MPNs per call (`partSearchOptions: "BeginsWith"`), and `records=50` maximizes description hits (`6.3x11mm`, `LS 5mm`, `SOT-223-4`, `SOT223`).
- **KiCad 11 (`10.99.0`) & STEP:**
  - S-expr AST (`parse_sexp`/`dump_sexp`) avoids regex corruption; every embedded footprint needs regenerated pad UUIDs and absolute pad rotation `(old_rot + fp_rot) % 360`.
  - KiCad 2D uses `+Y` down while STEP 3D uses `+Y` up (`flip_y=True` in `write_box_step`).
  - `kicad-cli pcb drc` stamps `pcb_sha256` into `drc*.json`, allowing `package.py` to skip redundant DRC when `.kicad_pcb` is unchanged.
- **PCBWay & `ngspice-42`:**
  - Gerbers (`--use-drill-file-origin`), drill (`--drill-origin plot`), and SMT CPL (`--use-drill-file-origin --smd-only --exclude-fp-th`) share one origin; BOM uses comma-separated designators.
  - `ngspice` uses a non-loading `Bclamp` op-amp subcircuit and runs DC bias + AC `20 Hz - 20 kHz` sweeps in `0.01s - 0.05s`.
  - Bourns `PTV09A-1/4/5/6` maps to `Potentiometer_Bourns_PTV09A-1_Single_Vertical` and `PTV09A-2/3/7/8` maps to `Potentiometer_Bourns_PTV09A-2_Single_Horizontal` (verified against Bourns `ptv09.pdf`); Alpha `RD901F-40` is vertical and `RD901F-20` is horizontal.
  - Mouser descriptions use shorthand (`470R`, `10K`, `500K`), omit units on some parts, and match `16V` against `160V`; passive/pot filters fail closed and bound `cap_elec` over-voltage.
  - `kicad-cli pcb export pos --exclude-fp-th` drops `(attr smd)` footprints that contain `np_thru_hole` locating pegs (SMT connectors); `package.py` uses `--smd-only --exclude-dnp` plus BOM `smt_refs` verification.
