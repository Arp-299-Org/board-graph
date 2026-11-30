# Project tools: where KiCad work happens

The board's files are the ones `board/board.json` names
(`python3 scripts/board_description.py` prints them); the Linux VM's
folders are the ones `tools/board_graph_site.json` names
(`python3 scripts/site_settings.py`). Below, `<checkout>` is the site settings'
`checkout` and `<prefix>` its `worktree_prefix`.

## Which checkout

Each branch can use its own worktree beside the main checkout,
`<prefix><name>`:

```bash
git fetch -q origin && git worktree add -b <branch> <prefix><name> origin/main
```

For a branch that already exists, `git worktree add <prefix><name> <branch>`.
Commit and push from that worktree, and open its files from there.

`<checkout>` stays on `main`. The board checks run in the branch's worktree:
`cd <prefix><name> && python3 scripts/validate_board.py --out /tmp/validate-<name> --base origin/main`.

## Reloading

- Reload the open PCB Editor from disk with `scripts/kicad_reload_board.py`
  through `scripts/kicad_runner.py live`. It prints `status=reloaded` (exit 0)
  only when the editor matches the file item by item; `status=refused` (exit 2)
  changed nothing, and `status=verification_failed` (exit 3) means inspect
  with `python3 scripts/linux_screen.py look`.

## Checks after the work

- Before the first KiCad script of a session, run
  `python3 scripts/kicad_runner.py preflight --project board --mode live`
  (or `--mode offline` for file-only work). Run KiCad Python scripts through
  `python3 scripts/kicad_runner.py`, never bare `python`. A project script is
  registered with its modes in `scripts/kicad-script-modes.project.json`; the
  tool's own scripts are in `scripts/kicad-script-modes.json`, which changes
  only in the tool's repository.
- `tools/kicad/create_disposable_project_copy.py` copies the whole project
  folder and renames `.kicad_dru` with the project. Models outside the project
  folder are not copied: judge 3D on the real board or on a copy that keeps
  them reachable.
- Copy a board to `/tmp` before loading it in a script while an editor holds it,
  or the lock file can hang the load.
- `scripts/kicad_route_elegance.py --board <pcb>`, through
  `scripts/kicad_runner.py offline`, is advisory: fix an unnecessary
  detour, corner or neck, and record the rest.
- Reports that will be cited are stamped with
  `scripts/kicad_report_freshness.py stamp` against the board they describe,
  and written with each tool's `--output` flag, never by redirecting stdout:
  the summary a tool prints and the file it writes are not the same document.

## Looking

Render after every board change: `tools/kicad/render_board_views.py`
(per-layer PDFs rasterized, no-pour views on a zones-stripped copy, 3D top and
bottom) and, for the schematic, `tools/kicad/render_schematic_pages.py` (PDF to
PNG overview and block crops). Open the PNGs with your file reader, full frame
first and then crops of every region that changed. Do not export SVG for
looking; a dense sheet makes a file no viewer here renders reliably.

## Traps

- **A schematic generator.** If a script wrote the schematic, running it again
  after an edit made in the editor redraws the sheet and loses that edit. The
  first KiCad save of a generated file rewrites its format: commit that save
  alone so later diffs are readable.
- **DRC checks a project turns off.** Read the project's rule severities: if
  `track_not_centered_on_via` is off, a track that ends off a via's center
  passes DRC, so compare track endpoints with via centers explicitly.
- **The editor's socket can vanish.** After a session restarts or closes an
  editor, `api.sock` can disappear and a Live job fails with "Connection refused";
  restarting the PCB Editor inside Xvfb brings it back.
- **Plan one change at a time.** Changes planned in parallel against the same
  board state collide, because none of them can see the others.

## IPC helpers

`scripts/kicad_sexp.py` parses saved KiCad s-expressions;
`tools/kicad/kicad_semantic_snapshot.py` reads a semantic snapshot of the open
board when IPC use is in scope; `scripts/board_context.py` builds the offline
world-coordinate pad, courtyard, rule, and copper brief used at routing startup.
The main-editor IPC refill helper is `scripts/kicad_refill_zones.py`.

`scripts/kicad_lay.py` lays checked atomic 45-degree copper chunks over IPC
(`pads`, `route`, `batch --json` / `--stdin`, `zones`, `pour`): it snaps to pad
centers, verifies centered pad exits when requested, expands 45-degree corners,
refills zones, runs live route-quality and connectivity checks plus a
`kicad-cli` DRC diff, and rolls back automatically on failure.

`scripts/kicad_edit.py` makes exact edits in the open Linux PCB Editor over IPC:
`list` a net's tracks, arcs and vias (or `--texts`) with their ids, `delete`
tracks and vias by id, `move-via` with the track ends stored at its point, and
`move-text`. Each edit is one atomic commit and reads the board back as one JSON
result with before and after; `ok` false means the read-back disagreed. It
never saves, creates copper, or moves a footprint.

For visual inspection inside Xvfb, run `python3 scripts/linux_screen.py windows`
and `python3 scripts/linux_screen.py look "PCB Editor"`. On the Routing batch
card, run committed task files through `board-graph route`
(`scripts/routing_run.py`), which manages the locked editor, refill, checks,
and independent review.

A guarded schematic edit starts from a saved, committed schematic with no
unsaved editor, names the change, checks the file's hash and stops unless it
finds exactly that source.

## Full-file recovery

Outside GUI-only work, `git -C <prefix><name> checkout -- <pcb>` (or the
schematic) restores the whole file from the index; then reload the editor with
`scripts/kicad_reload_board.py` (or File > Revert). Check both states first:
this discards every change to that file, saved and unsaved.
