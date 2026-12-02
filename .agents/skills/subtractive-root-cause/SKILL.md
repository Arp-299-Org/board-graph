---
name: subtractive-root-cause
description: Runbook for bug fixes, DRC/routing/sourcing failures, or refactors in board-graph. Enforces primary-source inspection, invariant diagnosis, cross-module blast-radius tracing, and subtractive fixes over symptom patches.
---

# Subtractive Root-Cause Runbook

Use this sequence before proposing a fix or calling `edit_file` on any bug fix or refactor:

1. **Reproduce & Inspect Raw Reality:**
   - Read the exact failing file, log, HTTP response, or `drc*.json` bytes. Never guess what failed from a summary.
2. **Name the Broken Invariant & Wrong Owner:**
   - State in one sentence what invariant broke, which module owns the wrong responsibility, and whether the premise itself is broken before adding machinery or lookup tables.
3. **Trace Sibling Files Across the Chain:**
   - Check every module in `circuit -> parts/sim -> custom_fp -> pcb -> route -> package -> watch` plus runtime prompts (`DOER`, `GAZE`, `CUSTOM_FP`) for the same flaw.
4. **Subtract Before Adding:**
   - Prefer deleting a loophole, unifying a duplicate helper in `kicad_lib.py`, or generating prompts from code constants over adding an `if` guard or fallback.
   - Never cut working code without reading it and proving the invariant is preserved elsewhere.
5. **Check 2nd/3rd-Order Effects:**
   - Verify impact on `speculate()`, thread pools, `_draft/` rollback/commit atomicity, and `watch.py` freshness.
6. **Verify at the Right Rung:**
   - Rung 0 (`unittest test_pipeline.py`) always.
   - Rung 1 (`pipeline.py verify <saved_project>`) for CAD, router, sim, packager, or watch edits.
   - Rung 2 (1 live canary board) for sourcing or runtime prompt edits.
