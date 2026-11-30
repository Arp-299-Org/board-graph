# Recipe: finish

Finish the identified board using its own rules, stack, output and review
requirements. Inspect the actual saved result.

## Workflow actions

| Job | Action | Verify with |
|---|---|---|
| Refill zones | `scripts/kicad_refill_zones.py` through `scripts/kicad_runner.py live` (or `kicad_lay.py` refill) before saving | Each copper layer: thermals, islands, necks, pours and return paths |
| Run DRC | `tools/kicad/invoke_kicad_cli.py pcb drc --format json --severity-all --schematic-parity --refill-zones` | Fresh report; findings, unconnected, parity, ignored tests and exclusion changes |
| Fix silkscreen readability | `scripts/kicad_silk_readability.py` or `scripts/kicad_edit.py move-text` | Readable beside each part, off pads and edges, both sides |
| Inspect layers and 3D | `board-graph render` (`tools/kicad/render_board_views.py`) | Per-layer PDFs/PNGs, no-pour views, and 3D top/bottom renders |
| Prepare verification reports | `board-graph verify-prepare` (`scripts/board_verify_prepare.py`) | Reports generated, stamped for freshness, and exclusions checked |
| Run board checks | `board-graph run-checks` (`scripts/run_board_checks.py`) | Clean `validate_board.py` summary recorded on the graph |
| Build quote / order package | `board-graph quote-package` (`scripts/board_quote_package.py`) and `scripts/kicad_package_production.py` | Gerbers, drill ZIP, IPC netlist, SMT BOM/CPL, and SHA-256 checksums |

For a multipage copper PDF, name the images by its layer bookmarks or page
labels: exports have come in more than one layer order.

## IPC reference text rehearsal

In KiCad 10.0.8, updating a reference's parent footprint through IPC changed
only that reference's text size on a disposable project; saving, undoing and
saving restored the board byte for byte. A separate 90-degree reference-text
rotation changed only that field's angle, and undo and save restored the board
byte for byte. Updating the Field object alone returned the requested value but
changed neither the live field nor the saved file. Query the actual board after
the commit and compare the saved file.

## Checks after

Run the identified project's applicable checks and compare them to the
baseline. Confirm the saved fills are current and inspect affected layers,
models, clearances and output files.

Keep the board with its matching project file and any project-named
`.kicad_dru` custom rules, and make its libraries available. Without the
associated rules KiCad can silently use defaults; unavailable libraries drop
footprint-library mismatch exclusions and change DRC results.

Use `--schematic-parity` on `pcb drc` whenever the matching schematic is
available. Check project exclusions before and after saving: DRC and save
rematch exclusions to markers, and a match depends on marker identity and
location.

**Refill before believing DRC.** A stale fill invents phantom errors, such as
vias shorting a ground pour at exactly 0.000 mm. `--refill-zones` refills in
memory, so it does not prove the saved fills are current; `--save-board`
writes the refilled board back, which changes the design. Always refill zones
in the editor (`scripts/kicad_refill_zones.py`) before saving copper or
footprint changes.

## Recover

- Restore from git and reload with `scripts/kicad_reload_board.py` if an editor
  holds unsaved or bad edits.
- If a refill hangs the editor, inspect with `scripts/linux_screen.py look`,
  wait, and report it before quitting anything.
