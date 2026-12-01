# Simple Board Pipeline (`exp/simple-graph`)

Minimal 5-stage PCB pipeline stripped down to only what was used to build the RJ45 breakout board from a blank project folder:

- `pipeline.py`: Single-file orchestrator (`parts -> schematic -> placement -> routing -> package -> done`) using a plain `state.txt` file, Save-As `_draft/` copies, and persistent per-stage `DOER` / `REVIEWER` `agy` sessions.
- `test_pipeline.py`: Offline unit tests for state transitions, Save-As draft accept/discard, and retries.
- `scripts/` (29 files) and `tools/kicad/` (4 files): The KiCad 11 and LCSC helper tools called by `pipeline.py` (part search/fetch, schematic-to-PCB sync, placement apply, KiCad 11 IPC routing, 3D bounds, track craft, PNG rendering, and Gerber/BOM/CPL packaging).

## Running

```bash
python3 pipeline.py /path/to/board-project
```

Run unit tests:

```bash
python3 -m unittest test_pipeline.py
```
