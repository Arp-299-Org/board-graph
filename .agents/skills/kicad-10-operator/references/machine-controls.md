# Machine controls for this workspace

These controls describe the Linux KiCad VM (Ubuntu 24.04 + Xvfb) that runs
`board-graph`; they do not select or validate a design project. `tools/board_graph_site.json`
names the project checkout, steps directory, editor lock, and worktree paths;
resolve utility and design paths separately.

## Linux KiCad VM

KiCad binary and Python locations live in `tools/kicad/kicad_install.py`;
`scripts/kicad_runner.py` is the guarded runner for live and offline KiCad scripts.

| | Linux VM (Xvfb) |
|---|---|
| Hotkeys | Standard KiCad bindings; single-letter tool keys (`M`, `G`, `R`, `E`, `X`, `D`). |
| Live IPC mode | `.venv-kicad-ipc/bin/python` via `scripts/kicad_runner.py live`; preflight checks `DISPLAY` and one active KiCad editor matching the project. |
| Offline mode | `python3` / `kicad_runner.py offline`; no live PCB Editor socket required. |
| Screen inspection | `python3 scripts/linux_screen.py look` (takes `xdotool` + ImageMagick `import` PNG captures). |

## Opening, looking, acting

`scripts/linux_screen.py` inspects and controls X11 windows inside Xvfb:

- `windows` lists active KiCad/PCB Editor PIDs, window IDs, and titles.
- `look [TARGET] [OUT_PNG]` captures either a window or the full Xvfb display (`DISPLAY`, default `:99`) and prints image dimensions and scale. Open PNGs with your file reader.
- Always inspect with `linux_screen.py look` after reloading or routing changes.
- Wait cleanly via `kicad_reload_board.py` before/after external file changes: unsaved edits (`*` prefix in window title) refuse reload.

## The runner and IPC

`scripts/kicad_runner.py` preflights `--project`, verifies `.venv-kicad-ipc/bin/python`, checks `KICAD_API_SOCKET` / single running editor matching `board.document.board_filename`, and dispatches only registered scripts from `scripts/kicad-script-modes.json` (and optional `scripts/kicad-script-modes.project.json`).
Identify the opened editor's IPC socket under `/tmp/kicad/` if multiple editors ever run concurrently, and pass `--pid` to scripts when needed.
Check `board.document.board_filename` and `board.document.project.path` before any write.
