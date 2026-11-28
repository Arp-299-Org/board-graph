# What a project changes after taking a version

One section per public release, newest first: what a project does in its own
files after moving to a new release. Pin a release with
`pip install git+https://github.com/Arp-299-Org/board-graph.git@v<version>`
(nothing in a project changes until you choose to upgrade). Read every section
between your old version and the new one before upgrading to see whether any
project-owned files need updates. A release that asks nothing of a project
still has a section saying so.

## 0.43.0

Breaking platform simplification: `board-graph` now targets self-contained Linux + `Xvfb`
VMs (Ubuntu 24.04 + KiCad 10) running boards in parallel with central monitoring via `board-graph hub`.

- **Removed two-machine SSH, macOS host runtime, PowerShell runners, and GUI interactive routing:**
  Deleted `scripts/mac.py`, `scripts/mac_keep_pace.py`, `scripts/mac_screen.sh`,
  `scripts/launchd_job.py`, `scripts/no_window.py`, all `.ps1` runners (`scripts/kicad_run.ps1`,
  `scripts/kicad_preflight.ps1`, `scripts/setup_kicad_ipc.ps1`, etc.), and `scripts/kicad_route.py` /
  `scripts/kicad_hover_key.py` (`Mode: interactive` and `Mode: hybrid`).
- **Consolidated Linux runtime & `Mode: ipc`:** Added `scripts/linux_screen.py` (X11/Xvfb window
  inspection via `xdotool` and ImageMagick `import`) and `scripts/kicad_runner.py` (guarded POSIX
  live/offline KiCad script runner). Consolidated shared IPC helpers into `scripts/kicad_ipc.py`.
- **`tools/board_graph_site.json` cleanup:** Two-machine `kicad_machine` config and optional
  `one_machine: false` are now rejected explicitly (`scripts/site_settings.py`). Set `"one_machine": true`,
  `checkout`, `steps`, `editor_lock`, `worktree_prefix`, `cache`, `disposable_copies`, `state_database`,
  and optional `graph_page.address`.

## 0.42.4

- Collapsed verified `6/6` self-heal strips out of both the top local row and per-VM sub-rows in
  `board-graph hub` into a clickable green `Heal 6/6 verified` pill (retaining the 6-card summary in
  the engine detail drawer).
- Rendered live outer agent runner pills (`Claude running` / `Gemini running`, `Exited (rc=...)`,
  `Idle`) from `/runner.json` and distinguished active autonomous `needs_lead` retries as
  `Retrying (needs_lead)` instead of a stalled alert badge.

## 0.42.3

- Outer runner lifecycle SSE wakeup (`board-graph runner-status`, `logs/board-graph/runner.json`,
  `GET /runner.json`, and optional `runner` stamp on `/events`) so silent runner exits notify
  `docker/watch_benchmark_events.py` immediately (exit `13`, `runner_exited`; suppressible with
  `--after-runner-exit NAME=ISO`) and surface in `board-graph hub` (`/api/summary`).
- Added `docker/run_benchmark_agent.sh` wrapper setting `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0` for
  Claude Code print mode and emitting `running`/`exited` runner status on `EXIT`.
- Added `--wake-on-heal-done` to `docker/watch_benchmark_events.py` (exit `14`, `heal_done`) for
  safe-boundary cross-VM fix sharing when `board-graph heal` finishes all 6 cards.

## 0.42.2

Existing projects already initialized with `board-graph init` should run
`board-graph tool sync-agents` after upgrading to refresh the shared `AGENTS.md`
rules (preserving each project's `## Product` section). Engine changes:

- **`AGENTS.md` propagation (`board-graph tool sync-agents`):**
  Refreshes shared `board-graph` rules in initialized projects while keeping
  `## Product` intact, and runs automatically for the linked `board_project`
  when a `board-graph heal` cycle finishes `release`.
- **Mode-aware `BROKEN_CARD` & non-removable self-healing rules:**
  `scripts/board_autonomy.py` (`broken_card_note`) puts delegated-lead
  self-healing first in `Mode: AUTONOMOUS` briefs instead of supervised
  stop-first text, and `AGENTS.md` clarifies that explicit owner requests to edit
  `AGENTS.md` are direct instructions and 6-card self-healing is a core invariant.
- **Closed env-var gate bypass & `--mode heal` alignment:**
  Removed `BOARD_GRAPH_SKIP_HEAL_GATE` from `scripts/board_heal.py` (while
  allowing scratch unit tests targeting temp `state_path` + `records_path`),
  aligned `dev/tool_graph.json` + `dev/TOOL_DEV_PROCESS.md` for `--mode heal`,
  and added the `manifest --version` hint in `dev/tool_actions.py:run_release_gate`.
- **Resilient event-driven SSE watcher (`docker/watch_benchmark_events.py`):**
  Added 60s stream read timeout, exponential-backoff reconnection up to
  `--max-retries`, consecutive-error reset on connect, immediate `heal_blocked`
  (exit 12) detection, and explicit no-cron supervision rules in `AGENTS.md` and
  `README.md`.

## 0.42.1

Nothing has to change in existing projects already initialized with
`board-graph init` (pulling `AGENTS.md` and `tools/board_graph.json` brings in
updated autonomous lead-loop text). Engine changes:

- **IPC/interactive worker retry on obstacle/quality refusal:**
  `scripts/editor_step_prompts.py` now instructs routing workers in both `ipc`
  and `interactive` modes to read `obstacle_collision` / `route_quality` / DRC
  refusals, adjust waypoints, layer, or vias, and retry within their window
  before stopping for `needs_lead`.
- **Autonomous `needs_lead` delegated lead guidance:**
  `scripts/board_autonomy.py` (`wait_guidance`, `brief_note`),
  `scripts/board_graph_workspace.py`, `scripts/board_graph.py`,
  `scripts/board_heal.py`, `AGENTS.md`, and `tools/board_graph.json` now clarify
  that in `Mode: AUTONOMOUS` (`autonomy.mode == "delegated"`), the agent acts
  as the delegated lead to self-heal genuine tool bugs via `board-graph heal`
  and iterate routing retries rather than exiting.

## 0.42.0

Nothing has to change in existing projects already initialized with
`board-graph init` (though pulling `AGENTS.md` updates enables the new
`board-graph heal` rule text). Engine changes:

- **Enforced 6-card self-healing (`board-graph heal`):** When running from an
  editable `board-graph` git checkout, `board-graph next`, `record`, and
  `route` block advancing a PCB if the tool repo has uncommitted or unverified
  tool edits outside `dev/tool_dev.py` (`Triage -> Implement -> Tool Checks ->
  Cold Review -> Live KiCad Smoke -> Release`).
- **6-card Self-Heal strip on Hub (`board-graph hub`):** Displays active tool
  self-healing / release cycles directly on the Hub with clickable cards instead
  of raw git SHA badges.
- **Immediate `needs_lead` view refresh:** `scripts/routing_run.py` now attaches
  `board_graph.follow(...)` so routing `needs_lead` / `more_work` transitions
  immediately update `tools/board_graph_view/view.json` and the Hub.
- **Routing reviewer + 4-layer fixes:** Prevents false open-stub rejections on
  verified same-net pad-center connections, hides synced BOM fields on
  `F.Fab`/`B.Fab`, fixes DNP `LCSC Part #` and back-face `Flip()` reload
  crashes in `board-graph sync-pcb`, ignores QFN thermal vias inside
  same-numbered SMD pads in `manual_joints`, matches DRC warning severity in
  `kicad_lay_plan`, splits >2,000-line datasheet text files, and fixes off-page
  PDF render clipping in `render_board_views`.

## 0.41.2

Nothing has to change in existing projects already initialized with
`board-graph init`. New projects using `--fab jlcpcb-4layer` get 4-layer
baseline design rules and `board-graph sync-pcb` initializes new `.kicad_pcb`
files with the copper layer count configured in `.kicad_pro`.

## 0.33.1

Initial public release of `board-graph` (MIT license, KiCad 10, Python 3.9+).
Nothing has to change in existing projects already initialized with
`board-graph init`. Includes the full graph engine, KiCad 10 IPC and
interactive routing workflow, explicit delegated autonomous mode with
owner-locked `order` guardrails, single-machine and SSH KiCad host modes,
Linux `Xvfb` Docker smoke testing, and self-contained wheel packaging.
