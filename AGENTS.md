# Agent Instructions (`exp/simple-graph`)

## Mission
Build the leanest possible KiCad 11 + PCBWay hardware flow, validated across 6 real audio circuits:
1. `01_pedal_power` (9V guitar pedal power & buffer)
2. `02_overdrive` (1590B analog overdrive pedal)
3. `03_balanced_xlr` (rackmount balanced XLR line I/O)
4. `04_500_series` (API 500-series line driver / preamp front-end)
5. `05_daisy_seed` (Daisy Seed pedal carrier)
6. `06_teensy_audio` (Teensy 4.1 audio & MIDI board)

The 6 real circuits are the test. Do not treat mocked unit tests as proof of real behavior.

## Architecture
- **Dependency-driven parallel flow (no rigid waterfall stages):** `circuit.json` is pure electrical engineering intent (no supplier SKUs, no KiCad syntax). Once `circuit.json` exists, independent translators run in parallel:
  - `parts.py`: live supplier sourcing + datasheet fetch + immediate footprint, 3D model, and pin-map hydration whenever available.
  - `sim.py`: optional `ngspice` DC/AC electrical verification (`0.02s`).
  - Human-readable `.kicad_sch` is non-blocking and lives off the critical path.
- **Speculative execution:** Move downstream work forward when its inputs are ready; if an upstream check fails, cancel or discard speculative work and repair only what failed.

## Rules
- **Aggressively lean, zero fallbacks:** Keep every file as small as possible. Fail loudly on missing parts, bad parameters, or invalid states instead of adding silent fallback chains.
- **Fix every error before advancing:** Never ignore dropped parts, wrong values, wrong packages, or silent passes.
- **Always measure `llm` vs `det` time:** Log both LLM turn time and deterministic tool time on every run so optimizations are measured, not guessed.
- **Surgical repairs:** Fix only what failed and leave working parts and files untouched.
- **Owner authority:** A question or brainstorm is not permission to edit. Keep replies direct, plain, and honest.
- **Git & secrets:** Work only on `exp/simple-graph`; never touch `main`. No co-author or attribution footers in commits. Never read or print `.env` secrets.
