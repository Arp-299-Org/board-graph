#!/usr/bin/env python3
"""Cross-cutting parity tests for KiCad 6-10 / EasyEDA vs KiCad 11 canonicalization across all comparators."""
from __future__ import annotations

import pathlib
import sys
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import board_copper_diff  # noqa: E402
import board_graph_actions  # noqa: E402
import kicad_compare_board_semantics  # noqa: E402
import routing_guard  # noqa: E402
import validate_board  # noqa: E402

LEGACY_BOARD = """(kicad_pcb (version 20241229) (generator "board-graph")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "")
  (net 1 "/PIN1")
  (gr_rect (start 0 0) (end 40 30) (width 0.15) (fill none) (layer "Edge.Cuts"))
  (footprint "lib:J1" (layer "F.Cu") (tedit 5DC5F6A4)
    (at 116 122.1)
    (property "Reference" "J1" (at -8.8 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "HC-RJ45-055-6" (at 0 0 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (property "LCSC Part" "C3000212" (hide yes))
    (fp_text reference "REF**" (at 0 -4) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value "RJ45" (at 0 4) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text user "%R" (at 0 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (fp_line (start -6.9 1.14) (end -6.9 2.9) (layer "F.SilkS") (width 0.25))
    (fp_circle (center -8.8 12.9) (end -8.77 12.9) (layer "F.SilkS") (width 0.06))
    (fp_circle (center -2 2) (end -1 2) (layer "F.SilkS") (width 0.1) (fill solid))
    (pad "1" smd rect (at -3.57 0) (size 0.7 3) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "/PIN1"))
    (pad "" thru_hole circle (at 5.95 0.6) (size 1.8 1.8) (drill 1.8) (layers "*.Cu" "*.Mask"))
  )
)"""

KICAD11_BOARD = """(kicad_pcb (version 20261025) (generator "pcbnew") (generator_version "10.99")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
  (net 0 "")
  (net 1 "/PIN1")
  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.15) (type solid)) (fill no) (layer "Edge.Cuts") (uuid "u-edge"))
  (footprint "lib:J1" (layer "F.Cu") (uuid "u-fp")
    (transform (translate 116 122.1) (rotate 0) (scale 1 1))
    (property "Reference" "J1" (at -8.8 0 0) (layer "F.Fab") (uuid "u-ref") (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "HC-RJ45-055-6" (at 0 0 0) (layer "F.Fab") (uuid "u-val") (effects (font (size 1 1) (thickness 0.15))))
    (property "LCSC Part" "C3000212" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid "u-lcsc") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.Fab") (uuid "u-usr") (effects (font (size 1 1) (thickness 0.15))))
    (fp_line (start -6.9 1.14) (end -6.9 2.9) (stroke (width 0.25) (type solid)) (layer "F.SilkS") (uuid "u-l1"))
    (fp_circle (center -8.8 12.9) (end -8.77 12.9) (stroke (width 0.06) (type solid)) (fill no) (layer "F.SilkS") (uuid "u-c1"))
    (fp_circle (center -2 2) (end -1 2) (stroke (width 0.1) (type solid)) (fill yes) (layer "F.SilkS") (uuid "u-c2"))
    (pad "1" smd rect (at -3.57 0) (size 0.7 3) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "/PIN1") (uuid "u-p1"))
    (pad "" thru_hole circle (at 5.95 0.6) (size 1.8 1.8) (drill 1.8) (layers "*.Cu" "*.Mask") (remove_unused_layers no) (uuid "u-p2"))
    (embedded_fonts no)
  )
)"""


class KiCadCanonParityTests(unittest.TestCase):
    def test_all_board_comparators_agree_between_legacy_and_kicad11_spellings(self):
        self.assertEqual(routing_guard.guard(LEGACY_BOARD, KICAD11_BOARD), [])
        for name, (view_fn, _) in board_graph_actions.VIEWS.items():
            with self.subTest(view=name):
                self.assertEqual(view_fn(LEGACY_BOARD), view_fn(KICAD11_BOARD))
        self.assertEqual(board_copper_diff.items(LEGACY_BOARD), board_copper_diff.items(KICAD11_BOARD))
        self.assertEqual(validate_board.placements(LEGACY_BOARD), validate_board.placements(KICAD11_BOARD))
        # Semantic block normalizer agrees on footprint block
        fp_legacy = [b for s, e, h in kicad_compare_board_semantics.direct_children(LEGACY_BOARD) if h == "footprint" for b in (LEGACY_BOARD[s:e],)][0]
        fp_k11 = [b for s, e, h in kicad_compare_board_semantics.direct_children(KICAD11_BOARD) if h == "footprint" for b in (KICAD11_BOARD[s:e],)][0]
        self.assertEqual(
            kicad_compare_board_semantics._normalize_block(fp_legacy, "footprint"),
            kicad_compare_board_semantics._normalize_block(fp_k11, "footprint"),
        )

    def test_real_mutations_are_still_detected(self):
        moved = KICAD11_BOARD.replace("(translate 116 122.1)", "(translate 117 122.1)")
        self.assertEqual(routing_guard.guard(LEGACY_BOARD, moved), ["footprint J1 changed"])
        self.assertNotEqual(board_graph_actions.placement_view(LEGACY_BOARD), board_graph_actions.placement_view(moved))
        self.assertNotEqual(validate_board.placements(LEGACY_BOARD), validate_board.placements(moved))
        wider = KICAD11_BOARD.replace("(width 0.25)", "(width 0.35)")
        self.assertEqual(routing_guard.guard(LEGACY_BOARD, wider), ["footprint J1 changed"])

    def test_early_drc_footprint_and_placement_gates(self):
        import board_graph_actions
        import board_placement_snapshot

        drc_fp = {"violations": [
            {"type": "annular_width", "severity": "error", "description": "Pad 1 annular ring 0.0mm"},
            {"type": "padstack", "severity": "error", "description": "Pad 2 invalid"},
            {"type": "clearance", "severity": "error", "description": "Unrelated"},
        ]}
        fp_findings, _ = board_graph_actions.drc_library_findings(drc_fp)
        self.assertEqual(len(fp_findings), 2)
        self.assertTrue(any("annular" in f.lower() for f in fp_findings))
        self.assertTrue(any("padstack" in f.lower() or "pad 2" in f.lower() for f in fp_findings))

        drc_pl = {"violations": [
            {"type": "invalid_outline", "severity": "error", "description": "Edge.Cuts not closed"},
            {"type": "courtyards_overlap", "severity": "error", "description": "J1 overlaps J2"},
            {"type": "unconnected_items", "severity": "error", "description": "Unrouted net"},
        ]}
        pl_findings = board_placement_snapshot.parse_placement_drc_report(drc_pl)
        self.assertEqual(len(pl_findings), 2)
        self.assertTrue(any("invalid_outline" in str(f) or "Edge.Cuts" in str(f) for f in pl_findings))
        self.assertTrue(any("courtyards_overlap" in str(f) or "J1 overlaps J2" in str(f) for f in pl_findings))

        # library_findings must reject footprints containing Edge.Cuts geometry (Run 6 J1 defect)
        import tempfile
        import types
        import kicad_sexp
        bad_fp = kicad_sexp.parse(
            f'(footprint "{board_graph_actions.LIBRARY}:J1" (layer "F.Cu") (property "Reference" "J1") '
            '(fp_line (start 0 0) (end 1 0) (layer "Edge.Cuts")))'
        )
        with tempfile.TemporaryDirectory() as td:
            troot = pathlib.Path(td)
            tbl = troot / board_graph_actions.TABLE
            tbl.parent.mkdir(parents=True, exist_ok=True)
            tbl.write_text(
                f'(fp_lib_table (version 7) (lib (name "{board_graph_actions.LIBRARY}") '
                f'(type "KiCad") (uri "${{KIPRJMOD}}/{pathlib.Path(board_graph_actions.LIBRARY_DIR).name}")))\n',
                encoding="utf-8",
            )
            ldir = troot / board_graph_actions.LIBRARY_DIR
            ldir.mkdir(parents=True, exist_ok=True)
            (ldir / "J1.kicad_mod").write_text('(footprint "J1" (layer "F.Cu"))\n', encoding="utf-8")
            fake_proj = types.SimpleNamespace(
                root=troot,
                fps={"J1": bad_fp},
                library=board_graph_actions.LIBRARY,
                project_file={"board": {"design_settings": {}}},
            )
            lib_f, _ = board_graph_actions.library_findings(fake_proj)
            self.assertTrue(any("Edge.Cuts" in f for f in lib_f), lib_f)

    def test_order_supply_receipt_gate(self):
        import datetime
        import json
        import tempfile
        import board_graph_actions
        import board_order_supply

        pcb = """(kicad_pcb (version 20260306)
  (footprint "lib:R_0603" (layer "F.Cu") (at 10 10)
    (property "Reference" "R1" (at 0 0) (layer "F.SilkS"))
    (property "Supplier Part" "C100" (at 0 0) (layer "F.Fab"))
    (attr smd))
  (footprint "lib:HDR" (layer "F.Cu") (at 20 10)
    (property "Reference" "J1" (at 0 0) (layer "F.SilkS"))
    (property "Supplier Part" "C200" (at 0 0) (layer "F.Fab"))
    (attr through_hole))
)"""
        now = datetime.datetime(2026, 12, 1, 12, 0, tzinfo=datetime.timezone.utc)
        read_at = "2026-12-01T10:00:00Z"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bfile = root / board_graph_actions.BOARD
            bfile.parent.mkdir(parents=True, exist_ok=True)
            bfile.write_text(pcb, encoding="utf-8")
            sfile = root / f"{board_graph_actions.REPORTS}/order/supply.json"
            sfile.parent.mkdir(parents=True, exist_ok=True)

            c100 = {"part": "C100", "stock": 100, "read_at": read_at, "listed_manufacturer": "Yageo", "listed_mpn": "RC0603", "class": "basic", "unit_price_usd": 0.01}
            c200_0 = {"part": "C200", "stock": 0, "read_at": read_at, "listed_manufacturer": "Amphenol", "listed_mpn": "HDR1", "class": "extended", "unit_price_usd": 0.50}
            c200_2 = {**c200_0, "stock": 2}
            # Missing quote_ref fails
            sfile.write_text(json.dumps({
                "order_quantity": 5,
                "assembly_scope": "smt_only",
                "factory_parts": [c100],
            }), encoding="utf-8")
            r_no_quote = board_order_supply.order_supply_receipt(root, now=now)
            self.assertEqual(r_no_quote["outcome"], "needs_lead")
            self.assertTrue(any("quote_ref" in f for f in r_no_quote["findings"]), r_no_quote["findings"])

            # With quote_ref, smt_only passes (THT ignored)
            sfile.write_text(json.dumps({
                "quote_ref": "JLCPCB-Q123",
                "order_quantity": 5,
                "assembly_scope": "smt_only",
                "factory_parts": [c100, c200_0],
            }), encoding="utf-8")
            r_smt = board_order_supply.order_supply_receipt(root, now=now)
            self.assertEqual(r_smt["outcome"], "pass", r_smt["findings"])

            # smt_and_tht fails on J1/C200 stock shortage
            sfile.write_text(json.dumps({
                "quote_ref": "JLCPCB-Q123",
                "order_quantity": 5,
                "assembly_scope": "smt_and_tht",
                "factory_parts": [c100, c200_2],
            }), encoding="utf-8")
            r_both = board_order_supply.order_supply_receipt(root, now=now)
            self.assertEqual(r_both["outcome"], "needs_lead")
            self.assertTrue(any("C200" in f or "J1" in f for f in r_both["findings"]), r_both["findings"])


if __name__ == "__main__":
    unittest.main()
