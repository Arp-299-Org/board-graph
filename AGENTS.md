# Agent Instructions (`exp/simple-graph`)

## Mission
Build the leanest possible KiCad 11 + PCBWay PCB pipeline by hardening **one stage at a time** across 6 real audio circuits:
1. `01_pedal_power` (9V guitar pedal power & buffer)
2. `02_overdrive` (1590B analog overdrive pedal)
3. `03_balanced_xlr` (rackmount balanced XLR line I/O)
4. `04_500_series` (API 500-series line driver / preamp front-end)
5. `05_daisy_seed` (Daisy Seed pedal carrier)
6. `06_teensy_audio` (Teensy 4.1 audio & MIDI board)

The 6 real circuits are the test. Do not treat mocked unit tests as proof of real behavior.

## Rules Learned So Far
- **Aggressively lean, zero fallbacks:** Keep every stage as small as possible. Fail loudly on missing parts, bad parameters, or invalid states instead of adding silent fallback chains or downstream verification bureaucracy.
- **Fix every error before moving on:** Never advance to the next stage while any circuit has dropped parts, wrong values, or silent passes.
- **Always measure `llm` vs `det` time:** Log both LLM turn time and deterministic tool time on every run so optimizations are measured, not guessed.
- **Respect stage boundaries:** Stage 1 (`parts`) verifies real in-stock parts only (MPN, SKU, `smt`/`tht`/`module`, datasheet). Footprints and `.step` 3D models belong at layout, not Stage 1.
- **Surgical repairs:** Fix only what failed and leave working parts and files untouched.
- **Owner authority:** A question or brainstorm is not permission to edit. Keep replies direct, plain, and honest.
- **Git & secrets:** Work only on `exp/simple-graph`; never touch `main`. No co-author or attribution footers in commits. Never read or print `.env` secrets.
