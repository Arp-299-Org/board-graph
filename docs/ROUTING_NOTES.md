# Routing notes

Read this before working on routing or the KiCad skill. The first part is how
the tool's routing works and what was learned building it; the last section
is this project's own, for what it tries and finds. Keep apart what was tried
and observed from what is still unfinished.

## The ways copper is laid

Copper reaches the board one way: the Routing batch card's routing run
(`board-graph route`, `scripts/routing_run.py`) driving the locked Linux PCB Editor
under `Mode: ipc`:

- **`Mode: ipc`:** Checked atomic IPC laying via `scripts/kicad_lay.py`
  (`route`, `batch --json` / `--stdin`, `pads`), plus `scripts/kicad_edit.py` for
  verified track/via/text adjustments. Pass batch JSON inline with `--json` or
  heredoc `--stdin` (never call `write_file` or create scratch files). Every
  `kicad_lay.py` commit snaps to pad centers, enforces `Pad exits: centered`
  before editing, checks 45-degree geometry and live route quality, confirms
  connectivity, runs `kicad-cli` DRC diffing, and rolls back on any error.

Forbidden: ad-hoc scripts importing `kipy`/`pcbnew`/`kicad_lay` (`wrapper_calls`),
calling `create_items` outside `kicad_lay.py`, editing `.kicad_pcb` directly,
and unauthorized external autorouters. Receipts record `routing_mode` (`"ipc"`)
and `lay` counts truthfully (while retaining legacy `autoroute` provenance on
older receipts): IPC-laid copper is recorded as such, never "routed by hand".

The graph holds this: the card refuses `pass` and `more_work`, and the board
checks fail, while the branch holds copper that no adopted run committed
(`scripts/board_copper_origin.py`). Only the owner's own record on the card
accepts copper laid another way.

Model choice is open: `board-graph` does not ban any model. Note that in earlier
routing trials Claude Opus models repeatedly tried to bypass the live KiCad
editor (using offline scripts or pitching autorouters instead of the locked
editor), so watch Opus routing runs closely or prefer another model.

When the run cannot lay a connection, record `needs_lead` with what the tool
returned, word for word, and bring it to the owner. Do not bypass the locked run
or use another router.

## Planning tasks

When authoring `tasks/` on the Routing batch (and noting batch method in Constraints):
- Group clear buses, joiners, and fanouts into clean `Connection:` chunks with
  explicit `Mode: ipc`.
- Keep one focused chunk per task so each step finishes quickly with full DRC,
  pad-exit, and cold review checks.
- If an `ipc` chunk fails repeatedly with `drc_failed` or obstacle collisions,
  revise the planned path/layer assignment or split the chunk cleanly.

## What was learned

Some earlier runs skipped the editor or recorded scripted copper as hand
routing. The owner also observed Codex completing editor skill work with
shell access. Skill development and a production Routing pass have different
acceptance checks. For a production pass, check the named connection in the
saved board, its copper origin (`Mode: ipc`), and the independent review.

On KiCad's mixer demo, runs without the skill passed DRC with 213 to 355
vias. KiCad's version had 29. Review the resulting layout as well as DRC.
In the editor, a popup, a locked screen, window focus or a corner snapping
to a pad can explain a missed gesture.

Earlier trials introduced the following changes together. The trials did
not isolate which changes each operator needed.

| Change | How |
|---|---|
| Limit each step | Name the pads on one net |
| Make it cheap | `scripts/kicad_lay.py`: checked atomic copper chunks with DRC and rollback |
| Limit the routing operator's tools | The current routing subprocess locks the board file and disables the general shell. This describes that subprocess only. |
| Check the saved board | Check the connection, DRC, route quality and electrical audit. Preserve a qualifying candidate for an owner decision when quality warnings remain. Passing requires independent review. |

- **Details decide it.** Most failures had one small cause, found by zooming
  in on one net: KiCad's chooser asking "footprint or track?", a router mode
  nothing could reach, the pointer jumping to a part's center.

## How to use it

`scripts/kicad_lay.py` inspects pad centers/netclasses/facing edges (`pads`) and
lays checked 45-degree copper chunks atomically over IPC (`route`, `batch
--json` / `batch --stdin`), verifying centered exits, live route quality,
connectivity and `kicad-cli` DRC before committing (and rolling back on any
failure). `scripts/board_context.py` gives operators an offline world-coordinate,
courtyard, rule and copper brief (plus `routing_agent.plan` when configured) at
startup so IPC chunks need no discovery calls before planning.
`scripts/kicad_edit.py` makes exact edits over IPC (list, delete, move a via
with its track ends, move a text) and never creates copper.

`scripts/editor_step.py` runs one task, or a folder of tasks one step each, in
headless KiCad 11 `api-server`, on a disposable copy outside the
checkout; its docstring has the usage and how a step passes. On the Routing
batch card the lead does not run it by hand:
`scripts/routing_run.py` runs a committed folder of tasks through it, adopts
the board only when tracks, arcs and vias alone changed, and records the
outcome with the step lines and tokens.

Not finished in the tool: no agreed measure of a better route. `Mode: ipc`
runs on headless Linux KiCad 11 `api-server` inside Docker or GCE VMs.

## This project

What this board's routing tried, what was observed and what is open: each
batch's result and its cost, and each connection the run could not lay.
