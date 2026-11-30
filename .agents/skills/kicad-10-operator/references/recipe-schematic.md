# Recipe: schematic

Work on the actual project's schematic and libraries, using the project's rules
and applicable checks. If the schematic is generated, identify how edits will
survive regeneration before changing it.

## Workflow actions

| Job | Action | Verify with |
|---|---|---|
| Read symbols, pins, fields, connectivity | Inspect `.kicad_sch` directly or export a netlist with `tools/kicad/invoke_kicad_cli.py sch export netlist` | Check the intended pins, labels, and net names against datasheets |
| Edit schematic | Apply guarded schematic edits (or edit in KiCad on the Linux VM when appropriate), then save | Check diff, connectivity, and ERC; never let a generator silently overwrite manual edits |
| Export BOM | `board-graph export-bom` (`scripts/board_bom_export.py`) | Verify LCSC/MPN fields, quantities, and stock listings match |
| Run ERC | `tools/kicad/invoke_kicad_cli.py sch erc --format json --severity-all` (note: in KiCad GUI, unticked Show boxes can hide violations while badges show errors) | Findings and exclusions under the project's rules; read the actual report, not just the count |
| Render schematic | `board-graph render-schematic` (`tools/kicad/render_schematic_pages.py`) | Inspect full-sheet PNGs and block crops for readability and overlapping text |
| Sync schematic to PCB | `board-graph sync-pcb` (`scripts/board_sync_pcb.py`) | Verify only intended footprints/nets/fields changed, then inspect placement |

## Look and check

After a batch, check the whole sheet and each changed block against the
readability checklist: rule 1 of `.claude/agents/schematic-critic.md`.

Use the actual project's ERC settings and applicable checks. Compare findings
and affected connectivity against the appropriate baseline; changes to labels,
net names, or pin names can change electrical meaning. KiCad CLI commands
(`sch erc`, `sch export netlist`, `sch export pdf`, `sch export bom`) run
through `tools/kicad/invoke_kicad_cli.py`. Read the report or output rather
than relying on a clean count alone.

## Recover

- Restore a saved schematic from git with `git checkout -- <sch>` when an
  offline or guarded edit went wrong.
- In an open editor, use `Ctrl+Z` step by step or `File > Revert` to drop
  unsaved edits. Never force-quit an editor holding edits you did not make.
