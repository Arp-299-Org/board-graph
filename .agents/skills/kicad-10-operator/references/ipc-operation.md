# KiCad 11 Headless IPC operation

## The routes

Use these methods only when they are within the owner's chosen workflow.
Choose a method for the task and pair it with checks for what it misses.

| Route | Best use | Misses, and what covers it |
|---|---|---|
| Saved files read as s-expressions | Read saved-state questions when useful | Unsaved edits: inspect the editor, or use IPC `get_as_string` if allowed. How it looks: `scripts/kicad_render_look.py` |
| Guarded schematic edit | Repeated or exact changes in the schematic | Whether the sheet still reads well: render and look. Electrical intent: netlist, ERC and the project's required review |
| Checked IPC (`Mode: ipc`) | Atomic copper laying (`kicad_lay.py`), exact edits (`kicad_edit.py`), unsaved-state queries, refill, save | Obstacle pathfinding: explicit waypoints in `kicad_lay.py`. Rules: CLI DRC. Judgment: `scripts/kicad_render_look.py` + independent review |
| Offline pure-Python + `kicad-cli` | Deterministic transforms (`sync-pcb`, `place-apply`, `sync-models`, `footprints-sync`) with native `kicad-cli upgrade --force` | Live unsaved state: run offline before opening headless `kicad-cli api-server` |
| Isolated KiCad CLI | ERC, DRC, netlists, plots, renders, repeatable exports | Visual readability, placement quality, return paths: render and look |

Use complementary tools; do not count the same underlying check multiple times.

## What IPC can and cannot do

`kicad-python` 0.8.0 on KiCad 11 nightly (`10.99.0+`) via headless `kicad-cli api-server`. "Run" was verified on a disposable copy
with the saved file compared; "source" is read from the library.

| Job | IPC | Evidence | Pair with |
|---|---|---|---|
| Read anything, unsaved included | `get_footprints`, `get_active_layer`, `get_visible_layers`; also `get_tracks`, `get_vias`, `get_pads`, `get_zones`, `get_text`, `get_nets`, `get_items_by_net`, `get_connected_items`, `get_as_string` | Run, source | |
| Move | `position`, `update_items`; for a block, the same offset on every part | Run: clean, one `(units` block dropped | |
| Move a via or footprint with its tracks | The item and every attached track end, in one commit | Run: in 10.0.8, a via and its attached track ends move together and one undo restores all four | CLI DRC: no collision check during the update |
| Rotate | `orientation`, `update_items` | Run: **dropped the 3D model line** (64 to 63), the `(units` block, and rewrote silk and fab items with new ids; stored geometry shifted about a micron and KiCad reported a library-footprint mismatch | Count `(model` and restore, or sync footprints/models offline |
| Lock | `locked` | Source | Status bar |
| Add, change, delete tracks and vias | `create_items`, `update_items` (widths, nets), `remove_items` (by id) | Run: atomic via `begin_commit`/`push_commit` | CLI DRC: nothing checks rules on the way in. Check each via's attachment on the intended copper layers as well as loose track ends: an endpoint graph without via nodes misses an unfinished via |
| Move a reference field, or a board text | `update_items` (the footprint, for its field) | Run: 3D model lines and `(units` lines kept | Look |
| Reshape a rule area | The outline, `update_items` | Run | Look |
| Add zones and text | `create_items` | Source | CLI DRC |
| One undo step | `begin_commit`, `push_commit`, `drop_commit` | Run: `drop_commit` restores; one undo reverts one pushed commit | |
| Refill, save | `refill_zones`, `save`; a refill needs `KiCad(timeout_ms=180_000)`, the default is 2 s | Run | Inspect in the editor |
| Reload | `revert` | Run: 10.0.8 reloads from disk cleanly, matching every track, arc, and via id. Source: discards unsaved edits without asking | Check that no work to keep will be discarded |
| Select | `add_to_selection`, including a rule area as Repeat Layout's source | Run | Inspect in the editor |
| Steer the view | `set_active_layer`, `set_visible_layers` | Source | Inspect in the editor |
| Flip | No. `layer` set B.Cu and left the pads on F.Cu | Run: a broken part | Offline `pcbnew` / GUI |
| Route around obstacles | No router call | Source | Explicit waypoints in `kicad_lay.py` |
| Run DRC or ERC | No | Source | CLI (`tools/kicad/invoke_kicad_cli.py`) |
| Update from the schematic | No | Source | `board-graph sync-pcb` |
| Schematic | The library marks `Schematic` "KiCad 11", and `KiCad` offers only `get_board` | Source | Guarded edit |

"KiCad is busy" (`AS_BUSY`), or no answer while a chooser is open, means a
dialog or an armed tool in the editor, not a hung API: diagnose with
headless `kicad-cli api-server`. `run_action` is documented as unstable: leave it.

## Guarded schematic edits

A guarded saved-file edit operates on `.kicad_sch` directly. Use it only when
the actual project and owner permit it; check the source identity, the
resulting diff, connectivity and ERC, then inspect the rendered schematic.

## Offline script on a copy

An offline board script operates on a saved copy and does not update an open
editor. The owner's scope and the project's procedure decide whether it
may be used and how the result is installed and reviewed.

Verified KiCad 10 `pcbnew` API behavior (each in its own process):

| Job | Works | Does not |
|---|---|---|
| Net list | `board.GetNetInfo()` | `GetNetinfo` is absent |
| Add a net | `board.Add(pcbnew.NETINFO_ITEM(board, name, code))` | `AppendNet` is absent |
| Set a footprint field | `fp.SetField(name, value)` | `pcbnew.PCB_FIELD(fp)` raises |
| Zone clearance | `zone.SetLocalClearance(nm)` | `SetZoneClearance` is absent |
| Fill zones | `pcbnew.ZONE_FILLER(board).Fill(board.Zones())` on a board from `LoadBoard`, its `.kicad_pro` beside it | |
| Via width | `via.SetWidth(nm)` | |
| Layers | `board.GetLayerID(name)`: F.Cu 0, B.Cu 2, In1.Cu 4, In2.Cu 6, not in stack order | |
| A footprint copied on the board with new UUIDs | `fp.Duplicate(False)` (fall back to `Duplicate()` on a TypeError), `.Cast()`, `SetReference`, `SetPosition`, `board.Add` | |
| A footprint's library id | `fp.SetFPID(pcbnew.LIB_ID(nickname, name))` | `fpid.SetLibItemName(str)`: wants a `UTF8` |
| Tracks once a footprint was added | Read `board.GetTracks()` and keep the list before `board.Add(footprint)` | `board.GetTracks()` afterwards: `'SwigPyObject' object is not iterable` (10.0.8) |
| A cut in a rule area | `zone.Outline().AddHole(chain, 0)` with a closed `SHAPE_LINE_CHAIN`, then `zone.HatchBorder()` | |

Always `board.Add` a footprint before calling `fp.Flip`, and only run
`ZONE_FILLER` on a board loaded from disk via `LoadBoard` (never a fresh
`pcbnew.BOARD()`).

## Canonical files

- `.kicad_sch`: schematic connectivity, symbols, references, values, and
  assigned footprints.
- `.kicad_pro`: project settings, constraints, net classes, and layer setup.
- `.kicad_mod`: footprint pads, fabrication, silkscreen, courtyard, and package
  metadata.
- `.kicad_pcb`: board outline, placement, copper, vias, zones, and board
  graphics after update from the schematic.
- Reports, renders, netlists, and plots: derived evidence, not source authority.

If generated source and editor edits overlap, explicitly propagate the edit
back to the generator, transfer ownership of that region to KiCad, or retire
the generator for that artifact. Never leave a correct editor result that a
later regeneration will silently erase.

Before IPC evidence, require exactly one intended project-owned editor for
the target. Duplicate same-title or stand-alone editors make semantic state
ambiguous.

## Geometry checks

Reuse stored integer-nanometer endpoints when joining IPC tracks and vias.
In `kicad-python` 0.7.1, `from_mm` uses `int(value_mm * 1_000_000)`: a nominal
134.2 mm becomes 134199999 nm. Read the actual coordinates for joins and
round newly calculated points to integer nanometers.

Model oval holes as stadiums in offline geometry checks; a circle of the
larger diameter reports false failures.
