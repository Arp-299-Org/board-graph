# Recipe: routing

Work on the identified project and use its actual layer stack, design rules,
net classes and approved placement. On `board-graph`, copper is laid through
`board-graph route` (`scripts/routing_run.py`) in the locked Linux PCB Editor
under `Mode: ipc`. Inspect before and after; compare connectivity, geometry and
DRC against that project's baseline.

## Workflow actions

| Job | Action | Verify with |
|---|---|---|
| First: every part on the board | Inspect the starting renders and `board_context.py` brief against `Edge.Cuts` | No parts unintentionally outside the outline |
| Read what is open | Check DRC `unconnected_items` and the `board_context.py` geometry brief | Matches the saved board |
| Lay checked 45-degree copper chunks | `scripts/kicad_lay.py --pid PID batch --json '...'` or `--stdin` (or `route START TARGET ...`) | Pad centers snapped, 45-degree geometry, centered pad exits, live route quality, connectivity, and `kicad-cli` DRC diff pass; auto-rolls back on any failure |
| Lay copper pours and stitching vias | `kicad_lay.py zones`, `pour --net GND --layer In1.Cu --board-outline ...`, or `batch` `"pours"` / `"vias"` | Refilled planes, thermal spokes, no isolated islands or broken return paths |
| Exact edits on existing copper | `scripts/kicad_edit.py --pid PID` (`list`, `delete`, `move-via`, `move-text`) | Atomic single-commit edit with JSON before/after read-back |
| Visual inspection (required) | `python3 scripts/kicad_render_look.py --socket $KICAD_API_SOCKET` and inspect the PNGs | Clean pad entries, no needless detours, crowded neighbors, or fragmented pours |

## When a route is blocked

If local attempts keep stopping in the same corridor, change the route plan.
Inspect both layers at the proposed via and each endpoint's escape. An escape
away from the destination can reach open space. Plan nearby connections
together: reversed pin order may need a layer crossing or a path around an
endpoint.

When `kicad_lay.py` refuses a batch (`obstacle_collision`, `route_quality`, or
DRC), read the exact collision coordinates, adjust `"steps"` waypoints, layer,
or via positions, and retry cleanly.

If an existing route occupies the needed space, identify its endpoints and
branches with `kicad_edit.py list`, then remove the connection you will rebuild
with `kicad_edit.py delete`. Account for every branch before removing a larger
net. Route the constrained connection first, then restore the removed one.
Compare the saved changes and expected opens after rip-up, and check all
affected nets after rerouting.

## KiCad 10 routing invariants

- Nets whose names end in `N` and `P` (such as `CPN` and `CPP`) are treated by
  KiCad as a differential pair, so default netclass width can pick up the pair
  width unless width is set explicitly.
- Hole clearance is separate from netclass copper clearance; non-plated
  mounting holes are obstacles too.
- A dangling stub can still be a live run through a via; compare the prior
  board and pad coordinates before deleting a short segment.
- Rebuilding a whole chain can silently shift segments by 0.05 to 0.15 mm and
  consume real clearance: always re-run DRC after geometry cleanup.

## After every batch

- Look for vanished or fragmented pours after refilling: a missing strip of
  ground pour can break return paths without triggering a DRC error.
- Inspect the full paths of changed neighbors, power tracks included, not just
  the net you targeted.

## Checks after

Refill zones and compare applicable DRC findings and unconnected items with the
project baseline. Inspect affected copper and planes; DRC alone does not
establish path quality or return-current behavior. For DRC project context,
exclusions and CLI checks, read [the finish recipe](recipe-finish.md).

## Recover

- `kicad_lay.py` rolls back atomically on any geometry, route-quality, or DRC
  failure before committing.
- `editor_step.py` automatically restores the pre-step board copy and reloads
  KiCad (`kicad_reload_board.py`) whenever a step is not kept.
- For manual recovery outside a step, restore from git and reload with
  `scripts/kicad_reload_board.py`.
