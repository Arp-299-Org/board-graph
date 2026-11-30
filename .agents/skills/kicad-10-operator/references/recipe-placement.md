# Recipe: placement

Place, rotate and flip footprints in the identified project. Placement
decisions and required approvals belong to the project owner (or delegated
autonomy through `autonomy.until`).

## Workflow actions

| Job | Action | Verify with |
|---|---|---|
| Sync footprints and nets from schematic | `board-graph sync-pcb` (`scripts/board_sync_pcb.py`) | Every schematic component has its intended footprint and netlist |
| Generate and attach 3D models | `board-graph make-step` (`scripts/board_make_step.py`) and `board-graph sync-models` (`scripts/board_sync_models.py`) | `python3 scripts/board_space.py` reports every part's Z height with no missing models |
| Snapshot placement and render | `board-graph placement-snapshot` (`scripts/board_placement_snapshot.py`) | `board/owner_placement.json`, silkscreen DRC preflight, and top/bottom 2D + 3D renders |
| Inspect clearances and courtyards | Inspect rendered PNGs and `board_context.py` / `kicad-cli pcb drc` | No courtyard overlaps, parts inside `Edge.Cuts`, connectors accessible |
| Exact footprint/text adjustments over IPC | `scripts/kicad_edit.py` (`move-text`, `list`) or offline `pcbnew` on a copy before routing | Saved X/Y, rotation, side, and `(model` lines preserved |

## What experienced designers do

Advice from KiCad forums and PCB design discussions, gathered in August 2026; not tested here.

- Start from the enclosure, mounting, controls and connectors; then the functional
  blocks, each arranged on its own, then bring the blocks together.
- Routing pain usually means weak placement. A routed board is no evidence that the
  placement was good.
- Decoupling capacitors at their power pins, with short returns and nearby ground vias.
- Good function is what looks good: short paths, few vias, consistent spacing and
  orientation. Tidying never overrides power, return paths or a datasheet.
- A first connected route is not the product: redo a local area that does not read cleanly.

## After every batch

Check pin 1, polarity, access, silkscreen readability, and the actual enclosure.

## Recover

- Restore the board from git with `git checkout -- <pcb>` and reload with
  `scripts/kicad_reload_board.py` if an open editor holds it.
- In KiCad 10.0.8, undoing a footprint move regenerated that footprint's
  Reference, Value, Datasheet and Description UUIDs on a disposable board,
  whereas a no-edit save preserved them. Recheck field IDs after undo; restored
  geometry alone is not a byte-identical restore.
