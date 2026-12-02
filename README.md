# Board Graph (`exp/simple-graph`)

Lean, dependency-driven KiCad 11 + PCBWay hardware flow validated against 6 real audio circuits.

## Files
- `pipeline.py`: Save-As `_draft/` runner with persistent `agy` session, retry loop, and `llm` vs `det` timing.
- `parts.py`: DigiKey v4 + Mouser v1 parallel sourcing (`--supplier digikey|mouser`) with hydration-aware candidate ranking, stdlib only.
- `kicad_lib.py`: Local KiCad footprint + `.step` 3D model index and deterministic `footprint` / `model_3d` / `pin_map` hydrator, stdlib only.
- `custom_fp.py`: Custom KiCad 11 `.kicad_mod` + ASCII ISO-10303-21 `.step` solid generator and datasheet hydrator for non-stock parts.
- `pcb.py`: Deterministic KiCad 11 `.kicad_pcb` emitter, courtyard-aware auto-placer, DRC checker, and parallel 3D/2D renderer, stdlib only.
- `route.py`: Deterministic 2-layer octilinear A* grid router + solid `B.Cu` `GND` pour over headless KiCad 11 IPC (`kipy`) + `drc --refill-zones` verifier.
- `package.py`: Deterministic PCBWay fabrication packager (Gerbers + drill ZIP, BOM CSV, CPL CSV, IPC-D-356 netlist, `SHA256SUMS.txt`).
- `sim.py`: Netlist sanity check + optional `ngspice` DC/AC simulation + parallel `parts.py` build (`sim.py build <project> [--no-sim]`).
- `test_pipeline.py`: Offline unit tests for draft handling, retry loop, DigiKey parsers/cache, and SPICE compilation.

## Usage
```bash
python3 pipeline.py /path/to/project          # full LLM -> parallel sim + parts loop
python3 pipeline.py /path/to/project --no-sim # skip ngspice verification
python3 sim.py build /path/to/project         # deterministic parallel sim + parts on existing circuit.json
```

## Live-Verified Findings
- **DigiKey v4 API:**
  - `StatusFilter: [{"Id": "0"}]` selects Active parts (string `"Active"` returns 0).
  - `MarketPlaceFilter: "ExcludeMarketPlace"` restricts to real DigiKey stock.
  - Leaf `CategoryFilter` IDs (`CATS` in `parts.py`) unlock `FilterOptions.ParametricFilters` and `ParameterFilterRequest`.
  - Category filter menus are cached on disk in `.dk_filters_cache.json` so parametric searches make 1 HTTP call instead of 2.
  - Film capacitors (`cat="film"`, `62`) use `"Voltage Rating - DC"` (not `"Voltage - Rated"`).
  - DigiKey indexes `100nF` as `0.1uF`, `1/4 inch` as `6.35mm`, and resistors as exact `"220 Ohms"` / `"10 kOhms"`.
  - PCB-mount electromechanicals require `"Mounting Type": "Through Hole"` so solder-lug `panel_only` parts are rejected.
  - `max_workers=3` with 1 cached OAuth token and 5xx retry prevents DigiKey `HTTP 500` bursts; daily `HTTP 429` (`1,000 req/day` free tier) fails fast with reset time.
- **Electrical simulation (`ngspice`):**
  - Compiles `circuit.json` directly to SPICE and runs DC bias + AC `20 Hz - 20 kHz` sweeps in `0.01s - 0.02s` in parallel with part sourcing.
