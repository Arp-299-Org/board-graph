#!/usr/bin/env python3
"""Offline unit tests for deterministic helper tools: part-fetch, placement-snapshot, quote-package."""
from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
FIXTURES_DIR = SCRIPTS_DIR / "fixtures"
os.environ.setdefault("BOARD_GRAPH_BOARD", str(FIXTURES_DIR / "board.json"))
os.environ.setdefault("BOARD_GRAPH_SITE", str(FIXTURES_DIR / "board_graph_site.json"))
os.environ.setdefault("BOARD_GRAPH_BOARDS", str(FIXTURES_DIR / "no_boards.json"))

import board_bom_export  # noqa: E402
import board_graph  # noqa: E402
import board_graph_actions  # noqa: E402
import board_graph_cli  # noqa: E402
import board_kicad_preset  # noqa: E402
import board_make_step  # noqa: E402
import board_part_fetch  # noqa: E402
import board_part_search  # noqa: E402
import board_placement_snapshot  # noqa: E402
import board_pre_schematic  # noqa: E402
import board_quote_package  # noqa: E402
import board_review_inputs  # noqa: E402
import board_sync_models  # noqa: E402
import board_sync_pcb  # noqa: E402
import board_verify_prepare  # noqa: E402
import kicad_report_freshness  # noqa: E402
import kicad_sexp  # noqa: E402
import run_board_checks  # noqa: E402


class DeterministicToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_cli_registers_deterministic_commands(self) -> None:
        for cmd, script in (
            ("part-search", "scripts/board_part_search.py"),
            ("part-fetch", "scripts/board_part_fetch.py"),
            ("part-eda", "scripts/board_part_eda.py"),
            ("export-bom", "scripts/board_bom_export.py"),
            ("sync-pcb", "scripts/board_sync_pcb.py"),
            ("make-step", "scripts/board_make_step.py"),
            ("sync-models", "scripts/board_sync_models.py"),
            ("footprints-sync", "scripts/kicad_footprints_to_library.py"),
            ("place-apply", "scripts/board_place_apply.py"),
            ("placement-snapshot", "scripts/board_placement_snapshot.py"),
            ("route-tasks", "scripts/board_route_tasks.py"),
            ("routing-finish", "scripts/board_routing_finish.py"),
            ("verify-prepare", "scripts/board_verify_prepare.py"),
            ("quote-package", "scripts/board_quote_package.py"),
        ):
            self.assertEqual(board_graph_cli.SUBCOMMANDS[cmd], script)

    def test_starter_graph_uses_a_package_bound_orientation_preview_record(self) -> None:
        graph = board_graph.Graph(SCRIPTS_DIR.parent / "tools" / "board_graph.json")
        preview = graph.nodes["orientation_preview"]
        self.assertNotIn("board/DECISIONS.md", preview.get("docs", []))
        self.assertEqual(preview["approval_source"], "sealed_package")
        self.assertEqual(preview["presentation"], "assembler_preview")
        self.assertIn("package", preview["requires_current"])

    def test_starter_graph_checks_schematic_bom_and_placement_prerequisites(self) -> None:
        graph = board_graph.Graph(SCRIPTS_DIR.parent / "tools" / "board_graph.json")
        self.assertEqual(graph.nodes["schematic"]["pass_check"], "erc")
        self.assertEqual(graph.nodes["bom"]["requires_current"], ["schematic"])
        self.assertEqual(graph.nodes["placement"]["requires_current"], ["models", "footprints"])
        self.assertEqual(graph.allowed("placement")["returned"], ["schematic", "bom", "models", "footprints"])
        self.assertEqual(graph.nodes["models"]["approval_files"], ["hardware/reference/parts.json", "board/exports/example-bom.csv"])
        self.assertEqual(graph.nodes["footprints"]["approval_files"], [
            "hardware/reference/parts.json", "board/reports/documented-drc-exclusions.json", "board/example.kicad_pro",
        ])

    def test_part_fetch_writes_valid_pre_schematic_listings_and_parts_json(self) -> None:
        sample = {
            "data": {
                "componentBrandEn": "Heling",
                "componentModelEn": "MJ56881-B011-HLRN1-C",
                "componentLibraryType": "expand",
                "stockCount": 3246,
                "jlcPrices": [{"productPrice": 0.5753}],
                "componentSpecificationEn": "SMD",
                "describe": "RJ45 Jack",
                "dataManualUrl": "https://example.invalid/rj45.pdf",
            }
        }

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        rec = board_part_fetch.fetch_lcsc_detail(
            "c501473", urlopen=lambda req, timeout=20: FakeResp(json.dumps(sample).encode("utf-8"))
        )
        self.assertEqual(rec["part"], "C501473")
        self.assertEqual(rec["class"], "Extended")
        now = datetime.datetime(2026, 11, 27, 20, 0, tzinfo=datetime.timezone.utc)
        listings = self.root / "board" / "reports" / "stock" / "listings.json"
        board_part_fetch.update_listings(listings, 5, [rec], now.isoformat())
        findings, _, detail = board_pre_schematic.pre_schematic_supply(
            listings, now, board_graph_actions.listing_time, board_graph_actions.LISTING_AGE_DAYS
        )
        self.assertEqual(findings, [], detail)

        sheets_dir = self.root / "hardware" / "reference"
        pdf_name = board_part_fetch.download_datasheet(
            rec["datasheet_url"], sheets_dir, rec["listed_mpn"], urlopen=lambda req, timeout=30: FakeResp(b"%PDF-1.4\n")
        )
        parts_file = sheets_dir / "parts.json"
        parts_data = board_part_fetch.update_parts_json(parts_file, [rec], {"C501473": pdf_name})
        self.assertEqual(parts_data["parts"]["MJ56881-B011-HLRN1-C"]["datasheet"], "MJ56881-B011-HLRN1-C.pdf")

    def test_part_fetch_prices_js_redirect_and_lcsc_fallback(self) -> None:
        self.assertEqual(board_part_fetch._first_price({"prices": [{"productPrice": 0.123}]}), 0.123)
        self.assertEqual(board_part_fetch._first_price({"initialPrice": 0.456}), 0.456)
        sheets_dir = self.root / "hardware" / "reference"
        sheets_dir.mkdir(parents=True)
        bad_pdf = sheets_dir / "Test_MPN.pdf"
        bad_pdf.write_bytes(b"<html>stale error</html>")

        def fake_urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url == "https://bad.invalid/stub":
                return io.BytesIO(b"<script>location.href='https://good.invalid/real.pdf'</script>")
            if url == "https://good.invalid/real.pdf":
                return io.BytesIO(b"%PDF-1.5\nreal")
            if url == "https://html-only.invalid/err":
                return io.BytesIO(b"<html>404</html>")
            if "wmsc.lcsc.com" in url:
                return io.BytesIO(json.dumps({"result": {"pdfUrl": "https://good.invalid/real.pdf"}}).encode("utf-8"))
            raise AssertionError(f"unexpected URL {url}")

        name = board_part_fetch.download_datasheet("https://bad.invalid/stub", sheets_dir, "Test-MPN", urlopen=fake_urlopen)
        self.assertEqual(name, "Test-MPN.pdf")
        self.assertTrue((sheets_dir / "Test-MPN.pdf").read_bytes().startswith(b"%PDF-"))
        with self.assertRaises(ValueError):
            board_part_fetch.download_datasheet("https://html-only.invalid/err", sheets_dir, "Bad-MPN", urlopen=fake_urlopen)

        rec = {
            "part": "C2883805",
            "listed_mpn": "Hdr_MPN",
            "datasheet_url": "https://html-only.invalid/err",
            "datasheet_access_url": "",
        }
        fb_name = board_part_fetch.fetch_datasheet(rec, sheets_dir, urlopen=fake_urlopen)
        self.assertEqual(fb_name, "Hdr_MPN.pdf")
        self.assertEqual(rec["datasheet_url"], "https://good.invalid/real.pdf")

    def test_bom_accepts_mpn_property_fallback(self) -> None:
        sch = """(kicad_sch (version 20250114)
  (symbol (lib_id "Conn:J") (at 100 100 0)
    (property "Reference" "J1") (property "Value" "MJ56881")
    (property "Manufacturer" "Heling") (property "MPN" "MJ56881-B011")
    (property "Supplier" "LCSC") (property "Supplier Part" "C501473")))"""
        pcb = """(kicad_pcb (version 20250114)
  (footprint "lib:J" (layer "F.Cu") (attr smd)
    (property "Reference" "J1") (property "Value" "MJ56881")
    (property "Manufacturer" "Heling") (property "MPN" "MJ56881-B011")
    (property "Supplier" "LCSC") (property "Supplier Part" "C501473")
    (property "LCSC Part #" "C501473")))"""
        self.write_text = lambda rel, txt: (
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True),
            (self.root / rel).write_text(txt, encoding="utf-8"),
        )
        self.write_text(board_graph_actions.GRAPH, '{"nodes": []}')
        self.write_text(board_graph_actions.SCHEMATIC, sch)
        self.write_text(board_graph_actions.BOARD, pcb)
        self.write_text(
            board_graph_actions.BOM,
            '"Refs","Qty","Value","Manufacturer","MPN","Supplier","Supplier Part"\n'
            '"J1","1","MJ56881","Heling","MJ56881-B011","LCSC","C501473"\n',
        )
        proj = board_graph_actions.Project(self.root)
        report = board_graph_actions.bom_report(proj)
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["rows"][0]["mpn"], "MJ56881-B011")

    def test_part_search_sync_models_and_silkscreen_minimum_checks(self) -> None:
        sample = {
            "data": {
                "componentPageInfo": {
                    "list": [
                        {
                            "componentCode": "C501473",
                            "componentBrandEn": "Heling",
                            "componentModelEn": "MJ56881-B011-HLRN1-C",
                            "componentLibraryType": "expand",
                            "stockCount": 3246,
                            "initialPrice": 0.5753,
                            "componentSpecificationEn": "SMD",
                            "describe": "RJ45 8P8C",
                        },
                        {
                            "componentCode": "C999999",
                            "componentBrandEn": "LowStock",
                            "componentModelEn": "LOW-STOCK",
                            "componentLibraryType": "base",
                            "stockCount": 10,
                            "initialPrice": 0.10,
                        },
                    ]
                }
            }
        }
        rows = board_part_search.parse_search_results(sample, min_stock=50)
        self.assertEqual([r["part"] for r in rows], ["C501473"])
        self.assertEqual(rows[0]["unit_price_usd"], 0.5753)

        models_dir = self.root / "board" / "models"
        models_dir.mkdir(parents=True)
        step = models_dir / "MJ56881-B011-HLRN1-C.step"
        step.write_text("ISO-10303-21;\n", encoding="utf-8")
        self.assertEqual(board_sync_models.match_model_file(models_dir, mpn="MJ56881-B011-HLRN1-C"), step)
        pcb = """(kicad_pcb
  (footprint "lib:MJ56881" (layer "F.Cu")
    (property "Reference" "J1" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text user "tiny" (at 0 0) (layer "F.SilkS") (effects (font (size 0.8 0.8) (thickness 0.12)))))
  (gr_text "big" (at 0 0) (layer "B.SilkS") (effects (font (size 1.2 1.2) (thickness 0.18))))
  (gr_text "hidden" (at 0 0) (layer "F.SilkS") (effects (font (size 0.5 0.5) (thickness 0.08)) (hide yes))))"""
        warnings = board_placement_snapshot.silkscreen_minimum_findings(pcb)
        self.assertEqual(len(warnings), 1)
        self.assertIn("tiny", warnings[0])

    def test_placement_snapshot_matches_placement_findings(self) -> None:
        pcb = """(kicad_pcb
  (footprint "lib:RJ45" (layer "F.Cu") (at 116 110.45 180)
    (property "Reference" "J1" (at 0 0) (layer "F.SilkS")))
  (footprint "lib:HDR" (layer "B.Cu") (at 116 124.5)
    (property "Reference" "J2" (at 0 0) (layer "B.SilkS")))
)"""
        placement = board_placement_snapshot.extract_placement(pcb)
        self.assertEqual(list(placement["parts"]), ["J1", "J2"])
        placement_file = self.root / "board" / "owner_placement.json"
        placement_file.parent.mkdir(parents=True)
        placement_file.write_text(json.dumps(placement), encoding="utf-8")

        fps = {}
        for fp in board_graph_actions.children(board_graph_actions.parse(pcb), "footprint"):
            fps[str(board_graph_actions.prop(fp, "Reference"))] = fp
        fake_proj = types.SimpleNamespace(root=self.root, fps=fps)
        with mock.patch.object(board_graph_actions, "PLACEMENT", "board/owner_placement.json"):
            self.assertEqual(board_graph_actions.placement_findings(fake_proj), [])

    def test_quote_package_checksums_and_gitattributes(self) -> None:
        out = self.root / "provisional"
        out.mkdir()
        (out / "RJ45_R1.zip").write_bytes(b"PK\x03\x04zipdata")
        (out / "RJ45_R1_SMT_bom.csv").write_bytes(b"Designator\r\nJ1\r\n")
        attrs, sums = board_quote_package.write_checksums(out)
        self.assertIn("*.csv -text !eol", attrs.read_text(encoding="utf-8"))
        text = sums.read_text(encoding="utf-8")
        self.assertIn("RJ45_R1.zip", text)
        self.assertIn("RJ45_R1_SMT_bom.csv", text)

    def test_part_search_retries_on_http_429(self) -> None:
        calls = []

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        payload = {"data": {"componentPageInfo": {"list": [{
            "componentCode": "C501473", "componentBrandEn": "Heling",
            "componentModelEn": "MJ56881-B011-HLRN1-C", "componentLibraryType": "expand",
            "stockCount": 500, "initialPrice": 0.5,
        }]}}}

        def flaky_urlopen(req, timeout=20):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "0"}, None)
            return FakeResp(json.dumps(payload).encode("utf-8"))

        slept = []
        rows = board_part_search.search_catalog("RJ45", urlopen=flaky_urlopen, sleep=slept.append)
        self.assertEqual(len(calls), 2)
        self.assertEqual(slept, [0.0])
        self.assertEqual([r["part"] for r in rows], ["C501473"])

    def test_export_bom_groups_validates_and_matches_bom_report(self) -> None:
        def write(rel: str, text: str) -> None:
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")

        write(board_graph_actions.GRAPH, '{"nodes": []}')
        sch = """(kicad_sch (version 20250114)
  (symbol (lib_id "Conn:J") (at 100 100 0)
    (property "Reference" "J1") (property "Value" "MJ56881")
    (property "Manufacturer" "Heling") (property "Manufacturer Part" "MJ56881-B011")
    (property "Supplier" "LCSC") (property "Supplier Part" "C501473"))
  (symbol (lib_id "Device:R") (at 120 100 0)
    (property "Reference" "R10") (property "Value" "10k")
    (property "Manufacturer" "UNI-ROYAL") (property "MPN" "0603WAF1002T5E")
    (property "Supplier" "LCSC") (property "Supplier Part" "C25804"))
  (symbol (lib_id "Device:R") (at 130 100 0)
    (property "Reference" "R2") (property "Value" "10k")
    (property "Manufacturer" "UNI-ROYAL") (property "MPN" "0603WAF1002T5E")
    (property "Supplier" "LCSC") (property "Supplier Part" "C25804")))"""
        pcb = """(kicad_pcb (version 20250114)
  (footprint "lib:J" (layer "F.Cu") (attr smd)
    (property "Reference" "J1") (property "Value" "MJ56881")
    (property "Manufacturer" "Heling") (property "Manufacturer Part" "MJ56881-B011")
    (property "Supplier" "LCSC") (property "Supplier Part" "C501473")
    (property "LCSC Part #" "C501473"))
  (footprint "lib:R" (layer "F.Cu") (attr smd)
    (property "Reference" "R2") (property "Value" "10k")
    (property "Manufacturer" "UNI-ROYAL") (property "MPN" "0603WAF1002T5E")
    (property "Supplier" "LCSC") (property "Supplier Part" "C25804")
    (property "LCSC Part #" "C25804"))
  (footprint "lib:R" (layer "F.Cu") (attr smd)
    (property "Reference" "R10") (property "Value" "10k")
    (property "Manufacturer" "UNI-ROYAL") (property "MPN" "0603WAF1002T5E")
    (property "Supplier" "LCSC") (property "Supplier Part" "C25804")
    (property "LCSC Part #" "C25804")))"""
        write(board_graph_actions.SCHEMATIC, sch)
        write(board_graph_actions.BOARD, pcb)
        desc_path = FIXTURES_DIR / "board.json"
        res = board_bom_export.export_bom(self.root, check_pcb=True, board_description_path=desc_path)
        self.assertEqual(res["pcb_mismatches"], [])
        self.assertEqual(res["fitted_components"], 3)
        self.assertEqual(res["rows"][1]["Refs"], "R2,R10")
        report = board_graph_actions.bom_report(board_graph_actions.Project(self.root))
        self.assertEqual(report["findings"], [])

        write(board_graph_actions.SCHEMATIC, """(kicad_sch (version 20250114)
  (symbol (lib_id "Conn:J") (at 100 100 0)
    (property "Reference" "J1") (property "Value" "MJ56881")))""")
        with self.assertRaises(ValueError):
            board_bom_export.export_bom(self.root, board_description_path=desc_path)

    def test_board_checks_auto_runs_once_in_one_machine_mode(self) -> None:
        head = "deadbeef" * 5
        rows = [None, {
            "at": "2026-11-27T23:00:00+00:00", "commit": head, "run_id": "local-1", "event": "local",
            "passed": True, "open": 0, "checks": [
                {"check": "DRC", "ok": True, "detail": "0 violations", "open": 0},
            ], "note": None,
        }]
        fake_state = types.SimpleNamespace(checks_for=lambda commit: rows.pop(0))
        with mock.patch.object(board_graph_actions.subprocess, "run",
                               return_value=types.SimpleNamespace(returncode=0, stdout=head.encode("ascii"), stderr=b"")), \
             mock.patch.object(board_graph, "open_state", return_value=fake_state), \
             mock.patch.object(board_graph, "place", return_value=self.root), \
             mock.patch.object(run_board_checks, "maybe_auto_run", return_value=None) as auto:
            found = board_graph_actions.board_checks(self.root)
        auto.assert_called_once_with(self.root)
        self.assertEqual((found["outcome"], found["findings"]), ("pass", []))

    def test_placement_snapshot_drc_silk_filter(self) -> None:
        report = {
            "violations": [
                {"type": "unconnected_items", "description": "Unconnected pad"},
                {"type": "silk_overlap", "description": "Silkscreen clipped by solder mask", "items": [{"description": "Text J1"}]},
                {"type": "silk_over_copper", "description": "Silkscreen over copper"},
                {"type": "clearance", "description": "Copper clearance"},
            ]
        }
        findings = board_placement_snapshot.parse_silkscreen_drc_report(report)
        self.assertEqual(len(findings), 2)
        self.assertIn("silk_overlap", findings[0])
        self.assertIn("silk_over_copper", findings[1])

    def test_sync_pcb_netlist_and_fp_lib_table_parsing(self) -> None:
        netlist = """(export (version "E")
  (components
    (comp (ref "J1") (value "MJ56881") (footprint "rj45_breakout:RJ45_SMD")
      (fields (field (name "Manufacturer") "Heling") (field (name "Supplier Part") "C501473")))
    (comp (ref "H1") (value "M3") (footprint "rj45_breakout:M3") (property (name "Description") (value "hole"))))
  (nets
    (net (code "1") (name "/PIN1") (node (ref "J1") (pin "1")))
    (net (code "2") (name "unconnected-(H1-Pad1)") (node (ref "H1") (pin "1")))))"""
        sch = """(kicad_sch (version 20250114)
  (symbol (lib_id "Conn:J") (at 10 10 0)
    (property "Reference" "J1") (property "Value" "MJ56881-B011")
    (property "Manufacturer Part" "MJ56881-B011-HLRN1-C") (property "Supplier" "LCSC"))
  (symbol (lib_id "Mech:M3") (at 20 10 0) (in_bom no)
    (property "Reference" "H1") (property "Value" "M3")))"""
        parsed = board_sync_pcb.parse_netlist(netlist, sch)
        by_ref = {c["ref"]: c for c in parsed["components"]}
        self.assertEqual(by_ref["J1"]["value"], "MJ56881-B011")
        self.assertEqual(by_ref["J1"]["fields"]["LCSC Part #"], "C501473")
        self.assertEqual(by_ref["J1"]["fields"]["Manufacturer Part"], "MJ56881-B011-HLRN1-C")
        self.assertTrue(by_ref["H1"]["exclude_from_bom"])
        self.assertEqual(parsed["nets"]["/PIN1"], [["J1", "1"]])

        tbl = self.root / "board" / "fp-lib-table"
        tbl.parent.mkdir(parents=True)
        tbl.write_text('(fp_lib_table (lib (name "rj45_breakout") (type "KiCad") (uri "${KIPRJMOD}/rj45_breakout.pretty")))')
        libs = board_sync_pcb.parse_fp_lib_table(tbl, tbl.parent)
        self.assertEqual(libs["rj45_breakout"], (tbl.parent / "rj45_breakout.pretty").resolve())

    def test_sync_pcb_worker_fab_fields_dnp_lcsc_models_and_back_face_flip(self) -> None:
        lib = self.root / "lib.pretty"
        lib.mkdir()
        (lib / "R1x1.kicad_mod").write_text(
            '(footprint "R1x1" (version 20240108) (generator "pcbnew") (layer "F.Cu")\n'
            '  (property "Reference" "REF**" (at 0 -1 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
            '  (property "Value" "R1x1" (at 0 1 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
            '  (attr smd)\n'
            '  (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask" "F.Paste"))\n'
            '  (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask" "F.Paste")))\n',
            encoding="utf-8",
        )
        pcb = self.root / "out.kicad_pcb"
        spec = {
            "pcb_path": str(pcb), "copper_layers": 2, "lib_dirs": {"lib": str(lib)},
            "replace_footprints": False, "prune": False, "nets": {"/N1": [["R1", "1"]]},
            "components": [{
                "ref": "R1", "value": "1k", "footprint": "lib:R1x1", "lib_nick": "lib",
                "fp_name": "R1x1", "dnp": False, "exclude_from_bom": False,
                "fields": {"Value": "1k", "Manufacturer": "Acme", "Supplier Part": "C1", "LCSC Part #": "C1"},
            }],
        }
        board_sync_pcb._sync_pcb_sexp(spec)
        text = pcb.read_text(encoding="utf-8")
        self.assertIn('(32 "B.Adhes" user "B.Adhesive")', text)
        self.assertIn('(net 1 "/N1")', text)
        for name in ("Manufacturer", "Supplier Part", "LCSC Part #"):
            block = text[text.index(f'(property "{name}"'):]
            block = block[:block.index("(effects")]
            self.assertIn("(hide yes)", block, name)
            self.assertIn('(layer "F.Fab")', block, name)

        stale = (lib / "R1x1.kicad_mod").read_text(encoding="utf-8").replace(
            "  (attr smd)",
            '  (property "LCSC Part #" "C999" (at 0 0 0) (layer "F.Fab") (hide yes))\n  (attr smd)\n  (model "lib.step")',
        )
        (lib / "R1x1.kicad_mod").write_text(stale, encoding="utf-8")
        pcb.write_text(pcb.read_text(encoding="utf-8").replace("(attr smd", '(model "own.step")\n\t\t(attr smd', 1), encoding="utf-8")
        dnp = dict(spec, replace_footprints=True)
        dnp["components"] = [dict(spec["components"][0], dnp=True,
                                  fields={"Value": "1k", "Manufacturer": "Acme", "Supplier Part": "C1"})]
        for replace in (True, False):
            board_sync_pcb._sync_pcb_sexp(dict(dnp, replace_footprints=replace))
            text = pcb.read_text(encoding="utf-8")
            self.assertEqual(text.count("(model "), 1, replace)
            self.assertIn('"own.step"', text)
            self.assertIn('(property "LCSC Part #" "C1"', text)
            self.assertNotIn("C999", text)

        flipped = pcb.read_text(encoding="utf-8").replace('(layer "F.Cu")', '(layer "B.Cu")', 1)
        flipped = flipped.replace("(at 100 100)", "(at 5 7 90)", 1)
        pcb.write_text(flipped, encoding="utf-8")
        board_sync_pcb._sync_pcb_sexp(dict(dnp, replace_footprints=True))
        tree = board_sync_pcb.kicad_sexp.parse(pcb.read_text(encoding="utf-8"))
        fp = board_sync_pcb.kicad_sexp.child(tree, "footprint")
        self.assertEqual(board_sync_pcb.kicad_sexp.child(fp, "layer"), ["layer", "B.Cu"])
        self.assertEqual(board_sync_pcb.kicad_sexp.child(fp, "at"), ["at", "5", "7", "90"])

        # KiCad 11 nightly (20261025+) uses (transform (translate X Y) (rotate R) (scale 1 1)) on footprints.
        k11 = '(kicad_pcb (version 20261025) (footprint "lib:R1x1" (layer "F.Cu") (transform (translate 117 125.2) (rotate 90) (scale 1 1)) (property "Reference" "J1")))'
        snap = board_placement_snapshot.extract_placement(k11)
        self.assertEqual(snap["parts"], {"J1": {"x": 117.0, "y": 125.2, "rotation": 90.0, "side": "front"}})

    def test_stale_stamp_compares_offset_dates_to_board_mtime(self) -> None:
        board = self.root / "demo.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")
        board_time = datetime.datetime(2026, 11, 27, 12, tzinfo=datetime.timezone.utc).timestamp()
        os.utime(board, (board_time, board_time))
        report = self.root / "drc.json"
        for date, stale in (("2026-11-27T17:29:59+05:30", True), ("2026-11-27T05:00:01-07:00", False)):
            with self.subTest(date=date):
                report.write_text(json.dumps({"date": date}), encoding="utf-8")
                os.utime(report, (board_time + 10, board_time + 10))
                reason = kicad_report_freshness.refuse_stale_stamp(report, board)
                if stale:
                    self.assertIn("says it was generated", reason)
                else:
                    self.assertIsNone(reason)

    def test_cli_report_stamp_detects_missing_or_changed_inputs_and_changed_report(self) -> None:
        board = self.root / "demo.kicad_pcb"
        sources = {
            "board_sha256": (board, b"(kicad_pcb)"),
            "schematic_sha256": (board.with_suffix(".kicad_sch"), b"(kicad_sch)"),
            "dru_sha256": (board.with_suffix(".kicad_dru"), b"(version 1)"),
            "project_sha256": (board.with_suffix(".kicad_pro"), b"{}"),
        }
        for path, content in sources.values():
            path.write_bytes(content)
        reports = self.root / "reports"
        reports.mkdir()
        report = reports / "drc.json"
        report.write_bytes(b'{"violations": []}')
        argv = ["kicad_report_freshness.py", "stamp", "--board", str(board), "--reports", str(reports),
                "--report", report.name]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kicad_report_freshness.main(), 0)

        provenance = kicad_report_freshness.load_provenance(reports)
        record = provenance[report.name]
        self.assertEqual(record["report_sha256"], kicad_report_freshness.sha256(report))
        self.assertEqual(kicad_report_freshness.classify(reports, board), {report.name: "fresh"})
        for key, (path, content) in sources.items():
            with self.subTest(input=key):
                self.assertEqual(record[key], kicad_report_freshness.sha256(path))
                path.write_bytes(content + b"\n")
                self.assertEqual(kicad_report_freshness.classify(reports, board), {report.name: "stale"})
                if path != board:
                    path.unlink()
                    self.assertEqual(kicad_report_freshness.source_hashes(board)[key], "absent")
                    self.assertEqual(kicad_report_freshness.classify(reports, board), {report.name: "stale"})
                path.write_bytes(content)
                incomplete = dict(record)
                del incomplete[key]
                kicad_report_freshness.save_provenance(reports, {report.name: incomplete})
                self.assertEqual(kicad_report_freshness.classify(reports, board), {report.name: "stale"})
                kicad_report_freshness.save_provenance(reports, provenance)

        kicad_report_freshness.save_provenance(reports, {report.name: {}})
        self.assertEqual(kicad_report_freshness.classify(reports, board), {report.name: "stale"})
        kicad_report_freshness.save_provenance(reports, provenance)
        report.write_bytes(b'{"violations": ["changed"]}')
        self.assertEqual(kicad_report_freshness.classify(reports, board), {report.name: "stale"})
        del record["report_sha256"]
        kicad_report_freshness.save_provenance(reports, provenance)
        self.assertEqual(kicad_report_freshness.classify(reports, board), {report.name: "stale"})

    def test_verify_prepare_stamps_checks_and_exclusions_fresh(self) -> None:
        board = self.root / "board" / "b.kicad_pcb"
        board.parent.mkdir(parents=True)
        board.write_text("(kicad_pcb (version 20260306))\n", encoding="utf-8")
        checks_dir = self.root / "board" / "reports" / "verification" / "checks"
        checks_dir.mkdir(parents=True)
        (checks_dir / "summary.json").write_text('{"pass": true}\n', encoding="utf-8")
        (checks_dir / "summary.md").write_text("# Summary\n", encoding="utf-8")
        excl = self.root / "board" / "reports" / "documented-drc-exclusions.json"
        res = board_verify_prepare.stamp_verification_outputs(checks_dir, excl, board)
        self.assertEqual(res["stamped_checks"], ["summary.json", "summary.md"])
        self.assertEqual(kicad_report_freshness.classify(checks_dir, board), {"summary.json": "fresh", "summary.md": "fresh"})
        self.assertEqual(kicad_report_freshness.classify(excl.parent, board)[excl.name], "fresh")
        for report in (checks_dir / "summary.json", checks_dir / "summary.md", excl):
            record = kicad_report_freshness.load_provenance(report.parent)[report.name]
            self.assertEqual(record["report_sha256"], kicad_report_freshness.sha256(report))
            report.write_bytes(report.read_bytes() + b"\n")
            self.assertEqual(kicad_report_freshness.classify(report.parent, board)[report.name], "stale")

    def test_kicad_preset_make_step_and_datasheet_render(self) -> None:
        written = board_kicad_preset.write_kicad_presets(self.root, "demo", "jlcpcb-2layer")
        self.assertEqual(len(written), 3)
        pro = json.loads((self.root / "board" / "demo.kicad_pro").read_text(encoding="utf-8"))
        self.assertEqual(pro["board"]["design_settings"]["rules"]["min_text_height"], 1.0)
        self.assertIn("(version 1)", (self.root / "board" / "demo.kicad_dru").read_text(encoding="utf-8"))
        self.assertEqual(board_kicad_preset.write_kicad_presets(self.root, "demo", "jlcpcb-2layer"), [])

        four = self.root / "four"
        self.assertEqual(len(board_kicad_preset.write_kicad_presets(four, "demo4", "jlcpcb-4layer")), 3)
        pro4 = json.loads((four / "board" / "demo4.kicad_pro").read_text(encoding="utf-8"))
        self.assertEqual(pro4["board"]["design_settings"]["stackup"]["copper_layer_count"], 4)
        self.assertEqual(pro4["board"]["design_settings"]["rules"]["min_clearance"], 0.1)
        self.assertEqual(pro4["net_settings"]["classes"][0]["clearance"], 0.127)
        self.assertEqual(pro4["net_settings"]["classes"][0]["track_width"], 0.15)
        self.assertEqual(board_sync_pcb._project_copper_layers(four / "board" / "demo4.kicad_pcb"), 4)

        step_txt = board_make_step.build_step_from_spec(
            "TEST_PART",
            [{"type": "box", "size": [10.0, 8.0, 5.0], "color": "black"}],
            project_name="Demo",
        )
        self.assertTrue(step_txt.startswith("ISO-10303-21;"))
        self.assertIn("PRODUCT('TEST_PART'", step_txt)

        pdf = self.root / "part.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        out_dir = self.root / "views"
        no_tools = board_part_fetch.render_datasheet(pdf, out_dir, which=lambda _: None)
        self.assertEqual(no_tools["pages"], [])

        def fake_run(cmd, **kwargs):
            if "pdftotext" in cmd[0]:
                pathlib.Path(cmd[-1]).write_text("HEIGHT 12.5mm\n", encoding="utf-8")
            elif "pdftoppm" in cmd[0]:
                pathlib.Path(f"{cmd[-1]}-1.png").write_bytes(b"PNG")
            return types.SimpleNamespace(returncode=0)

        with_tools = board_part_fetch.render_datasheet(pdf, out_dir, which=lambda n: f"/usr/bin/{n}", run=fake_run)
        self.assertEqual(with_tools["text"], "part.txt")
        self.assertEqual(with_tools["pages"], ["part_p-1.png"])

        big_pdf = self.root / "big.pdf"
        big_pdf.write_bytes(b"%PDF-1.4\n")
        big_lines = [f"Line {idx}\n".encode() for idx in range(4001)]
        big_res = board_part_fetch.render_datasheet(
            big_pdf, out_dir,
            which=lambda n: n if n == "pdftotext" else None,
            run=lambda cmd, **kw: (pathlib.Path(cmd[-1]).write_bytes(b"".join(big_lines)), types.SimpleNamespace(returncode=0))[1],
        )
        chunks = [(out_dir / name).read_bytes() for name in (big_res["text"], *big_res["text_continuations"])]
        self.assertEqual([c.count(b"\n") for c in chunks], [2000, 2000, 1])
        self.assertEqual(b"".join(chunks), b"".join(big_lines))

    def test_route_tasks_generates_open_connections_and_validates(self) -> None:
        import board_route_tasks
        pcb = self.root / "demo.kicad_pcb"
        pcb.write_text(
            '(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "/SIG1") (net 2 "GND")\n'
            '  (footprint "Lib:R1" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "/SIG1"))\n'
            '    (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (footprint "Lib:R2" (layer "F.Cu") (at 20 10)\n'
            '    (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "/SIG1"))\n'
            '    (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (segment (start 12 10) (end 22 10) (width 0.25) (layer "F.Cu") (net 2))\n'
            ')\n',
            encoding="utf-8",
        )
        out_dir = self.root / "tasks"
        summary = board_route_tasks.generate_tasks(pcb, out_dir, pours=[("B.Cu", "GND")], pad_exits="centered")
        self.assertEqual(summary["connections"], 1)
        self.assertEqual(summary["nets"], ["/SIG1"])
        self.assertEqual(board_route_tasks.validate_task_dir(out_dir, pcb), [])
        text = (out_dir / "01-batch.txt").read_text(encoding="utf-8")
        self.assertIn("Mode: ipc", text)
        self.assertIn("Pour: B.Cu GND", text)
        self.assertIn("Connection: /SIG1 R1.1 -> R2.1", text)
        self.assertIn("Pad exits: centered", text)

        bad_dir = self.root / "bad_tasks"
        bad_dir.mkdir()
        (bad_dir / "01.txt").write_text("Mode: ipc\nConnection: /SIG1 R99.1 -> R2.1\n", encoding="utf-8")
        errs = board_route_tasks.validate_task_dir(bad_dir, pcb)
        self.assertTrue(any("unknown pad 'R99.1'" in e for e in errs))

    def test_routing_finish_cleans_temps_and_infers_nets(self) -> None:
        import board_routing_finish
        bdir = self.root / "board"
        bdir.mkdir()
        (bdir / ".review-abc.kicad_pcb").write_text("x", encoding="utf-8")
        (bdir / ".review-abc.kicad_pro").write_text("x", encoding="utf-8")
        (bdir / "demo.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
        cleaned = board_routing_finish.clean_review_temps(bdir)
        self.assertEqual(cleaned, [".review-abc.kicad_pcb", ".review-abc.kicad_pro"])
        self.assertTrue((bdir / "demo.kicad_pcb").is_file())

        tdir = self.root / "tasks"
        tdir.mkdir()
        (tdir / "01.txt").write_text("Mode: ipc\nPour: B.Cu GND\nConnection: /SIG1 R1.1 -> R2.1\n", encoding="utf-8")
        self.assertEqual(board_routing_finish.infer_nets_from_tasks(tdir), ["GND", "SIG1"])

    def test_place_apply_updates_outline_footprints_flip_and_silkscreen(self) -> None:
        import board_place_apply
        sample = (
            '(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (gr_rect (start 0 0) (end 10 10) (stroke (width 0.15) (type default)) (fill no) (layer "Edge.Cuts"))\n'
            '  (footprint "Lib:R1" (layer "F.Cu") (transform (translate 5 5) (rotate 0) (scale 1 1))\n'
            '    (property "Reference" "R1" (at 0 -1) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
            '    (property "Value" "10k" (at 0 1) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at 0 1) (size 1 1) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n'
        )
        spec = {
            "outline": {"x": 0, "y": 0, "width": 30, "height": 20, "corner_radius": 2.0},
            "footprints": {
                "R1": {
                    "x": 15.0, "y": 10.0, "rotation": 90.0, "side": "back",
                    "ref_offset": [0, -2.0], "value_hide": True,
                }
            },
            "texts": [
                {"text": "DEMO", "x": 15.0, "y": 3.0, "layer": "F.SilkS", "size": 1.2, "thickness": 0.18},
                {"text": "BACK", "x": 15.0, "y": 17.0, "layer": "B.SilkS", "size": 1.0, "thickness": 0.15},
            ],
        }
        updated, summary = board_place_apply.apply_placement_spec(sample, spec)
        self.assertEqual(summary, {"outline_items": 8, "footprints_updated": 1, "texts_added": 2})
        self.assertNotIn("(transform", updated)
        self.assertIn('(layer "B.Cu")', updated)
        self.assertIn("(justify mirror)", updated)
        snap = board_placement_snapshot.extract_placement(updated)
        self.assertEqual(snap["parts"]["R1"], {"x": 15.0, "y": 10.0, "rotation": 90.0, "side": "back"})
        self.assertEqual(board_placement_snapshot.silkscreen_minimum_findings(updated), [])

    def test_sync_pcb_exclude_from_sim_kicad11_lib_table_and_parity(self) -> None:
        sch = (
            '(kicad_sch (version 20231120)\n'
            '  (symbol (lib_id "Mechanical:MountingHole") (at 10 10 0) (in_bom no) (on_board yes) (exclude_from_sim yes)\n'
            '    (property "Reference" "H1" (at 0 0 0))\n'
            '    (property "Value" "M3" (at 0 0 0))\n'
            '  )\n'
            ')\n'
        )
        net = '(export (components (comp (ref "H1") (value "M3") (footprint "proj:MH_M3"))) (nets))'
        parsed = board_sync_pcb.parse_netlist(net, sch)
        self.assertTrue(parsed["components"][0]["exclude_from_bom"])
        self.assertTrue(parsed["components"][0]["exclude_from_sim"])

        lib = self.root / "proj.pretty"
        lib.mkdir()
        (lib / "MH_M3.kicad_mod").write_text(
            '(footprint "MH_M3" (layer "F.Cu")\n'
            '  (property "Reference" "REF**" (at 0 0) (layer "F.SilkS"))\n'
            '  (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))\n'
            ')\n',
            encoding="utf-8",
        )
        pcb = self.root / "mh.kicad_pcb"
        board_sync_pcb._sync_pcb_sexp({
            "pcb_path": str(pcb),
            "copper_layers": 2,
            "components": parsed["components"],
            "nets": {},
            "lib_dirs": {"proj": str(lib)},
            "replace_footprints": False,
            "prune": False,
        })
        text = pcb.read_text(encoding="utf-8")
        self.assertIn("(attr through_hole exclude_from_bom exclude_from_sim)", text)

        table = self.root / "fp-lib-table"
        board_sync_pcb._ensure_fp_lib_table(table, lib)
        self.assertTrue(table.is_file())
        self.assertIn('${KIPRJMOD}/proj.pretty', table.read_text(encoding="utf-8"))
        table.write_text(
            '(fp_lib_table (version 7)\n'
            '  (lib (name "MountingHole")(type "KiCad")(uri "${KICAD11_FOOTPRINT_DIR}/MountingHole.pretty")(options "")(descr ""))\n'
            ')\n',
            encoding="utf-8",
        )
        libs = board_sync_pcb.parse_fp_lib_table(table, self.root)
        self.assertNotIn("${KICAD11_FOOTPRINT_DIR}", str(libs["MountingHole"]))

        pcb.with_suffix(".kicad_sch").write_text(sch, encoding="utf-8")
        fake_invoke = self.root / "fake_invoke.py"
        fake_invoke.write_text("", encoding="utf-8")

        def fake_run(cmd, **kwargs):
            out = pathlib.Path(cmd[cmd.index("--output") + 1])
            out.write_text(json.dumps({
                "schematic_parity": [
                    {"type": "footprint_symbol_mismatch", "description": "Exclude from simulation differs", "items": [{"description": "Footprint H1"}]}
                ]
            }), encoding="utf-8")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch("board_sync_pcb.subprocess.run", side_effect=fake_run):
            parity = board_sync_pcb._check_schematic_parity(self.root, fake_invoke, pcb)
        self.assertEqual(parity["parity_status"], "mismatches")
        self.assertEqual(parity["parity_mismatches"], ["Exclude from simulation differs (Footprint H1)"])

    def test_sync_pcb_falls_back_to_an_unlisted_stock_library(self) -> None:
        stock = self.root / "stock"
        mounting_holes = stock / "MountingHole.pretty"
        mounting_holes.mkdir(parents=True)
        (mounting_holes / "MH_M3.kicad_mod").write_text(
            '(footprint "MH_M3" (layer "F.Cu") (pad "" np_thru_hole circle (drill 3.2)))',
            encoding="utf-8",
        )
        table = self.root / "fp-lib-table"
        table.write_text('(fp_lib_table (version 7) (lib (name "proj") (uri "${KIPRJMOD}/proj.pretty")))', encoding="utf-8")
        pcb = self.root / "test.kicad_pcb"
        netlist = '(export (components (comp (ref "H1") (footprint "MountingHole:MH_M3"))) (nets))'

        with mock.patch.object(board_sync_pcb, "_stock_fp_root", return_value=str(stock)):
            libs = board_sync_pcb.parse_fp_lib_table(table, self.root)
            self.assertNotIn("MountingHole", libs)
            summary = board_sync_pcb._sync_pcb_sexp({
                **board_sync_pcb.parse_netlist(netlist),
                "pcb_path": str(pcb),
                "lib_dirs": libs,
                "replace_footprints": False,
                "prune": False,
            })
        self.assertEqual(summary["added"], 1)
        self.assertIn('(footprint "MountingHole:MH_M3"', pcb.read_text(encoding="utf-8"))

    def test_sync_pcb_reloads_geometry_when_only_library_nickname_changes(self) -> None:
        pcb = self.root / "test.kicad_pcb"
        pcb.write_text(
            '(kicad_pcb (footprint "Old:Common" (layer "F.Cu") (at 8 9 45)'
            ' (property "Reference" "R1") (pad "1" smd rect (size 1 1))))',
            encoding="utf-8",
        )
        lib = self.root / "New.pretty"
        lib.mkdir()
        (lib / "Common.kicad_mod").write_text(
            '(footprint "Common" (layer "F.Cu") (pad "1" smd rect (size 2 3)))',
            encoding="utf-8",
        )
        netlist = '(export (components (comp (ref "R1") (footprint "New:Common"))) (nets))'
        board_sync_pcb._sync_pcb_sexp({
            **board_sync_pcb.parse_netlist(netlist),
            "pcb_path": str(pcb),
            "lib_dirs": {"New": lib},
            "replace_footprints": False,
            "prune": False,
        })
        board = kicad_sexp.parse(pcb.read_text(encoding="utf-8"))
        fp, = kicad_sexp.children(board, "footprint")
        pad, = kicad_sexp.children(fp, "pad")
        self.assertEqual(fp[1], "New:Common")
        self.assertEqual(kicad_sexp.child(fp, "at"), ["at", "8", "9", "45"])
        self.assertEqual(kicad_sexp.child(pad, "size"), ["size", "2", "3"])

    def test_sync_pcb_cli_reports_parity_errors_and_skips(self) -> None:
        paths = {
            "schematic": self.root / "source.kicad_sch",
            "pcb": self.root / "target.kicad_pcb",
            "footprint_table": self.root / "fp-lib-table",
            "footprint_library": self.root / "proj.pretty",
        }
        paths["schematic"].write_text("(kicad_sch)", encoding="utf-8")
        sibling = paths["pcb"].with_suffix(".kicad_sch")
        desc = types.SimpleNamespace(path=paths.__getitem__)
        for disabled, returncode, report, status, reason in (
            (True, 0, None, "skipped", ""),
            (False, 9, '{"schematic_parity": []}', "error", "CLI diagnostic"),
            (False, 0, None, "error", "did not write"),
            (False, 0, "invalid JSON", "error", "Expecting value"),
            (False, 0, "{}", "error", "expected a schematic_parity list"),
            (False, 0, '{"schematic_parity": []}', "ok", ""),
            (False, 0, '{"schematic_parity": [{"description": "Missing symbol"}]}', "mismatches", ""),
        ):
            with self.subTest(disabled=disabled, returncode=returncode, report=report, status=status):
                self.assertFalse(sibling.exists())

                def fake_run(cmd, **kwargs):
                    if "upgrade" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    output = pathlib.Path(cmd[cmd.index("--output") + 1])
                    if "netlist" in cmd:
                        output.write_text("(export (components) (nets))", encoding="utf-8")
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    self.assertNotEqual(status, "skipped")
                    if report is not None:
                        output.write_text(report, encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, returncode, "", "CLI diagnostic" if returncode else "")

                stdout, stderr = io.StringIO(), io.StringIO()
                flags = ["--json", "--no-parity-check"] if disabled else ["--json"]
                with mock.patch.object(board_sync_pcb, "ROOT", self.root), \
                        mock.patch.object(board_sync_pcb.board_description, "load", return_value=desc), \
                        mock.patch.object(board_sync_pcb.subprocess, "run", side_effect=fake_run), \
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = board_sync_pcb.main(flags)
                summary = json.loads(stdout.getvalue())
                self.assertEqual(code, 1 if status in ("error", "mismatches") else 0)
                self.assertEqual(summary["parity_status"], status)
                if status == "error":
                    self.assertIn(reason, summary["parity_error"])
                    self.assertIn(summary["parity_error"], stderr.getvalue())
                else:
                    self.assertNotIn("parity_error", summary)
                if status in ("ok", "skipped"):
                    self.assertTrue(paths["pcb"].is_file())
                    self.assertTrue(paths["footprint_table"].is_file())
                    paths["pcb"].unlink()
                    paths["footprint_table"].unlink()
                else:
                    self.assertFalse(paths["pcb"].exists())
                    self.assertFalse(paths["footprint_table"].exists())

    def test_sync_pcb_checks_explicit_schematic_before_publishing(self) -> None:
        paths = {
            "schematic": self.root / "target.kicad_sch",
            "pcb": self.root / "target.kicad_pcb",
            "footprint_table": self.root / "fp-lib-table",
            "footprint_library": self.root / "proj.pretty",
        }
        selected = self.root / "override.kicad_sch"
        selected.write_bytes(b'(kicad_sch (version 20250114) (sheet (property "Sheetfile" "sheet.kicad_sch")))\r\n')
        sheet = self.root / "sheet.kicad_sch"
        sheet.write_bytes(b"(kicad_sch (version 20250114))\r\n")
        paths["schematic"].write_bytes(b"(kicad_sch)\n")
        pcb, table = paths["pcb"], paths["footprint_table"]
        original_pcb = b"(kicad_pcb (version 20241229))\r\n"
        original_table = b"(fp_lib_table (version 7))\r\n"
        pcb.write_bytes(original_pcb)
        table.write_bytes(original_table)

        def fake_run(cmd, **kwargs):
            if "upgrade" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            output = pathlib.Path(cmd[cmd.index("--output") + 1])
            if "netlist" in cmd:
                self.assertEqual(pathlib.Path(cmd[-1]), selected.resolve())
                output.write_text('(export (components) (nets (net (name "NEW"))))', encoding="utf-8")
            else:
                staged = pathlib.Path(cmd[-1])
                self.assertNotEqual(staged, pcb)
                self.assertIn('"NEW"', staged.read_text(encoding="utf-8"))
                self.assertEqual(staged.with_suffix(".kicad_sch").read_bytes(), selected.read_bytes())
                self.assertEqual((staged.parent / sheet.name).read_bytes(), sheet.read_bytes())
                self.assertTrue((staged.parent / table.name).is_file())
                self.assertEqual(pcb.read_bytes(), original_pcb)
                output.write_text('{"schematic_parity": [{"description": "Missing symbol"}]}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        desc = types.SimpleNamespace(path=paths.__getitem__)
        with mock.patch.object(board_sync_pcb.board_description, "load", return_value=desc), \
                mock.patch.object(board_sync_pcb.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(board_sync_pcb.board_bom_export, "export_bom") as export:
            self.assertEqual(board_sync_pcb.sync_pcb(self.root, sch_path=selected, export_bom=True)["parity_status"], "mismatches")
            self.assertEqual(pcb.read_bytes(), original_pcb)
            self.assertEqual(table.read_bytes(), original_table)
            table.unlink()
            self.assertEqual(board_sync_pcb.sync_pcb(self.root, sch_path=selected)["parity_status"], "mismatches")
            self.assertEqual(pcb.read_bytes(), original_pcb)
            self.assertFalse(table.exists())
            export.assert_not_called()

    def test_model_path_resolves_configured_kicad11_directory(self) -> None:
        model = self.root / "Resistor.3dshapes" / "R.step"
        model.parent.mkdir()
        model.write_bytes(b"model")
        with mock.patch.dict(os.environ, {"KICAD11_3DMODEL_DIR": str(self.root)}):
            self.assertEqual(board_review_inputs.model_path(
                "${KICAD11_3DMODEL_DIR}/Resistor.3dshapes/R.step", self.root, self.root,
            ), (model.resolve(), True))

    def test_models_and_footprints_views_ignore_placement_and_nets(self) -> None:
        bri = board_review_inputs
        b1 = (
            '(kicad_pcb (footprint "lib:R1" (at 10 10) (attr smd) (property "Reference" "R1")'
            ' (pad "1" smd rect (at 0 0) (size 1 1) (net 1 "A")) (model "a.step")))'
        )
        b2 = (
            '(kicad_pcb (footprint "lib:R1" (at 20 30) (attr smd) (property "Reference" "R1")'
            ' (pad "1" smd rect (at 0 0) (size 1 1) (net 2 "B")) (model "a.step")))'
        )
        b3 = (
            '(kicad_pcb (footprint "lib:R1" (at 10 10) (attr smd) (property "Reference" "R1")'
            ' (pad "1" smd rect (at 0 0) (size 2 1) (net 1 "A")) (model "b.step")))'
        )
        self.assertEqual(bri.models_view(b1), bri.models_view(b2))
        self.assertNotEqual(bri.models_view(b1), bri.models_view(b3))
        self.assertEqual(bri.footprints_view(b1), bri.footprints_view(b2))
        self.assertNotEqual(bri.footprints_view(b1), bri.footprints_view(b3))
        self.assertNotEqual(bri.footprints_view(b1), bri.footprints_view(b1.replace('"Reference" "R1"', '"Reference" "R2"')))

    def test_render_board_views_skips_no_pour_without_zones_and_runs_in_parallel(self) -> None:
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools" / "kicad"))
        import render_board_views as rbv
        no_zone_pcb = self.root / "nz.kicad_pcb"
        no_zone_pcb.write_text('(kicad_pcb (layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (zone (keepout (tracks not_allowed))))\n', encoding="utf-8")
        out_nz = self.root / "out_nz.kicad_pcb"
        self.assertFalse(rbv.strip_zones(no_zone_pcb, out_nz))
        self.assertFalse(out_nz.exists())

        with_zone_pcb = self.root / "wz.kicad_pcb"
        with_zone_pcb.write_text('(kicad_pcb (layers (0 "F.Cu" signal)) (zone (net 1) (layer "F.Cu")) (zone (keepout (tracks not_allowed))))\n', encoding="utf-8")
        self.assertTrue(rbv.strip_zones(with_zone_pcb, out_nz))
        self.assertIn("(keepout", out_nz.read_text(encoding="utf-8"))
        self.assertNotIn('(net 1)', out_nz.read_text(encoding="utf-8"))

        out_dir = self.root / "renders"
        out_dir.mkdir()
        called: list[str] = []

        def fake_layer(board, layers, png):
            called.append(png.name)

        def fake_cli(*args):
            called.append(pathlib.Path(args[args.index("--output") + 1]).name)

        with mock.patch.object(rbv, "export_layer_view", side_effect=fake_layer), mock.patch.object(rbv, "cli", side_effect=fake_cli):
            rbv.render_views(no_zone_pcb, out_dir, quality="basic")
        self.assertIn("front_copper.png", called)
        self.assertIn("3d_top.png", called)
        self.assertNotIn("front_no_pour.png", called)

    def test_render_snapshot_prunes_stale_no_pour_views(self) -> None:
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools" / "kicad"))
        import render_board_views as rbv

        board = self.root / "test.kicad_pcb"
        out = self.root / "renders"
        out.mkdir()
        (out / "unrelated.png").write_bytes(b"unrelated")

        def fake_layer(board, layers, png):
            png.write_bytes(b"layer")

        def fake_cli(*args):
            pathlib.Path(args[args.index("--output") + 1]).write_bytes(b"3d")

        with mock.patch.object(rbv, "export_layer_view", side_effect=fake_layer), \
                mock.patch.object(rbv, "cli", side_effect=fake_cli):
            board.write_text('(kicad_pcb (zone (net 1) (layer "F.Cu")))', encoding="utf-8")
            rbv.render_snapshot(board, out, root=self.root)
            self.assertTrue((out / "front_no_pour.png").is_file())
            self.assertTrue((out / "back_no_pour.png").is_file())

            board.write_text("(kicad_pcb)", encoding="utf-8")
            rbv.render_snapshot(board, out, root=self.root)

        receipt = json.loads((out / "board-render.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {p.name for p in out.glob("*.png")},
            set(receipt["images"]) | {"unrelated.png"},
        )
        self.assertFalse((out / "front_no_pour.png").exists())
        self.assertFalse((out / "back_no_pour.png").exists())
        self.assertTrue((out / "front_copper.png").is_file())

    def _board_checks_fixture(self):
        import validate_board

        bdir = self.root / "board"
        bdir.mkdir(parents=True)
        pcb = bdir / "demo.kicad_pcb"
        sch = bdir / "demo.kicad_sch"
        pcb.write_text("(kicad_pcb (version 20260306))\n", encoding="utf-8")
        sch.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")
        reports = bdir / "reports"
        desc = types.SimpleNamespace(
            path={"reports": reports}.__getitem__, root=self.root, file=bdir / "board.json",
        )
        bc_dir = reports / "board_checks"
        bc_dir.mkdir(parents=True)
        report = bc_dir / "drc.json"

        def run_checks(*args):
            report.write_text('{"violations": []}\n', encoding="utf-8")
            return [validate_board.result("DRC", True, "0 violations", report)]

        with mock.patch.object(validate_board, "BOARD", pcb), \
                mock.patch.object(validate_board, "DESCRIPTION", desc), \
                mock.patch.object(validate_board, "_run_board_checks", side_effect=run_checks), \
                mock.patch.object(sys, "argv", ["validate_board.py", "--out", str(bc_dir)]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(validate_board.main(), 0)
        return desc, reports / "verification" / "checks", pcb, report

    def test_verify_prepare_reuses_fresh_board_checks_when_hashes_match(self) -> None:
        desc, checks_dir, pcb, report = self._board_checks_fixture()
        summary_path = report.parent / "summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(summary["source_hashes"], kicad_report_freshness.source_hashes(pcb))
        self.assertEqual(set(summary["report_sha256s"]), {"drc.json", "summary.md"})
        summary["source_hashes"] = {key: digest.swapcase() for key, digest in summary["source_hashes"].items()}
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
        self.assertTrue(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
        self.assertEqual((checks_dir / "summary.json").read_bytes(), summary_path.read_bytes())
        self.assertEqual((checks_dir / "drc.json").read_bytes(), report.read_bytes())

        dru = pcb.with_suffix(".kicad_dru")
        dru.write_text('(version 1)\n(rule "new")\n', encoding="utf-8")
        old_time = summary_path.stat().st_mtime - 5
        os.utime(dru, (old_time, old_time))
        self.assertFalse(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
        dru.unlink()

        pcb.write_text("(kicad_pcb (version 20260306) (net 1 \"A\"))\n", encoding="utf-8")
        self.assertFalse(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))

    def test_verify_prepare_rejects_missing_report_hashes_and_changed_bytes(self) -> None:
        desc, checks_dir, pcb, report = self._board_checks_fixture()
        summary_path = report.parent / "summary.json"
        summary_bytes = summary_path.read_bytes()
        summary = json.loads(summary_bytes)
        del summary["report_sha256s"]
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
        self.assertFalse(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
        summary_path.write_bytes(summary_bytes)
        report.write_bytes(report.read_bytes() + b"\n")
        self.assertFalse(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
        self.assertFalse(checks_dir.exists())

    def test_verify_prepare_reuses_the_commit_keyed_cache_on_clean_head(self) -> None:
        desc, checks_dir, pcb, report = self._board_checks_fixture()
        head = "0123456789abcdef" * 2 + "01234567"
        temp_output = self.root / "board-graph-checks" / head[:12]
        temp_output.parent.mkdir()
        report.parent.rename(temp_output)
        report.parent.mkdir()
        (report.parent / "summary.json").write_text('{"pass": true}', encoding="utf-8")
        with mock.patch.object(tempfile, "gettempdir", return_value=str(self.root)), \
                mock.patch.object(run_board_checks, "standing", return_value=(head, [" M some-file"])) as standing:
            self.assertFalse(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
            standing.return_value = (head, [])
            self.assertTrue(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
        self.assertEqual((checks_dir / report.name).read_bytes(), (temp_output / report.name).read_bytes())

    def test_verify_prepare_reuses_registered_artifact_after_head_moves_and_invalidates_on_parts_change(self) -> None:
        desc, checks_dir, pcb, report = self._board_checks_fixture()
        parts = self.root / "board" / "parts" / "parts.json"
        parts.parent.mkdir(parents=True, exist_ok=True)
        parts.write_text('{"parts": [{"ref": "R1"}]}\n', encoding="utf-8")
        orig_path = desc.path
        desc = types.SimpleNamespace(
            root=desc.root,
            file=desc.file,
            path=lambda key: parts if key == "parts_data" else orig_path(key),
        )
        # Rebuild summary with validation_inputs including parts_data
        val_in = kicad_report_freshness.validation_inputs(desc, board_path=pcb)
        val_sha = kicad_report_freshness.validation_digest(val_in)
        summary_path = report.parent / "summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["validation_inputs"] = val_in
        summary["validation_sha256"] = val_sha
        summary_path.write_text(json.dumps(summary), encoding="utf-8")

        # Move artifact to a commit-keyed cache under an OLD head, simulating HEAD advancing on a record-only commit.
        old_head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        new_head = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        cached = self.root / "board-graph-checks" / old_head[:12]
        cached.parent.mkdir()
        report.parent.rename(cached)
        with mock.patch.object(board_verify_prepare, "_registered_check_artifacts", return_value=[(cached, None)]), \
                mock.patch.object(run_board_checks, "standing", return_value=(new_head, [])):
            self.assertTrue(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
            # Also verify stamped provenance freshness invalidates on parts.json mutation (Codex #2)
            exclusions = self.root / "board" / "drc_exclusions.json"
            exclusions.write_text('{"accepted": []}\n', encoding="utf-8")
            board_verify_prepare.stamp_verification_outputs(checks_dir, exclusions, pcb, desc=desc)
            self.assertEqual(kicad_report_freshness.classify(checks_dir, pcb, desc=desc).get(report.name), "fresh")
            # Mutate parts.json while PCB/SCH/PRO/DRU stay identical: both reuse and freshness must reject!
            parts.write_text('{"parts": [{"ref": "R1"}, {"ref": "R2"}]}\n', encoding="utf-8")
            self.assertFalse(board_verify_prepare._reuse_board_checks(desc, checks_dir, pcb))
            self.assertEqual(kicad_report_freshness.classify(checks_dir, pcb, desc=desc).get(report.name), "stale")

    def test_kicad11_3dmodel_dir_resolves_across_all_callers(self) -> None:
        import board_review_inputs
        import board_space

        k11 = self.root / "k11_models"
        model_file = k11 / "Connector_RJ.3dshapes" / "RJ45.step"
        model_file.parent.mkdir(parents=True)
        model_file.write_text("ISO-10303-21;\n", encoding="utf-8")
        ref = "${KICAD11_3DMODEL_DIR}/Connector_RJ.3dshapes/RJ45.step"
        pcb_path = self.root / board_graph_actions.BOARD
        pcb_path.parent.mkdir(parents=True, exist_ok=True)
        pcb_path.write_text(
            f'(kicad_pcb (version 20260306) (footprint "lib:J1" (layer "F.Cu") '
            f'(property "Reference" "J1") (model "{ref}")))\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"KICAD11_3DMODEL_DIR": str(k11)}, clear=False):
            resolved, is_stock = board_review_inputs.resolve_model_path(ref, self.root / "board", self.root)
            self.assertEqual(resolved, model_file.resolve())
            self.assertTrue(is_stock)
            self.assertEqual(board_review_inputs.model_path(ref, self.root / "board", self.root), (model_file.resolve(), True))
            proj = board_graph_actions.Project(self.root)
            self.assertEqual(proj.model_files().get(ref), model_file.resolve())

    def test_sync_pcb_export_bom_atomic_on_bom_failure_and_localize_stock(self) -> None:
        import board_sync_pcb

        bdir = self.root / "board"
        bdir.mkdir(parents=True, exist_ok=True)
        pcb = bdir / "test.kicad_pcb"
        orig_pcb = "(kicad_pcb (version 20260306) (net 0 \"\"))\n"
        pcb.write_text(orig_pcb, encoding="utf-8")
        fp_table = bdir / "fp-lib-table"
        orig_table = "(fp_lib_table (version 7))\n"
        fp_table.write_text(orig_table, encoding="utf-8")
        sch_text = (
            '(kicad_sch (version 20231120) '
            '(symbol (lib_id "Device:R") (at 0 0 0) '
            '(property "Reference" "R1" (at 0 0 0)) '
            '(property "Value" "10k" (at 0 0 0)) '
            '(property "Footprint" "Resistor_SMD:R_0603" (at 0 0 0))))\n'
        )
        stock_dir = self.root / "stock_fps" / "Resistor_SMD.pretty"
        stock_dir.mkdir(parents=True)
        (stock_dir / "R_0603.kicad_mod").write_text('(footprint "R_0603" (layer "F.Cu"))\n', encoding="utf-8")
        lib_dir = bdir / "test.pretty"
        lib_dir.mkdir(parents=True)
        stage = self.root / "stage"
        stage.mkdir(parents=True)

        # 1. Localize stock footprint copies .kicad_mod into staged .pretty and rewrites schematic text
        parsed = {"components": [{"ref": "R1", "footprint": "Resistor_SMD:R_0603", "lib_nick": "Resistor_SMD", "fp_name": "R_0603"}]}
        libs: dict[str, pathlib.Path] = {}
        with mock.patch.object(board_sync_pcb, "_stock_fp_root", return_value=str(self.root / "stock_fps")), \
                mock.patch.object(board_sync_pcb.kicad_upgrade, "upgrade_footprint_library", return_value=False):
            new_sch, localized_mods, rewritten = board_sync_pcb._localize_stock_footprints(parsed, sch_text, libs, lib_dir, stage)
        self.assertEqual(rewritten, ["test:R_0603"])
        self.assertEqual(len(localized_mods), 1)
        self.assertIn('"test:R_0603"', new_sch)
        self.assertTrue((stage / "test.pretty" / "R_0603.kicad_mod").is_file())

        # 2. _publish_staged rolls back all outputs if a later target fails
        stage_pcb = self.root / "stage.kicad_pcb"
        stage_pcb.write_text("(kicad_pcb (version 20260306) (net 1 \"NEW\"))\n", encoding="utf-8")
        missing_stage = self.root / "does_not_exist.csv"
        with self.assertRaises(OSError):
            board_sync_pcb._publish_staged([(stage_pcb, pcb), (missing_stage, bdir / "bom.csv")])
        self.assertEqual(pcb.read_text(encoding="utf-8"), orig_pcb)
        self.assertEqual(fp_table.read_text(encoding="utf-8"), orig_table)

    def test_verify_prepare_main_runs_freshness_without_attribute_error(self) -> None:
        desc, checks_dir, pcb, report = self._board_checks_fixture()
        checks_dir.mkdir(parents=True, exist_ok=True)
        (checks_dir / report.name).write_bytes(report.read_bytes())
        exclusions = self.root / "board" / "drc_exclusions.json"
        exclusions.write_text('{"accepted": []}\n', encoding="utf-8")
        orig_path = desc.path
        full_desc = types.SimpleNamespace(
            root=desc.root,
            file=desc.file,
            path=lambda key: pcb if key == "pcb" else (exclusions if key == "drc_exclusions" else (checks_dir.parent.parent if key == "reports" else orig_path(key))),
        )
        out = io.StringIO()
        with mock.patch.object(board_verify_prepare, "ROOT", self.root), \
                mock.patch.object(board_verify_prepare.board_description, "load", return_value=full_desc), \
                mock.patch.object(board_verify_prepare.board_graph_actions, "freshness", return_value={"findings": []}) as fresh_mock, \
                contextlib.redirect_stdout(out):
            rc = board_verify_prepare.main(["--skip-validate", "--out", str(checks_dir), "--json"])
        self.assertEqual(rc, 0)
        fresh_mock.assert_called_once_with(self.root)
        self.assertEqual(json.loads(out.getvalue())["freshness_findings"], [])

    def test_verify_prepare_preserves_exclusions_bytes_and_sha256_while_bumping_mtime(self) -> None:
        board = self.root / "board" / "b.kicad_pcb"
        board.parent.mkdir(parents=True)
        board.write_text("(kicad_pcb (version 20260306))\n", encoding="utf-8")
        checks_dir = self.root / "board" / "reports" / "verification" / "checks"
        checks_dir.mkdir(parents=True)
        (checks_dir / "summary.json").write_text('{"pass": true}\n', encoding="utf-8")
        excl = self.root / "board" / "reports" / "documented-drc-exclusions.json"
        original_bytes = b'{"accepted_warning_refs": []}\n'
        excl.write_bytes(original_bytes)
        # Backdate exclusions older than board.kicad_pcb to force mtime refresh
        older = board.stat().st_mtime - 60
        os.utime(excl, (older, older))
        before_sha = kicad_report_freshness.sha256(excl)

        board_verify_prepare.stamp_verification_outputs(checks_dir, excl, board)
        self.assertEqual(excl.read_bytes(), original_bytes)
        self.assertEqual(kicad_report_freshness.sha256(excl), before_sha)
        self.assertGreaterEqual(excl.stat().st_mtime, board.stat().st_mtime)
        self.assertEqual(kicad_report_freshness.classify(excl.parent, board)[excl.name], "fresh")

    def test_sync_pcb_export_bom_creates_missing_exports_directory(self) -> None:
        bdir = self.root / "board"
        bdir.mkdir(parents=True, exist_ok=True)
        sch = bdir / "demo.kicad_sch"
        sch.write_text(
            '(kicad_sch (version 20250114)\n'
            '  (symbol (lib_id "Conn:J") (at 10 10 0)\n'
            '    (property "Reference" "J1") (property "Value" "HDR")\n'
            '    (property "Manufacturer" "Acme") (property "Manufacturer Part" "HDR-1")\n'
            '    (property "Supplier" "LCSC") (property "Supplier Part" "C12345")))\n',
            encoding="utf-8",
        )
        fp_lib = bdir / "demo.pretty"
        fp_lib.mkdir()
        (fp_lib / "HDR.kicad_mod").write_text(
            '(footprint "HDR" (layer "F.Cu") (attr smd)\n'
            '  (property "Reference" "REF**" (at 0 0) (layer "F.SilkS"))\n'
            '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask" "F.Paste")))\n',
            encoding="utf-8",
        )
        pcb = bdir / "demo.kicad_pcb"
        bom_target = bdir / "exports" / "demo-bom.csv"
        self.assertFalse(bom_target.parent.exists())
        paths = {
            "schematic": sch,
            "pcb": pcb,
            "footprint_table": bdir / "fp-lib-table",
            "footprint_library": fp_lib,
            "bom_export": bom_target,
        }
        desc = types.SimpleNamespace(path=paths.__getitem__)

        def fake_run(cmd, **kwargs):
            if "upgrade" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            output = pathlib.Path(cmd[cmd.index("--output") + 1])
            if "netlist" in cmd:
                output.write_text(
                    '(export (components (comp (ref "J1") (value "HDR") (footprint "demo:HDR") '
                    '(fields (field (name "Manufacturer") "Acme") (field (name "Manufacturer Part") "HDR-1") '
                    '(field (name "Supplier") "LCSC") (field (name "Supplier Part") "C12345")))) (nets))',
                    encoding="utf-8",
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(board_sync_pcb.board_description, "load", return_value=desc), \
                mock.patch.object(board_sync_pcb.subprocess, "run", side_effect=fake_run):
            summary = board_sync_pcb.sync_pcb(self.root, export_bom=True, check_parity=False)
        self.assertTrue(bom_target.is_file())
        self.assertEqual(summary["bom"]["fitted_components"], 1)
        self.assertEqual(summary["bom"]["pcb_mismatches"], [])

    def test_starter_gitattributes_preserves_crlf_step_bytes_across_worktrees(self) -> None:
        import hashlib
        import shutil

        proj = self.root / "proj"
        proj.mkdir()
        rc = board_graph_cli._run_init(proj, [])
        self.assertEqual(rc, 0)
        attrs = (proj / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.step -text", attrs)
        self.assertIn("*.stp -text", attrs)

        def git(*args: str) -> str:
            done = subprocess.run(["git", *args], cwd=str(proj), capture_output=True, text=True, check=True)
            return done.stdout.strip()

        git("init", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@local.invalid")
        step_bytes = b"ISO-10303-21;\r\nHEADER;\r\nENDSEC;\r\nDATA;\r\nENDSEC;\r\nEND-ISO-10303-21;\r\n"
        step = proj / "board" / "models" / "part.step"
        step.parent.mkdir(parents=True, exist_ok=True)
        step.write_bytes(step_bytes)
        git("add", ".gitattributes", "board/models/part.step")
        git("commit", "-m", "Add CRLF STEP")

        wt = self.root / "wt"
        git("worktree", "add", "--detach", str(wt), "HEAD")
        try:
            wt_bytes = (wt / "board" / "models" / "part.step").read_bytes()
            self.assertEqual(wt_bytes, step_bytes)
            self.assertEqual(hashlib.sha256(wt_bytes).hexdigest(), hashlib.sha256(step_bytes).hexdigest())
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=str(proj), capture_output=True, check=False)
            shutil.rmtree(wt, ignore_errors=True)

    def test_routing_finish_resolve_base_ref_falls_back_on_single_branch_build(self) -> None:
        import board_routing_finish

        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", str(bare)], capture_output=True, check=True)
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args: str) -> str:
            done = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
            return done.stdout.strip()

        git("init", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@local.invalid")
        git("remote", "add", "origin", str(bare))
        (repo / "README.md").write_text("seed\n", encoding="utf-8")
        git("add", "README.md")
        git("commit", "-m", "Seed without PCB")
        git("push", "-u", "origin", "main")

        git("checkout", "-b", "feat/build")
        board = repo / "board" / "demo.kicad_pcb"
        board.parent.mkdir(parents=True, exist_ok=True)
        board.write_text("(kicad_pcb (version 20260306))\n", encoding="utf-8")
        git("add", "board/demo.kicad_pcb")
        git("commit", "-m", "Placement")
        placement_sha = git("rev-parse", "HEAD")

        # Uncommitted routing edits -> HEAD is pre-routing base
        board.write_text('(kicad_pcb (version 20260306) (segment (start 0 0) (end 1 0)))\n', encoding="utf-8")
        self.assertEqual(board_routing_finish.resolve_base_ref("origin/main", board, repo), "HEAD")

        # Committed routing edits -> previous commit touching board is pre-routing base
        git("add", "board/demo.kicad_pcb")
        git("commit", "-m", "Routed")
        self.assertEqual(board_routing_finish.resolve_base_ref("origin/main", board, repo), placement_sha)

        # Explicit missing custom ref is NOT silently overridden
        self.assertEqual(board_routing_finish.resolve_base_ref("nonexistent-ref", board, repo), "nonexistent-ref")

    def test_placement_drc_blocks_on_silkscreen_and_error_violations(self) -> None:
        report = {
            "violations": [
                {"type": "unconnected_items", "severity": "error", "description": "Unconnected pad"},
                {"type": "silk_edge_clearance", "severity": "warning", "description": "Silkscreen clipped by board edge"},
                {"type": "copper_edge_clearance", "severity": "error", "description": "Copper too close to edge"},
            ]
        }
        structural, silk = board_placement_snapshot.parse_placement_drc_report(report)
        self.assertEqual(len(structural), 1)
        self.assertIn("copper_edge_clearance", structural[0])
        self.assertEqual(len(silk), 1)
        self.assertIn("silk_edge_clearance", silk[0])

        # placement-snapshot main() must exit 1 on KiCad DRC silkscreen violations even without --strict-silk
        pcb = self.root / "board" / "demo.kicad_pcb"
        pcb.parent.mkdir(parents=True, exist_ok=True)
        pcb.write_text('(kicad_pcb (footprint "lib:J1" (layer "F.Cu") (at 10 10 0) (property "Reference" "J1")))\n', encoding="utf-8")
        out_json = self.root / "board" / "owner_placement.json"
        with mock.patch.object(board_placement_snapshot, "structural_drc_findings", return_value=([], silk)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = board_placement_snapshot.main(["--board", str(pcb), "--out", str(out_json), "--no-render"])
        self.assertEqual(rc, 1)

        # board_graph_actions.placement() must fail when drc_check reports silkscreen DRC violations
        (self.root / board_graph_actions.BOARD).parent.mkdir(parents=True, exist_ok=True)
        (self.root / board_graph_actions.BOARD).write_text(pcb.read_text(encoding="utf-8"), encoding="utf-8")
        (self.root / board_graph_actions.PLACEMENT).write_text(
            json.dumps({"parts": {"J1": {"x": 10.0, "y": 10.0, "rotation": 0.0, "side": "front"}}}),
            encoding="utf-8",
        )
        res = board_graph_actions.placement(self.root, drc_check=lambda _: ([], silk))
        self.assertEqual(res["outcome"], "needs_lead")
        self.assertTrue(any("silk_edge_clearance" in f for f in res["findings"]))


if __name__ == "__main__":
    unittest.main()
