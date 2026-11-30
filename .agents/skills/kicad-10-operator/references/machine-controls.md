# Machine controls for this workspace

These controls describe the Linux KiCad VM (Ubuntu 24.04, headless KiCad 11+ IPC) that runs
`board-graph`; they do not select or validate a design project. `tools/board_graph_site.json`
names the project checkout, steps directory, editor lock, and worktree paths;
resolve utility and design paths separately.

## Linux KiCad VM

KiCad binary and Python locations live in `tools/kicad/kicad_install.py`;
`scripts/kicad_runner.py` is the guarded runner for live and offline KiCad scripts.

| | Headless Linux VM |
|---|---|
| Live IPC mode | `.venv-kicad-ipc/bin/python` via `kicad-cli api-server --socket <sock> <board.kicad_pcb>`. |
| Offline mode | `python3` / `kicad_runner.py offline`; no live IPC socket required. |
| Visual inspection | `python3 scripts/kicad_render_look.py --socket <sock>` (renders top/bottom PNGs via `kicad-cli` + `pymupdf`). |

## Opening, looking, acting

`scripts/kicad_render_look.py` renders the live headless board to PNGs:

- Always inspect with `kicad_render_look.py --socket <sock>` after routing or editing changes, and open the printed PNGs with your file reader.

## The runner and IPC

`scripts/kicad_runner.py` preflights `--project`, verifies `.venv-kicad-ipc/bin/python`, checks `KICAD_API_SOCKET` matching `board.document.board_filename`, and dispatches only registered scripts from `scripts/kicad-script-modes.json` (and optional `scripts/kicad-script-modes.project.json`).
Pass `--socket` (or set `KICAD_API_SOCKET`) to `kicad_lay.py`, `kicad_edit.py`, and `kicad_render_look.py`.
Check `board.document.board_filename` and `board.document.project.path` before any write.
