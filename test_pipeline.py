#!/usr/bin/env python3
"""Offline unit tests for pipeline.py, parts.py, and sim.py."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import custom_fp
import kicad_lib
import package
import parts
import pcb
import pipeline
import route
import sim
import threading
import time
import watch


class SimplePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_no_cache = os.environ.get("PARTS_NO_CACHE")
        os.environ["PARTS_NO_CACHE"] = "1"
        self._td = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._td.name) / "proj"
        (self.proj / "board").mkdir(parents=True)
        (self.proj / "docs").mkdir(parents=True)
        (self.proj / "board" / "saved.txt").write_text("original", encoding="utf-8")

    def tearDown(self) -> None:
        if self._old_no_cache is None:
            os.environ.pop("PARTS_NO_CACHE", None)
        else:
            os.environ["PARTS_NO_CACHE"] = self._old_no_cache
        self._td.cleanup()

    def test_save_as_accept_and_discard(self) -> None:
        draft = pipeline.save_as_draft(self.proj)
        (draft / "board" / "saved.txt").write_text("bad edit", encoding="utf-8")
        pipeline.discard_draft(draft)
        self.assertFalse(draft.exists())
        self.assertEqual((self.proj / "board" / "saved.txt").read_text(encoding="utf-8"), "original")

        draft2 = pipeline.save_as_draft(self.proj)
        (draft2 / "board" / "saved.txt").write_text("good edit", encoding="utf-8")
        pipeline.accept_draft(self.proj, draft2)
        self.assertFalse(draft2.exists())
        self.assertEqual((self.proj / "board" / "saved.txt").read_text(encoding="utf-8"), "good edit")

    def test_retry_passes_error_and_accepts_on_success(self) -> None:
        seen_errors: list[tuple[int, str]] = []

        def fake_do(draft: pathlib.Path, attempt: int, last_error: str) -> None:
            seen_errors.append((attempt, last_error))
            (draft / "circuit.json").write_text(json.dumps({"attempt": attempt}), encoding="utf-8")

        def fake_check(draft: pathlib.Path) -> tuple[bool, str]:
            data = json.loads((draft / "circuit.json").read_text(encoding="utf-8"))
            if data["attempt"] == 1:
                return False, "floating net VREF"
            return True, "ok"

        rc = pipeline.run_pipeline(self.proj, max_retries=2, do_fn=fake_do, check_fn=fake_check)
        self.assertEqual(rc, 0)
        self.assertIn((2, "floating net VREF"), seen_errors)
        self.assertEqual(json.loads((self.proj / "circuit.json").read_text(encoding="utf-8"))["attempt"], 2)
        self.assertFalse((self.proj / pipeline.DRAFT_DIR).exists())

    def test_exhausted_retries_discards_draft_and_preserves_saved_files(self) -> None:
        def bad_do(draft: pathlib.Path, attempt: int, last_error: str) -> None:
            (draft / "board" / "saved.txt").write_text("corrupted", encoding="utf-8")

        rc = pipeline.run_pipeline(self.proj, max_retries=2, do_fn=bad_do, check_fn=lambda *_: (False, "broken"))
        self.assertEqual(rc, 1)
        self.assertEqual((self.proj / "board" / "saved.txt").read_text(encoding="utf-8"), "original")
        self.assertFalse((self.proj / pipeline.DRAFT_DIR).exists())

    def test_agent_session_resumes_conversation_and_writes_transcript(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, cwd, env=None, timeout=900):
            calls.append(list(cmd))
            payload = {"conversation_id": "conv-123", "response": f"reply-{len(calls)}", "duration_seconds": 1.2}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        transcript = self.proj / "chat_design.txt"
        session = pipeline.AgentSession("DOER", self.proj, transcript=transcript)
        with mock.patch.object(pipeline, "run_cmd", side_effect=fake_run):
            rc1, r1 = session.say("first prompt")
            rc2, r2 = session.say("fix the floating net")

        self.assertEqual((rc1, r1), (0, "reply-1"))
        self.assertEqual((rc2, r2), (0, "reply-2"))
        self.assertNotIn("--resume", calls[0])
        self.assertIn("--resume", calls[1])
        self.assertIn("conv-123", calls[1])
        txt = transcript.read_text(encoding="utf-8")
        self.assertIn("DOER turn 1", txt)
        self.assertIn("DOER turn 2", txt)

    def test_parts_parsers_and_check_project(self) -> None:
        dk = parts.parse_digikey_product({
            "ManufacturerProductNumber": "TL072IDR",
            "Manufacturer": {"Name": "Texas Instruments"},
            "QuantityAvailable": 5000,
            "DatasheetUrl": "https://example.com/tl072.pdf",
            "Description": {"ProductDescription": "IC OPAMP JFET 2 CIRCUIT 8SOIC"},
            "ProductVariations": [
                {"DigiKeyProductNumber": "296-1775-2-ND", "MinimumOrderQuantity": 2500, "PackageType": {"Name": "Tape & Reel"}, "StandardPricing": [{"UnitPrice": 0.25}]},
                {"DigiKeyProductNumber": "296-1775-1-ND", "MinimumOrderQuantity": 1, "PackageType": {"Name": "Cut Tape"}, "StandardPricing": [{"UnitPrice": 0.55}]},
            ],
            "Parameters": [{"ParameterText": "Mounting Type", "ValueText": "Surface Mount"}, {"ParameterText": "Package / Case", "ValueText": "8-SOIC"}],
        })
        self.assertEqual(dk["sku"], "296-1775-1-ND")
        self.assertEqual(dk["unit_price_usd"], 0.55)
        pfs = parts.match_parametric_filters(
            [{"ParameterId": 14, "ParameterName": "Voltage - Rated", "FilterValues": [{"ValueId": "1", "ValueName": "16V"}, {"ValueId": "2", "ValueName": "25V"}, {"ValueId": "3", "ValueName": "50V"}]},
             {"ParameterId": 1, "ParameterName": "Resistance", "FilterValues": [{"ValueId": "10", "ValueName": "220 Ohms"}, {"ValueId": "11", "ValueName": "220 kOhms"}]}],
            {"Voltage - Rated": ">=25V", "Resistance": "220 Ohms"},
        )
        self.assertEqual(pfs, [{"ParameterId": 14, "FilterValues": [{"Id": "2"}, {"Id": "3"}]}, {"ParameterId": 1, "FilterValues": [{"Id": "10"}]}])

        dk_ready = {**dk, "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "pin_map": {"1": "1"}}
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"TL072IDR": dk_ready}}), encoding="utf-8")
        ok, msg = parts.check_project(self.proj)
        self.assertTrue(ok, msg)
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"TL072IDR": dk}, "unresolved": ["PCM5102A: 500"]}), encoding="utf-8")
        self.assertFalse(parts.check_project(self.proj)[0])
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"SW1": {**dk, "assembly": "panel_only"}}}), encoding="utf-8")
        self.assertFalse(parts.check_project(self.proj)[0])

        calls = []
        def fake_http(url, data=None, headers=None):
            body = json.loads(data.decode()) if data else {}
            calls.append(body)
            if body.get("Keywords") == "":
                return {"FilterOptions": {"ParametricFilters": [{"ParameterId": 1, "ParameterName": "Resistance", "FilterValues": [{"ValueId": "10", "ValueName": "220 Ohms"}]}]}}
            return {"Products": []}
        cache_path = self.proj / "cache.json"
        with mock.patch.object(parts, "_CACHE_FILE", cache_path), mock.patch.object(parts, "_CAT_CACHE", None), \
             mock.patch.object(parts, "_dk_headers", return_value={}), mock.patch.object(parts, "_http_json", side_effect=fake_http):
            parts.dk_search("0805", cat="resistor", params={"Resistance": "220 Ohms"})
            parts.dk_search("0603", cat="resistor", params={"Resistance": "220 Ohms"})
        self.assertEqual(len(calls), 3)

    def test_sim_netlist_and_spice_compile(self) -> None:
        bad_circuit = {"parts": {"R1": {"type": "resistor", "value": "10k", "pins": {"1": "VCC", "2": "FLOATING"}}}, "sim": {"checks": [{"dc": "VCC", "min": 4, "max": 5}]}}
        errs = sim.check_netlist(bad_circuit)
        self.assertTrue(any("GND" in e for e in errs))
        self.assertTrue(any("FLOATING" in e for e in errs))
        passive_breakout = {"parts": {"J1": {"type": "rj45", "pins": {"1": "P1"}}, "J2": {"type": "header", "pins": {"1": "P1"}}}}
        self.assertEqual(sim.check_netlist(passive_breakout), [])

        good_circuit = {
            "parts": {
                "R1": {"type": "resistor", "value": "10k", "pins": {"1": "VCC", "2": "VREF"}},
                "R2": {"type": "resistor", "value": "10k", "pins": {"1": "VREF", "2": "GND"}},
                "U1": {"type": "opamp", "part": "TL072", "pins": {"1": "OUT", "2": "OUT", "3": "VREF", "4": "GND", "8": "VCC"}},
            },
            "sim": {"supplies": [{"net": "VCC", "v": 9.0}], "checks": [{"dc": "VREF", "min": 4.2, "max": 4.8}]},
        }
        self.assertEqual(sim.check_netlist(good_circuit), [])
        deck = sim.compile_spice(good_circuit)
        self.assertIn("R_R1 n_vcc n_vref 10k", deck)
        self.assertIn("X_U1A n_vref n_out n_vcc 0 n_out OPAMP", deck)

    def test_led_and_header_constraints(self) -> None:
        h1 = parts.spec_to_digikey({"type": "header", "positions": 24})
        self.assertEqual(h1["params"]["Number of Positions"], "24")
        self.assertEqual(h1["params"]["Number of Rows"], "1")
        h2 = parts.spec_to_digikey({"type": "header", "positions": 20, "rows": 2})
        self.assertEqual(h2["params"]["Number of Rows"], "2")

        led_spec = parts.spec_to_digikey({"type": "led", "color": "red", "mount": "THT"})
        self.assertTrue(led_spec.get("single_led"))
        self.assertFalse(parts._ok_candidate({"package": "Radial - 3 Leads", "description": "LED GREEN/RED", "parameters": {"Color": "Green, Red", "Configuration": "Common Cathode"}}, led_spec))
        self.assertTrue(parts._ok_candidate({"package": "Radial", "description": "LED RED DIFFUSED 3MM T/H", "parameters": {"Color": "Red", "Configuration": "Standard"}}, led_spec))

        self.assertFalse(parts._ok_candidate({"parameters": {"Number of Positions": "24", "Number of Rows": "2"}}, h1))
        self.assertTrue(parts._ok_candidate({"parameters": {"Number of Positions": "24", "Number of Rows": "1"}}, h1))

    def test_kicad_lib_hydration_and_candidate_ranking(self) -> None:
        fp_dir = self.proj / "_kicad_fp"
        m_dir = self.proj / "_kicad_3d"
        for rel, body, has_step in (
            ("Resistor_SMD.pretty/R_0805_2012Metric.kicad_mod", '(pad "1" smd roundrect) (pad "2" smd roundrect)', True),
            ("Diode_SMD.pretty/D_SMA.kicad_mod", '(pad "1" smd roundrect) (pad "2" smd roundrect)', True),
            ("Connector_Audio.pretty/Jack_3.5mm_CUI_SJ1-3533NG_Horizontal.kicad_mod", '(pad "T" thru_hole) (pad "R" thru_hole) (pad "S" thru_hole)', False),
            ("Connector_Audio.pretty/Jack_3.5mm_CUI_SJ1-3523N_Horizontal.kicad_mod", '(pad "T" thru_hole) (pad "R" thru_hole) (pad "S" thru_hole)', True),
        ):
            p = fp_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
            if has_step:
                sp = m_dir / f"{p.parent.stem}.3dshapes" / f"{p.stem}.step"
                sp.parent.mkdir(parents=True, exist_ok=True)
                sp.write_text("STEP", encoding="utf-8")

        idx = kicad_lib.KiCadIndex(fp_dir, m_dir)
        d_hyd = kicad_lib.hydrate_part({"mpn": "SS14", "package": "DO-214AC, SMA", "assembly": "smt"}, {"type": "diode", "pins": {"A": "IN", "K": "OUT"}}, idx)
        self.assertEqual(d_hyd["hydration"], "stock_full")
        self.assertEqual(d_hyd["pin_map"], {"A": "2", "K": "1"})

        j_fp = kicad_lib.hydrate_part({"mpn": "SJ1-3533NG", "package": "", "assembly": "tht"}, {"type": "jack_3_5", "pins": {"Tip": "L", "Ring": "R", "Sleeve": "GND"}}, idx)
        self.assertEqual(j_fp["hydration"], "stock_fp")
        self.assertIsNone(j_fp["model_3d"])
        self.assertEqual(j_fp["pin_map"], {"Tip": "T", "Ring": "R", "Sleeve": "S"})

        j_full = kicad_lib.hydrate_part({"mpn": "SJ1-3523N", "package": "", "assembly": "tht"}, {"type": "jack_3_5", "pins": {"Tip": "L", "Ring": "R", "Sleeve": "GND"}}, idx)
        self.assertEqual(j_full["hydration"], "stock_full")
        self.assertIsNotNone(j_full["model_3d"])

        # Ranking: Tier 3 (stock=500) must beat Tier 2 (stock=10000) and Tier 0 (stock=50000)
        candidates = [
            {"mpn": "UNKNOWN-JACK", "supplier": "DigiKey", "sku": "U-ND", "manufacturer": "X", "stock": 50000, "unit_price_usd": 0.5, "assembly": "tht", "package": "", "description": "", "datasheet_url": "", "parameters": {}},
            {"mpn": "SJ1-3533NG", "supplier": "DigiKey", "sku": "3533-ND", "manufacturer": "CUI", "stock": 10000, "unit_price_usd": 0.8, "assembly": "tht", "package": "", "description": "", "datasheet_url": "", "parameters": {}},
            {"mpn": "SJ1-3523N", "supplier": "DigiKey", "sku": "3523-ND", "manufacturer": "CUI", "stock": 500, "unit_price_usd": 0.9, "assembly": "tht", "package": "", "description": "", "datasheet_url": "", "parameters": {}},
        ]
        with mock.patch.object(kicad_lib, "index", return_value=idx), mock.patch.object(parts, "dk_search", return_value=candidates), mock.patch.object(parts, "try_download_pdf", return_value=None):
            added, errors, _ = parts.resolve_specs(self.proj, [{"cat": "audio_jack", "q": "3.5mm stereo", "_cspec": {"type": "jack_3_5", "pins": {"Tip": "L", "Ring": "R", "Sleeve": "GND"}}}])
        self.assertEqual(errors, [])
        self.assertEqual(added[0]["mpn"], "SJ1-3523N")
        self.assertEqual(added[0]["hydration"], "stock_full")
        self.assertEqual(added[0]["pin_map"], {"Tip": "T", "Ring": "R", "Sleeve": "S"})

    def test_pcb_emit_and_fail_closed(self) -> None:
        fp_dir = self.proj / "_kicad_fp"
        m_dir = self.proj / "_kicad_3d"
        for rel, body in (
            ("Resistor_SMD.pretty/R_0805_2012Metric.kicad_mod", '(footprint "R_0805_2012Metric"\n\t(version 20260206)\n\t(generator "test")\n\t(layer "F.Cu")\n\t(property "Reference" "REF**")\n\t(property "Value" "R")\n\t(fp_rect (start -1.6 -0.9) (end 1.6 0.9) (layer "F.CrtYd"))\n\t(pad "1" smd roundrect (at -0.9 0) (size 1.0 1.4) (uuid "00000000-0000-0000-0000-000000000001"))\n\t(pad "2" smd roundrect (at 0.9 0) (size 1.0 1.4) (uuid "00000000-0000-0000-0000-000000000002"))\n)'),
            ("Diode_SMD.pretty/D_SMA.kicad_mod", '(footprint "D_SMA"\n\t(version 20260206)\n\t(layer "F.Cu")\n\t(property "Reference" "REF**")\n\t(property "Value" "D")\n\t(fp_rect (start -3.0 -1.5) (end 3.0 1.5) (layer "F.CrtYd"))\n\t(pad "1" smd roundrect (at -2 0) (size 1.5 1.7))\n\t(pad "2" smd roundrect (at 2 0) (size 1.5 1.7))\n)'),
            ("MountingHole.pretty/MountingHole_3.2mm_M3.kicad_mod", '(footprint "MountingHole_3.2mm_M3"\n\t(layer "F.Cu")\n\t(property "Reference" "H**")\n\t(property "Value" "M3")\n\t(fp_circle (center 0 0) (end 3.45 0) (layer "F.CrtYd"))\n\t(pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2))\n)'),
        ):
            p = fp_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        idx = kicad_lib.KiCadIndex(fp_dir, m_dir)

        (self.proj / "circuit.json").write_text(json.dumps({
            "name": "Test Board",
            "parts": {
                "D1": {"type": "diode", "part": "SS14", "pins": {"A": "VIN", "K": "VCC"}},
                "R1": {"type": "resistor", "value": "10k", "pins": {"1": "VCC", "2": "GND"}},
                "R2": {"type": "resistor", "value": "10k", "pins": {"1": "VCC", "2": "GND"}},
            },
        }), encoding="utf-8")
        # Missing footprint must fail loudly
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"SS14": {"mpn": "SS14", "refs": ["D1"], "footprint": None, "pin_map": None}}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            pcb.emit_pcb(self.proj, idx)

        # Hydrated parts emit valid KiCad 11 .kicad_pcb + placement.json with unique UUIDs
        (self.proj / "parts.json").write_text(json.dumps({"parts": {
            "SS14": {"mpn": "SS14", "refs": ["D1"], "footprint": "Diode_SMD:D_SMA", "pin_map": {"A": "2", "K": "1"}, "model_3d": None},
            "R10K": {"mpn": "R10K", "refs": ["R1", "R2"], "footprint": "Resistor_SMD:R_0805_2012Metric", "pin_map": {"1": "1", "2": "2"}, "model_3d": None},
        }}), encoding="utf-8")
        pcb_path, meta, _ = pcb.emit_pcb(self.proj, idx)
        txt = pcb_path.read_text(encoding="utf-8")
        self.assertIn("(version 20261025)", txt)
        self.assertIn('(net "VCC")', txt)
        self.assertIn('(net "GND")', txt)
        self.assertIn('(layer "Edge.Cuts")', txt)
        import re as _re
        uuids = _re.findall(r'\(uuid\s+"([^"]+)"\)', txt)
        self.assertEqual(len(uuids), len(set(uuids)))

        # Placement override applies exact coordinates
        pl = json.loads((self.proj / "placement.json").read_text(encoding="utf-8"))
        pl["parts"]["D1"].update({"x": 22.5, "y": 15.0, "rot": 90.0})
        (self.proj / "placement.json").write_text(json.dumps(pl), encoding="utf-8")
        pcb_path, _, _ = pcb.emit_pcb(self.proj, idx)
        self.assertIn("(translate 22.500 15.000)", pcb_path.read_text(encoding="utf-8"))

    def test_speculate_cancels_on_gate_fail_and_keeps_on_pass(self) -> None:
        aborted = threading.Event()
        def slow_downstream(cancel: threading.Event):
            for _ in range(50):
                if cancel.is_set():
                    aborted.set()
                    return "aborted"
                time.sleep(0.01)
            return "finished"

        ok, msg, res = pipeline.speculate(lambda: (False, "sim failed"), slow_downstream)
        self.assertFalse(ok)
        self.assertEqual(msg, "sim failed")
        self.assertIsNone(res)
        self.assertTrue(aborted.is_set())

        ok2, msg2, res2 = pipeline.speculate(lambda: (True, "ok"), lambda cancel: "routed")
        self.assertTrue(ok2)
        self.assertEqual(res2, "routed")

    def test_grid_router_two_layer_via_and_cancel(self) -> None:
        # Two crossing nets (NET_A horizontal, NET_B vertical) + 3-pin VCC + SMD GND
        pads = [
            route.Pad(6.0, 15.0, 5.4, 14.4, 6.6, 15.6, "NET_A", (0,)),
            route.Pad(34.0, 15.0, 33.4, 14.4, 34.6, 15.6, "NET_A", (0,)),
            route.Pad(20.0, 5.0, 19.4, 4.4, 20.6, 5.6, "NET_B", (0,)),
            route.Pad(20.0, 25.0, 19.4, 24.4, 20.6, 25.6, "NET_B", (0,)),
            route.Pad(10.0, 8.0, 9.4, 7.4, 10.6, 8.6, "VCC", (0,)),
            route.Pad(30.0, 8.0, 29.4, 7.4, 30.6, 8.6, "VCC", (0,)),
            route.Pad(30.0, 22.0, 29.4, 21.4, 30.6, 22.6, "VCC", (0,)),
            route.Pad(10.0, 22.0, 9.4, 21.4, 10.6, 22.6, "GND", (0,)),
        ]
        res = route.GridRouter(40.0, 30.0, pads).route_all()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["failed_nets"], [])
        self.assertTrue(res["has_gnd_zone"])
        self.assertGreater(len(res["tracks"]), 0)
        self.assertGreaterEqual(len(res["vias"]), 1)  # SMD GND escape via (and/or crossing via)

        ev = threading.Event()
        ev.set()
        res_cancel = route.GridRouter(40.0, 30.0, pads).route_all(cancel=ev)
        self.assertFalse(res_cancel["ok"])
        self.assertTrue(res_cancel.get("cancelled"))

    def test_grid_router_no_float_staircase(self) -> None:
        import math
        # Open diagonal+vertical corridor matching 00_rj45_breakout P1_WO + adjacent P2_O obstacle
        pads = [
            route.Pad(21.43, 16.385, 21.125, 14.86, 21.735, 17.91, "P1_WO", (0,)),
            route.Pad(16.11, 33.655, 15.61, 32.40, 16.61, 34.91, "P1_WO", (0,)),
            route.Pad(22.45, 16.385, 22.145, 14.86, 22.755, 17.91, "P2_O", (0,)),
            route.Pad(18.65, 30.345, 18.15, 29.09, 19.15, 31.60, "P2_O", (0,)),
        ]
        res = route.GridRouter(50.0, 40.0, pads).route_all()
        self.assertTrue(res["ok"], res)
        p1_segs = [t for t in res["tracks"] if t[0] == "P1_WO"]
        self.assertLessEqual(len(p1_segs), 5, p1_segs)
        tiny_jogs = [t for t in p1_segs if 0.1 < math.hypot(t[4] - t[2], t[5] - t[3]) < 0.6]
        self.assertEqual(tiny_jogs, [], f"unexpected staircase jogs: {tiny_jogs}")

    def test_mouser_parser_and_spec_translation(self) -> None:
        m = parts.parse_mouser_product({
            "ManufacturerPartNumber": "M-0805K1002FST1",
            "MouserPartNumber": "71-M-0805K1002FST1",
            "Manufacturer": "Vishay",
            "AvailabilityInStock": "199",
            "Category": "Thick Film Resistors - SMD",
            "Description": "Thick Film Resistors - SMD M-0805 100PPM 10K 1%",
            "DataSheetUrl": "https://example.com/r.pdf",
            "PriceBreaks": [{"Quantity": 1, "RawPrice": 0.12}],
            "ProductAttributes": [],
            "LifecycleStatus": None,
        })
        self.assertEqual(m["supplier"], "Mouser")
        self.assertEqual(m["package"], "0805")
        self.assertEqual(m["assembly"], "smt")
        self.assertEqual(m["stock"], 199)
        obs = parts.parse_mouser_product({"ManufacturerPartNumber": "OLD", "AvailabilityInStock": "50", "LifecycleStatus": "Obsolete"})
        self.assertEqual(obs["stock"], 0)
        tl = parts.parse_mouser_product({
            "ManufacturerPartNumber": "TL072ACDT", "MouserPartNumber": "511-TL072ACDT",
            "Manufacturer": "STMicroelectronics", "AvailabilityInStock": "142493",
            "Category": "Operational Amplifiers - Op Amps", "Description": "Dual Low Noise JFET",
            "ImagePath": "https://www.mouser.com/images/mouserelectronics/images/SO_8_t.jpg",
            "DataSheetUrl": "", "ProductDetailUrl": "https://www.mouser.com/TL072ACDT",
            "Reeling": True, "PriceBreaks": [{"Quantity": 1, "RawPrice": 0.80}], "ProductAttributes": [],
        })
        self.assertEqual((tl["assembly"], tl["package"], tl["stock"]), ("smt", "8-SOIC", 142493))
        self.assertIn("24", parts.spec_to_mouser({"type": "header", "positions": 24})["q"])

    def test_custom_fp_generates_mod_step_and_emits_pcb(self) -> None:
        (self.proj / "circuit.json").write_text(json.dumps({
            "name": "MIDI Test",
            "parts": {"J3": {"type": "midi_din", "pins": {"4": "MIDI_4", "5": "MIDI_5"}}},
        }), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"KMDVLX-5S-N-1": {"mpn": "KMDVLX-5S-N-1", "refs": ["J3"], "footprint": None, "pin_map": None}}}), encoding="utf-8")
        # Overlapping pads must fail loudly
        with self.assertRaises(ValueError):
            custom_fp.write_custom_footprint(self.proj, "KMDVLX-5S-N-1", {
                "body": {"xmin": -7.0, "ymin": -7.0, "xmax": 7.0, "ymax": 7.0, "height_mm": 14.0},
                "pads": [{"num": "2", "x": 2.85, "y": 0.30, "drill": 1.0, "size": 1.8}, {"num": "4", "x": 2.35, "y": 1.90, "drill": 1.0, "size": 1.8}],
                "pin_map": {"4": "4"},
            })
        res = custom_fp.write_custom_footprint(self.proj, "KMDVLX-5S-N-1", {
            "body": {"xmin": -9.0, "ymin": -7.0, "xmax": 9.0, "ymax": 7.0, "height_mm": 15.0},
            "pads": [{"num": "4", "x": -2.5, "y": 0.0, "drill": 1.0, "size": 1.8}, {"num": "5", "x": 2.5, "y": 0.0, "drill": 1.0, "size": 1.8}],
            "pin_map": {"4": "4", "5": "5"},
        })
        self.assertEqual(res["footprint"], "local:KMDVLX-5S-N-1")
        self.assertEqual(res["model_3d"], "board/models/KMDVLX-5S-N-1.step")
        self.assertIn("ISO-10303-21;", (self.proj / res["model_3d"]).read_text(encoding="utf-8"))
        pcb_path, _, _ = pcb.emit_pcb(self.proj, kicad_lib.KiCadIndex(None, None))
        self.assertIn('(net "MIDI_4")', pcb_path.read_text(encoding="utf-8"))

    def test_package_bom_and_cpl_generation(self) -> None:
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"R1": {"type": "resistor", "value": "10k"}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"R10K": {"manufacturer": "Yageo", "supplier": "Mouser", "sku": "Y-1", "assembly": "smt", "footprint": "Resistor_SMD:R_0805_2012Metric", "description": "10k", "refs": ["R1"]}}}), encoding="utf-8")
        (self.proj / "board" / "test.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")

        def fake_run(cmd, **kw):
            out = pathlib.Path(cmd[cmd.index("-o") + 1])
            if "gerbers" in cmd:
                (out / "test-F_Cu.gtl").write_text("G04*", encoding="utf-8")
                (out / "test-F_Silkscreen.gto").write_text("G04*", encoding="utf-8")
            elif "drill" in cmd:
                (out / "test-PTH.drl").write_text("M48", encoding="utf-8")
            elif "ipcd356" in cmd:
                out.write_text("P  JOB", encoding="utf-8")
            elif "pos" in cmd:
                out.write_text("Ref,Val,Package,PosX,PosY,Rot,Side\nR1,10k,0805,10.0,20.0,0.0,top\nH1,M3,MH,4.0,4.0,0.0,top\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(package.subprocess, "run", side_effect=fake_run):
            rep = package.package_project(self.proj, skip_drc=True)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["bom_rows"], 1)
        self.assertEqual(rep["cpl_rows"], 1)
        self.assertTrue((self.proj / "board" / "fab" / "SHA256SUMS.txt").is_file())

    def test_grid_router_fine_pitch_tssop(self) -> None:
        # 5 consecutive 0.65mm-pitch TSSOP-20 pads (1.475 x 0.400mm) + remote targets
        pads = [
            route.Pad(20.0, 12.000, 19.262, 11.800, 20.738, 12.200, "NET1", (0,)),
            route.Pad(20.0, 12.650, 19.262, 12.450, 20.738, 12.850, "GND", (0,)),
            route.Pad(20.0, 13.300, 19.262, 13.100, 20.738, 13.500, "GND", (0,)),
            route.Pad(20.0, 13.950, 19.262, 13.750, 20.738, 14.150, "NET2", (0,)),
            route.Pad(20.0, 14.600, 19.262, 14.400, 20.738, 14.800, "NET3", (0,)),
            route.Pad(8.0, 10.0, 7.5, 9.5, 8.5, 10.5, "NET1", (0,)),
            route.Pad(8.0, 15.0, 7.5, 14.5, 8.5, 15.5, "NET2", (0,)),
            route.Pad(8.0, 20.0, 7.5, 19.5, 8.5, 20.5, "NET3", (0,)),
        ]
        res = route.GridRouter(35.0, 25.0, pads).route_all()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["failed_nets"], [])

        # Power track (0.50mm) near board edge must maintain >= 0.50mm copper-to-edge clearance
        edge_pads = [
            route.Pad(2.0, 1.5, 1.5, 1.0, 2.5, 2.0, "V9", (0, 1)),
            route.Pad(22.0, 1.5, 21.5, 1.0, 22.5, 2.0, "V9", (0, 1)),
            route.Pad(12.0, 3.0, 10.0, 1.8, 14.0, 4.2, "BLK", (0, 1)),
        ]
        eres = route.GridRouter(25.0, 15.0, edge_pads).route_all()
        self.assertTrue(eres["ok"], eres)
        for _net, _lay, x1, y1, x2, y2, w in eres["tracks"]:
            for x, y in ((x1, y1), (x2, y2)):
                self.assertGreaterEqual(min(x, 25.0 - x, y, 15.0 - y) - w / 2.0, 0.50 - 1e-6)
        for _net, vx, vy in eres["vias"]:
            self.assertGreaterEqual(min(vx, 25.0 - vx, vy, 15.0 - vy) - 0.30, 0.50 - 1e-6)

    def test_pass1_pass2_subtractive_invariants(self) -> None:
        # 1. R-notation & numeric normalization
        self.assertEqual(parts._norm_r("4k7"), "4.7 kOhms")
        self.assertEqual(parts._norm_r("4R7"), "4.7 Ohms")
        self.assertEqual(parts._norm_r("2M2"), "2.2 MOhms")
        self.assertEqual(parts._norm_r("1000"), "1 kOhms")
        self.assertEqual(parts._num_val("1,000V"), 1000.0)
        self.assertAlmostEqual(parts._num_val("10μF"), 1e-5)

        # 2. Numeric sorting before [:12] slice in match_parametric_filters
        fvs = [{"ValueId": str(i), "ValueName": f"{v}V"} for i, v in enumerate((1000, 800, 630, 500, 450, 400, 350, 250, 200, 160, 100, 63, 50, 35, 25))]
        pfs = parts.match_parametric_filters([{"ParameterId": 1, "ParameterName": "Voltage - Rated", "FilterValues": fvs}], {"Voltage - Rated": ">=25V"})
        picked_ids = {x["Id"] for x in pfs[0]["FilterValues"]}
        self.assertIn("14", picked_ids)  # 25V kept!
        self.assertIn("12", picked_ids)  # 50V kept!

        # 3. Word boundaries: "Small Signal" DO-35 is THT, not SMA/smt; 28-SOIC != 8-SOIC; 0.100W != 2.54mm pitch
        d = parts.parse_mouser_product({
            "ManufacturerPartNumber": "1N4148", "AvailabilityInStock": "5000",
            "Category": "Small Signal Switching Diodes", "Description": "100V DO-35 Axial 0.100W",
            "ProductAttributes": [], "PriceBreaks": [],
        })
        self.assertEqual((d["assembly"], d["package"]), ("tht", "DO-35"))
        self.assertNotIn("Pitch - Mating", d["parameters"])
        self.assertEqual(parts._extract_pkg("28-SOIC"), "")
        self.assertEqual(parts._extract_pkg("SOT-23-6"), "")

        # 4. Strict _ok_candidate: rejects 0603 for 0805, 16V for 25V, MagJack for rj45, Dual Row for 1-row
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "package": "0603", "assembly": "smt", "description": "10k 0603"}, {}, {"type": "resistor", "pkg": "0805"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "package": "0805", "assembly": "smt", "description": "0.1uF 16V X7R 0805"}, {}, {"type": "cap_cer", "pkg": "0805", "v": 25}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "package": "", "assembly": "smt", "description": "RJ45 10/100 Magnetic PoE"}, {}, {"type": "rj45"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "package": "", "assembly": "tht", "description": "24 Pos Dual Row Header"}, {"cat": "header", "params": {"Number of Rows": "1"}}, {"type": "header"}))

        # 5. kicad_lib root invariants: pin_map=None -> tier=0, no cspec pkg hallucination, board_slug(_draft)
        fp_dir = self.proj / "_kicad_fp2"
        for rel, body in (
            ("Package_TO_SOT_SMD.pretty/SOT-223-3_TabPin2.kicad_mod", '(pad "1" smd) (pad "2" smd) (pad "3" smd)'),
            ("Resistor_SMD.pretty/R_0805_2012Metric.kicad_mod", '(pad "1" smd) (pad "2" smd)'),
            ("Connector_PinSocket_2.54mm.pretty/PinSocket_2x08_P2.54mm_Vertical_SMD.kicad_mod", '(pad "1" smd)'),
        ):
            p = fp_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        idx = kicad_lib.KiCadIndex(fp_dir, None)
        ldo_h = kicad_lib.hydrate_part({"mpn": "AMS1117", "package": "SOT-223", "assembly": "smt"}, {"type": "ldo", "pins": {"IN": "V9", "OUT": "V3", "GND": "GND"}}, idx)
        self.assertEqual((ldo_h["tier"], ldo_h["footprint"], ldo_h["hydration"]), (0, None, "custom"))
        self.assertIn("do not match stock", ldo_h.get("hydration_error", ""))
        no_pkg = kicad_lib.hydrate_part({"mpn": "R_UNKNOWN", "package": "", "assembly": "smt"}, {"type": "resistor", "pkg": "0805", "pins": {"1": "A", "2": "B"}}, idx)
        self.assertIsNone(no_pkg["footprint"])
        sock = kicad_lib.hydrate_part({"mpn": "S2X8", "package": "", "assembly": "smt", "description": "Female Socket", "parameters": {"Pitch - Mating": "2.54mm", "Number of Positions": "16", "Number of Rows": "2"}}, {"type": "header", "positions": 16, "rows": 2, "pins": {"1": "A"}}, idx)
        self.assertEqual(sock["footprint"], "Connector_PinSocket_2.54mm:PinSocket_2x08_P2.54mm_Vertical_SMD")
        self.assertEqual(kicad_lib.board_slug(self.proj / "_draft"), self.proj.name)

    def test_pass3_custom_fp_geometry_paths_and_no_hallucination(self) -> None:
        # 1. Y-axis flip in write_box_step (+Y down in KiCad -> +Y up in STEP) + degenerate bounds fail loudly
        sp = custom_fp.write_box_step(self.proj / "board" / "models" / "asym.step", -5.0, -2.0, 5.0, 12.0, 8.0, "ASYM", flip_y=True)
        txt = sp.read_text(encoding="utf-8")
        self.assertIn("(-5.0000,-12.0000,0.0000)", txt)
        self.assertIn("(5.0000,2.0000,8.0000)", txt)
        with self.assertRaises(ValueError):
            custom_fp.write_box_step(self.proj / "bad.step", 5.0, 0.0, 5.0, 2.0, 1.0)
        with self.assertRaises(ValueError):
            custom_fp.write_box_step(self.proj / "bad.step", 0.0, 0.0, 2.0, 2.0, 0.0)

        # 2. Exact signed-distance pad validation: SOIC-8 rectangular SMD passes, Pin-1 square corner overlap fails, NPTH passes
        soic_pads = [{"num": str(i + 1), "x": -2.7, "y": i * 1.27, "smd": True, "w": 1.55, "h": 0.60} for i in range(4)]
        self.assertEqual(custom_fp.validate_pads(soic_pads), [])
        # Pin 1 is square (1.8x1.8 -> corner at (+0.9,+0.9)); pad 2 is circle (r=0.9) at (1.55, 1.55):
        # Circle-circle distance would be hypot(1.55,1.55)-1.8 = 0.39mm (pass), but square corner to circle is hypot(0.65,0.65)-0.9 = 0.019mm (fail!)
        corner_errs = custom_fp.validate_pads([
            {"num": "1", "x": 0.0, "y": 0.0, "drill": 1.0, "size": 1.8},
            {"num": "2", "x": 1.55, "y": 1.55, "drill": 1.0, "size": 1.8},
        ])
        self.assertTrue(corner_errs, "Pin-1 square corner overlap must be caught")
        npth_pads = [
            {"num": "1", "x": 0.0, "y": 0.0, "drill": 1.0, "size": 1.8},
            {"npth": True, "x": 3.0, "y": 0.0, "drill": 1.6},
        ]
        self.assertEqual(custom_fp.validate_pads(npth_pads), [])

        # 3. Relative paths (${KIPRJMOD} in .kicad_mod, board/models/... in parts.json) + no F.SilkS body box
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"J1": {"type": "rj45", "pins": {"1": "A"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"TEST-PART": {"mpn": "TEST-PART", "refs": ["J1"], "footprint": None, "pin_map": None}}}), encoding="utf-8")
        res = custom_fp.write_custom_footprint(self.proj, "TEST-PART", {
            "body": {"xmin": -5.0, "ymin": -2.0, "xmax": 5.0, "ymax": 12.0, "height_mm": 8.0},
            "pads": npth_pads,
            "pin_map": {"1": "1"},
        }, expected_pins=["1"])
        self.assertEqual(res["model_3d"], "board/models/TEST-PART.step")
        mod_txt = (self.proj / "board" / "local.pretty" / "TEST-PART.kicad_mod").read_text(encoding="utf-8")
        self.assertIn('"${KIPRJMOD}/models/TEST-PART.step"', mod_txt)
        self.assertIn("np_thru_hole", mod_txt)
        self.assertNotIn('(fp_rect (start -5.000 -2.000) (end 5.000 12.000) (stroke (width 0.12) (type solid)) (fill none) (layer "F.SilkS"))', mod_txt)

        # 4. Missing datasheet PDF must fail loudly instead of hallucinating
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"NO-DS": {"mpn": "NO-DS", "refs": ["J1"], "footprint": None, "pin_map": None, "datasheet": None, "datasheet_url": ""}}}), encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            custom_fp.hydrate_custom_parts(self.proj)
        self.assertIn("no local datasheet PDF", str(ctx.exception))

    def test_pass4_pcb_ast_bbox_placer_and_custom_fp_json(self) -> None:
        # 1. S-expr AST: backslash/quote escaping, (version ...) inside descr, stale net replacement, single uuid, rotated pad angle
        mod = pcb.parse_sexp(
            '(footprint "X"\n\t(version 20260206)\n\t(uuid "old-top")\n\t(descr "part (version 2)")\n'
            '\t(property "Reference" "REF**")\n\t(property "Value" "a\\"b")\n\t(layer "F.Cu")\n'
            '\t(pad "1" smd rect (at 1 0) (size 2 1) (net 1 "OLD"))\n)'
        )
        embedded = pcb._embed_fp(mod, "Lib:X", "R1", r"10k\1", 20.0, 15.0, 90.0, {"1": "VCC"})
        self.assertIn('(descr "part (version 2)")', embedded)
        self.assertIn(r'(property "Value" "10k\\1")', embedded)
        self.assertNotIn('"OLD"', embedded)
        self.assertIn('(net "VCC")', embedded)
        self.assertIn("(at 1 0 90)", embedded)
        self.assertEqual(embedded.count("(uuid "), 1)

        # 2. _fp_bbox: fp_arc 3-point sweep, B.CrtYd, fp_circle radius, sci-notation, rotated pad fallback, empty fail-loud
        arc_mod = '(footprint "A" (fp_arc (start 9 2.2) (mid -2.568382 0) (end 9 -2.2) (layer "F.CrtYd")))'
        ax0, ay0, ax1, ay1 = pcb._fp_bbox(arc_mod)
        self.assertLess(ax0, -2.5)
        self.assertAlmostEqual(ax1, 9.0, places=3)
        self.assertGreater(ay1 - ay0, 10.0)
        self.assertEqual(pcb._fp_bbox('(footprint "B" (fp_circle (center 0 0) (radius 1e1) (layer "B.CrtYd")))'), (-10.0, -10.0, 10.0, 10.0))
        rx0, ry0, rx1, ry1 = pcb._fp_bbox('(footprint "P" (pad "1" smd rect (at 0 0 90) (size 4 1)))')
        self.assertAlmostEqual(rx1 - rx0, 1.0, places=3)
        self.assertAlmostEqual(ry1 - ry0, 4.0, places=3)
        with self.assertRaises(ValueError):
            pcb._fp_bbox('(footprint "Empty" (layer "F.Cu"))')

        # 3. Occupied-Box Placer: H1..H4 collision caught even with override, 32x35mm RJ45+header fits, outward connectors, net affinity
        rj_mod = pcb.parse_sexp('(footprint "RJ" (fp_rect (start -4.7 -8.0) (end 11.8 7.8) (layer "F.Fab")) (fp_rect (start -6.22 -8.5) (end 13.34 8.25) (layer "F.CrtYd")) (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6)) (pad "8" thru_hole circle (at 7.112 1.78) (size 1.6 1.6)))')
        hdr_mod = pcb.parse_sexp('(footprint "HDR" (fp_rect (start -1.77 -1.77) (end 1.77 19.55) (layer "F.CrtYd")) (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6)))')
        rj_items = [
            {"ref": "J1", "type": "rj45", "value": "RJ45", "fp_ref": "Connector_RJ:RJ45_Amphenol_RJHSE5380", "model_3d": None, "mod_ast": rj_mod, "bbox": (-6.22, -8.5, 13.34, 8.25), "w": 19.56, "h": 16.75, "outward_axis": pcb._local_outward_axis(rj_mod), "pad_to_net": {}, "nets": {"S1"}},
            {"ref": "J2", "type": "header", "value": "1x8", "fp_ref": "Connector_PinHeader_2.54mm:PinHeader_1x08_P2.54mm_Vertical", "model_3d": None, "mod_ast": hdr_mod, "bbox": (-1.77, -1.77, 1.77, 19.55), "w": 3.54, "h": 21.32, "outward_axis": None, "pad_to_net": {}, "nets": {"S1"}},
        ]
        meta, pl = pcb.auto_place(rj_items, {"width_mm": 32.0, "height_mm": 35.0, "holes": "4xM2"})
        self.assertEqual((meta["width_mm"], meta["height_mm"]), (32.0, 35.0))
        self.assertEqual(pl["J1"]["rot"], 0.0)  # -Y axis on top edge -> rot=0
        self.assertEqual(pl["J2"]["rot"], 90.0)  # 1x8 header auto-rotates 90 deg to fit narrow board
        # Override colliding with H1 (3,3 r=2.45) must fail loudly!
        with self.assertRaises(ValueError):
            pcb.auto_place(rj_items, {"width_mm": 32.0, "height_mm": 35.0, "holes": "4xM2"}, overrides={"overrides": {"J2": {"x": 3.0, "y": 3.0, "rot": 0.0}}})

        # Outward connector rotations: PJ-102AH (+Y on top -> 180), NMJ4 (+X on left -> 180), SJ1 (+Y on right -> 90)
        self.assertEqual(pcb._edge_rot({"type": "dc_jack", "fp_ref": "BarrelJack_CUI_PJ-102AH_Horizontal", "outward_axis": "+Y", "w": 9, "h": 14}, "top"), 180.0)
        self.assertEqual(pcb._edge_rot({"type": "jack_1_4", "fp_ref": "Jack_6.35mm_Neutrik_NMJ4HHD2_Horizontal", "outward_axis": "+X", "w": 33, "h": 18}, "left"), 180.0)
        self.assertEqual(pcb._edge_rot({"type": "jack_3_5", "fp_ref": "Jack_3.5mm_CUI_SJ1-3523N_Horizontal", "outward_axis": "+Y", "w": 12, "h": 14}, "right"), 90.0)

        # 4. custom_fp.hydrate_custom_parts handles dict returned by kicad_lib.extract_json_block
        (self.proj / "datasheets").mkdir(exist_ok=True)
        (self.proj / "datasheets" / "TEST.pdf").write_bytes(b"%PDF-1.4\n")
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"J1": {"type": "rj45", "pins": {"1": "A"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"TEST-M": {"mpn": "TEST-M", "refs": ["J1"], "footprint": None, "pin_map": None, "datasheet": "TEST.pdf"}}}), encoding="utf-8")
        fake_reply = '```json\n{"body": {"xmin": -4, "ymin": -4, "xmax": 4, "ymax": 4, "height_mm": 5}, "pads": [{"num": "1", "x": 0, "y": 0, "drill": 1.0, "size": 1.8}], "pin_map": {"1": "1"}}\n```'
        with mock.patch("pipeline.AgentSession.say", return_value=(0, fake_reply)):
            rep = custom_fp.hydrate_custom_parts(self.proj)
        self.assertEqual(rep["custom_built"], ["TEST-M"])

    def test_pass5_router_tssop20_clearance_gnd_island_and_npth(self) -> None:
        # 1. Off-grid (dy=+0.13mm) dual-row 0.65mm-pitch TSSOP-20 with crossing nets + GND + NPTH hole
        dy = 0.13
        pads = []
        left_nets = ["N1", "N2", "GND", "GND", "N3", "N4", "N5", "N6", "N7", "N8"]
        for i, net in enumerate(left_nets):
            cy = 10.0 + dy + i * 0.65
            pads.append(route.Pad(20.0, cy, 19.262, cy - 0.20, 20.738, cy + 0.20, net, (0,)))
        # Remote targets with crossings
        for idx, (net, ty) in enumerate([("N1", 22.0), ("N2", 6.0), ("N3", 20.0), ("N4", 8.0), ("N5", 16.0), ("N6", 12.0), ("N7", 18.0), ("N8", 10.0)]):
            pads.append(route.Pad(6.0, ty, 5.5, ty - 0.5, 6.5, ty + 0.5, net, (0,)))
        # NPTH mounting hole right in the path
        pads.append(route.Pad(13.0, 14.0, 11.4, 12.4, 14.6, 15.6, "", (0, 1), npth=True))
        t0 = time.monotonic()
        res = route.GridRouter(32.0, 28.0, pads).route_all()
        dt = time.monotonic() - t0
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["failed_nets"], [])
        self.assertLess(dt, 4.0)

        # Verify true Euclidean clearance >= 0.22mm to every other-net pad and >= 0.30mm to NPTH hole
        import math
        for net, lay, x1, y1, x2, y2, w in res["tracks"]:
            for p in pads:
                if p.net == net or (not p.npth and lay not in p.layers):
                    continue
                req = 0.29 if p.npth else 0.21
                for k in range(11):
                    t = k / 10.0
                    x, y = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
                    dx = max(p.xmin - x, 0.0, x - p.xmax)
                    dy_ = max(p.ymin - y, 0.0, y - p.ymax)
                    clr = math.hypot(dx, dy_) - w / 2.0
                    self.assertGreaterEqual(clr, req, f"clearance violation {clr:.3f}mm on {net} vs {p.net or 'NPTH'}")

    def test_pass6_sim_package_and_pipeline_invariants(self) -> None:
        # 1. sim.py: _spice_val RKM/micro/case, non-loading Bclamp opamp, single/quad opamp, LDO 3.3V, node collision, AC unique vars
        self.assertEqual(sim._spice_val("4k7"), "4.7k")
        self.assertEqual(sim._spice_val("4R7"), "4.7")
        self.assertEqual(sim._spice_val("2M2"), "2.2meg")
        self.assertEqual(sim._spice_val("10\u03bcf"), "10u")
        self.assertEqual(sim._spice_val("10Mohms"), "10meg")
        deck = sim.compile_spice({
            "parts": {
                "U1": {"type": "opamp", "part": "TL071", "pins": {"2": "INM", "3": "INP", "4": "GND", "6": "OUT", "7": "V+"}},
                "U2": {"type": "ldo", "part": "LD1117V33", "pins": {"in": "V+", "out": "Vp", "gnd": "GND"}},
                "R1": {"type": "resistor", "value": "4k7", "pins": {"1": "OUT", "2": "INM"}},
            },
            "sim": {
                "supplies": [{"net": "V+", "v": 9.0}],
                "input": {"net": "INP", "ac": 2.0},
                "checks": [{"dc": "Vp", "min": 3.2, "max": 3.4}, {"ac_db": "OUT", "f_low": 10, "f_high": 40000, "min_db": -1, "max_db": 1}],
            },
        })
        self.assertIn("Bclamp out0 0 V=min(v(vp)-0.2,max(v(vm)+0.2,v(int)))", deck)
        self.assertIn("X_U1A", deck)
        self.assertIn("3.30", deck)
        self.assertIn("ac dec 20 10 40000", deck)
        self.assertIn("db(v(n_out)/2)", deck)
        self.assertIn("vmin_1", deck)
        # V+ and Vp must not collide to the same SPICE node
        self.assertIn("n_vp_2", deck)
        self.assertTrue(any("unknown net" in e for e in sim.check_netlist({"parts": {"R1": {"type": "resistor", "value": "10k", "pins": {"1": "A", "2": "GND"}}}, "sim": {"checks": [{"dc": "NOPE", "min": 0, "max": 1}]}})))

        # 2. package.py: aligned origin flags, SMT-only CPL (keeps SMT Hall sensor H1, drops THT/mounting hole), comma BOM
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"R1": {"type": "resistor", "value": "10k"}, "R2": {"type": "resistor", "value": "10k"}, "H1": {"type": "ic", "part": "HALL"}, "J1": {"type": "jack_1_4"}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {
            "R10K": {"manufacturer": "Y", "supplier": "Mouser", "sku": "1", "assembly": "smt", "footprint": "R:0805", "description": "10k", "refs": ["R1", "R2"]},
            "HALL1": {"manufacturer": "T", "supplier": "Mouser", "sku": "2", "assembly": "smt", "footprint": "SOT23", "description": "Hall", "refs": ["H1"]},
            "JACK1": {"manufacturer": "N", "supplier": "Mouser", "sku": "3", "assembly": "tht", "footprint": "J:1", "description": "Jack", "refs": ["J1"]},
        }}), encoding="utf-8")
        (self.proj / "board" / "proj.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
        seen_cmds = []
        def fake_pkg_run(cmd, **kw):
            seen_cmds.append(cmd)
            out = pathlib.Path(cmd[cmd.index("-o") + 1])
            if "gerbers" in cmd:
                (out / "proj-F_Cu.gtl").write_text("G04*", encoding="utf-8")
                (out / "proj-F_Silkscreen.gto").write_text("G04*", encoding="utf-8")
            elif "drill" in cmd:
                (out / "proj-PTH.drl").write_text("M48", encoding="utf-8")
            elif "ipcd356" in cmd:
                out.write_text("P  JOB", encoding="utf-8")
            elif "pos" in cmd:
                out.write_text("Ref,Val,Package,PosX,PosY,Rot,Side\nR1,10k,0805,10.0,20.0,-90.0,top\nR2,10k,0805,12.0,20.0,0.0,top\nH1,HALL,SOT23,15.0,15.0,0.0,top\nJ1,JACK,THT,5.0,5.0,0.0,top\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        with mock.patch.object(package.subprocess, "run", side_effect=fake_pkg_run):
            rep = package.package_project(self.proj, skip_drc=True)
        self.assertEqual(rep["cpl_rows"], 3)  # R1, R2 + SMT Hall sensor H1; THT J1 excluded
        # Missing SMT ref in _raw_pos.csv must fail loudly!
        bad_pos = self.proj / "_bad_pos.csv"
        bad_pos.write_text("Ref,Val,Package,PosX,PosY,Rot,Side\nR1,10k,0805,10.0,20.0,0.0,top\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as cpl_ctx:
            package._normalize_cpl(bad_pos, self.proj / "_bad_cpl.csv", {"R1", "R2"})
        self.assertIn("R2", str(cpl_ctx.exception))
        bom_txt = (self.proj / "board" / "fab" / rep["bom"]).read_text(encoding="utf-8")
        self.assertIn('"R1, R2"', bom_txt)
        cpl_txt = (self.proj / "board" / "fab" / rep["cpl"]).read_text(encoding="utf-8")
        self.assertIn("270.0", cpl_txt)  # -90 wrapped to 270.0
        self.assertTrue(any("--drill-origin" in c and "plot" in c for c in seen_cmds))
        self.assertTrue(any("--smd-only" in c and "--use-drill-file-origin" in c for c in seen_cmds))
        self.assertFalse(any("--exclude-fp-th" in c for c in seen_cmds))

        # 3. pipeline.py: non-blocking speculate even if downstream ignores cancel, bold VERDICT: ADJUST in gaze_placement
        release = threading.Event()
        try:
            t0 = time.monotonic()
            ok, msg, res = pipeline.speculate(lambda: (False, "gate failed"), lambda cancel: release.wait(timeout=5))
            self.assertFalse(ok)
            self.assertIsNone(res)
            self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            release.set()

        rdir = self.proj / "board" / "renders"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "3d_top.png").write_bytes(b"PNG")
        with mock.patch("pipeline.AgentSession.say", return_value=(0, '**VERDICT: ADJUST** - move J1\n{"parts": {"J1": {"x": 12.0, "y": 5.0, "rot": 180}}}')):
            g_ok, g_msg, patch = pipeline.gaze_placement(self.proj, rdir)
        self.assertFalse(g_ok)
        self.assertEqual(patch, {"parts": {"J1": {"x": 12.0, "y": 5.0, "rot": 180}}})

    def test_watch_truth_freshness_hash_and_newest_first(self) -> None:
        import hashlib, os, zipfile
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"R1": {"type": "resistor", "value": "10k", "pins": {"1": "A", "2": "GND"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"R10K": {"refs": ["R1"], "footprint": "R:0805", "pin_map": {"1": "1", "2": "2"}, "assembly": "smt"}}}), encoding="utf-8")
        (self.proj / "board" / "proj.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
        fab = self.proj / "board" / "fab"
        fab.mkdir(parents=True)
        bom = fab / "proj_BOM.csv"
        bom.write_text("Item #,Designator\n1,R1\n", encoding="utf-8")
        cpl = fab / "proj_CPL.csv"
        cpl.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,1.0mm,2.0mm,Top,0.0\n", encoding="utf-8")
        ipc = fab / "netlist.ipc"
        ipc.write_text("P  JOB\n", encoding="utf-8")
        gz = fab / "proj_gerbers.zip"
        with zipfile.ZipFile(gz, "w") as zf:
            zf.writestr("proj-PTH.drl", "M48\n")
            zf.writestr("proj-F_Silkscreen.gto", "G04*\n")
        sums = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in (gz, bom, cpl, ipc)]
        (fab / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
        (self.proj / "pipeline.log").write_text("[1] FIRST\n[2] SECOND\n", encoding="utf-8")
        (self.proj / "pipeline.pid").write_text("99999999\n", encoding="utf-8")

        st = watch.inspect_board(self.proj)
        self.assertEqual(st["proc"]["state"], "idle")  # dead PID never shows running
        self.assertEqual(st["logs"][0], "[2] SECOND")  # newest-first
        self.assertEqual(st["chain"]["fab"]["state"], "verified")

        # Empty SHA256SUMS.txt must NEVER pass as verified
        saved_sums = (fab / "SHA256SUMS.txt").read_text(encoding="utf-8")
        (fab / "SHA256SUMS.txt").write_text("", encoding="utf-8")
        self.assertEqual(watch.inspect_board(self.proj)["chain"]["fab"]["state"], "fail")
        (fab / "SHA256SUMS.txt").write_text(saved_sums, encoding="utf-8")

        # Touch circuit.json 2s into the future -> parts, pcb, fab must mathematically flip to stale
        future = time.time() + 2.0
        os.utime(self.proj / "circuit.json", (future, future))
        st2 = watch.inspect_board(self.proj)
        self.assertEqual(st2["chain"]["parts"]["state"], "stale")
        self.assertEqual(st2["chain"]["pcb"]["state"], "stale")
        self.assertEqual(st2["chain"]["fab"]["state"], "stale")

        # Tamper BOM -> SHA-256 verification must fail loudly
        bom.write_text("Item #,Designator\n1,R99\n", encoding="utf-8")
        st3 = watch.inspect_board(self.proj)
        self.assertEqual(st3["chain"]["fab"]["state"], "fail")

        # Run timing: multi-run log ending in DONE
        (self.proj / "pipeline.log").write_text(
            "[2026-12-02T17:06:00Z] START project=p sim=on\n"
            "[2026-12-02T17:09:12Z] STOP downstream failed: oops\n"
            "[2026-12-02T18:45:11Z] START project=p sim=on\n"
            "[2026-12-02T18:48:03Z] DONE saved in 171.5s (llm_total=138.6s det_total=47.7s)\n",
            encoding="utf-8",
        )
        t_done = watch.inspect_board(self.proj)["timing"]
        self.assertEqual(t_done["outcome"], "done")
        self.assertEqual(t_done["duration_sec"], 171.5)
        self.assertEqual(t_done["llm_sec"], 138.6)
        self.assertEqual(t_done["det_sec"], 47.7)
        self.assertIsNotNone(t_done["start_ts"])
        self.assertIsNotNone(t_done["end_ts"])

        # Run timing: STOP uses exact timestamp diff
        (self.proj / "pipeline.log").write_text(
            "[2026-12-02T17:06:00Z] START project=p sim=on\n"
            "[2026-12-02T17:11:17Z] STOP downstream failed: err\n",
            encoding="utf-8",
        )
        t_stop = watch.inspect_board(self.proj)["timing"]
        self.assertEqual(t_stop["outcome"], "stop")
        self.assertEqual(t_stop["duration_sec"], 317.0)
        self.assertIsNone(t_stop["llm_sec"])

        # Run timing: live running PID -> duration_sec is None, start_ts matches pipeline.pid mtime
        pid_p = self.proj / "pipeline.pid"
        pid_p.write_text(f"{os.getpid()}\n", encoding="utf-8")
        try:
            with mock.patch.object(watch, "_pid_alive", return_value=True):
                st_run = watch.inspect_board(self.proj)
            self.assertEqual(st_run["proc"]["state"], "running")
            self.assertEqual(st_run["timing"]["outcome"], "running")
            self.assertIsNone(st_run["timing"]["duration_sec"])
            self.assertAlmostEqual(st_run["timing"]["start_ts"], round(pid_p.stat().st_mtime, 3), places=2)
        finally:
            pid_p.unlink(missing_ok=True)

    def test_atomic_swap_and_sha256_drc_reuse(self) -> None:
        # 1. atomic_swap_dir replaces old generation cleanly with zero leftovers
        old_d = self.proj / "board" / "renders"
        old_d.mkdir(parents=True)
        (old_d / "stale.png").write_bytes(b"OLD")
        stage = self.proj / "board" / "_renders_routed"
        stage.mkdir(parents=True)
        (stage / "3d_top.png").write_bytes(b"NEW")
        kicad_lib.atomic_swap_dir(stage, old_d)
        self.assertFalse(stage.exists())
        self.assertFalse((old_d / "stale.png").exists())
        self.assertEqual((old_d / "3d_top.png").read_bytes(), b"NEW")

        # 2. drc_matches_pcb reuses verified DRC when SHA-256 matches, rejects if .kicad_pcb changes by 1 byte
        pcb_p = self.proj / "board" / "proj.kicad_pcb"
        pcb_p.write_text("(kicad_pcb)\n", encoding="utf-8")
        drc_p = old_d / "drc_routed.json"
        drc_p.write_text(json.dumps({"pcb_sha256": kicad_lib.file_sha256(pcb_p), "unconnected_items": [], "violations": []}), encoding="utf-8")
        hit = kicad_lib.drc_matches_pcb(drc_p, pcb_p)
        self.assertIsNotNone(hit)
        self.assertTrue(hit["ok"])
        pcb_p.write_text("(kicad_pcb )\n", encoding="utf-8")
        self.assertIsNone(kicad_lib.drc_matches_pcb(drc_p, pcb_p))

    def test_single_source_contracts(self) -> None:
        # 1. Every type in kicad_lib.PART_TYPES is handled by DigiKey, Mouser, and DOER prompt
        contract_txt = kicad_lib.format_doer_contract()
        sample_specs = {
            "resistor": {"type": "resistor", "value": "10k"}, "cap_cer": {"type": "cap_cer", "value": "100nF"},
            "cap_elec": {"type": "cap_elec", "value": "100uF"}, "cap_film": {"type": "cap_film", "value": "100nF"},
            "pot": {"type": "pot", "value": "10k"}, "opamp": {"type": "opamp", "part": "TL072"},
            "ldo": {"type": "ldo", "part": "LM1117-5.0"}, "dac": {"type": "dac", "part": "PCM5102A"},
            "opto": {"type": "opto", "part": "6N138"}, "diode": {"type": "diode", "part": "1N4148"},
            "ic": {"type": "ic", "part": "THAT1646"}, "led": {"type": "led", "color": "red"},
            "ferrite": {"type": "ferrite", "value": "600"}, "jack_1_4": {"type": "jack_1_4"},
            "jack_3_5": {"type": "jack_3_5"}, "dc_jack": {"type": "dc_jack"}, "xlr": {"type": "xlr"},
            "midi_din": {"type": "midi_din"}, "rj45": {"type": "rj45"}, "toggle": {"type": "toggle"},
            "tactile": {"type": "tactile"}, "footswitch": {"type": "footswitch"},
            "encoder": {"type": "encoder", "part": "PEC11R"}, "header": {"type": "header", "positions": 8, "rows": 1},
            "module": {"type": "module", "part": "DaisySeed"},
            "card_edge_500": {"type": "card_edge_500"},
        }
        self.assertEqual(set(sample_specs.keys()), set(kicad_lib.PART_TYPES.keys()))
        for t, sp in sample_specs.items():
            self.assertIn(t, contract_txt)
            dk_q = parts.spec_to_digikey(sp)
            m_q = parts.spec_to_mouser(sp)
            self.assertIsInstance(dk_q, dict)
            self.assertIsInstance(m_q, dict)
        self.assertIn("omit `width_mm`/`height_mm`", contract_txt)
        self.assertIsNone(parts.spec_to_digikey({"type": "ic", "part": "THAT1646"})["cat"])
        for t, aliases in kicad_lib._PIN_ALIASES.items():
            for ak in aliases:
                self.assertIn(ak, contract_txt, f"missing alias {t}.{ak} in DOER contract")

        # 2. sim.check_netlist rejects unknown type & numeric 1/2 diode/led pins; compile_spice handles LDO numeric pins
        bad_t = sim.check_netlist({"parts": {"X1": {"type": "bogus_ic", "pins": {"1": "A", "2": "GND"}}}})
        self.assertTrue(any("unknown part type" in e for e in bad_t))
        bad_d = sim.check_netlist({"parts": {"D1": {"type": "diode", "part": "1N5819", "pins": {"1": "V9", "2": "VIN"}}}})
        self.assertTrue(any("semantic pins A/K" in e for e in bad_d))
        deck = sim.compile_spice({
            "parts": {
                "D1": {"type": "diode", "part": "1N5819", "pins": {"A": "V9", "K": "VIN"}},
                "U1": {"type": "ldo", "part": "LM1117-5.0", "pins": {"1": "GND", "2": "V5", "3": "VIN"}},
                "U2": {"type": "ldo", "part": "LM7812", "pins": {"1": "VIN", "2": "GND", "3": "V12"}},
                "U3": {"type": "ldo", "part": "LM7915", "pins": {"1": "GND", "2": "VM18", "3": "VM15"}},
            },
        })
        self.assertIn("D_D1 n_v9 n_vin DSCH", deck)
        self.assertIn("B_U1 n_v5 0 V=v(n_vin)>5.50?5.00", deck)
        self.assertIn("B_U2 n_v12 0 V=v(n_vin)>12.50?12.00", deck)
        self.assertIn("B_U3 n_vm15 0 V=v(n_vm18)<-15.50?-15.00:min(0,v(n_vm18)+0.5)", deck)

        # 3. custom_fp SMD + NPTH emits (attr smd), NOT (attr through_hole)
        smd_npth = custom_fp.write_custom_footprint(self.proj, "SMD-CONN", {
            "body": {"xmin": -5.0, "ymin": -5.0, "xmax": 5.0, "ymax": 5.0, "height_mm": 6.0},
            "pads": [{"num": "1", "x": -1.0, "y": 0.0, "smd": True, "w": 1.0, "h": 1.5}, {"npth": True, "x": 3.0, "y": 0.0, "drill": 1.6}],
            "pin_map": {"1": "1"},
        }, expected_pins=["1"], update_parts_json=False)
        self.assertEqual(smd_npth["footprint"], "local:SMD-CONN")
        self.assertIn("(attr smd)", (self.proj / "board" / "local.pretty" / "SMD-CONN.kicad_mod").read_text(encoding="utf-8"))

        # 4. supplier=="module" passes is_buildable, hydrate_custom_parts, pcb.load_design, watch.inspect_board
        self.assertTrue(kicad_lib.is_buildable({"supplier": "module", "assembly": "module"})[0])
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"M1": {"type": "module", "part": "DaisySeed", "pins": {"1": "GND"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"DaisySeed": {"mpn": "DaisySeed", "manufacturer": "DaisySeed", "supplier": "module", "sku": "DaisySeed", "assembly": "module", "stock": 1, "refs": ["M1"], "footprint": None, "pin_map": None}}}), encoding="utf-8")
        self.assertEqual(custom_fp.hydrate_custom_parts(self.proj)["custom_built"], [])
        _, pcb_items = pcb.load_design(self.proj, kicad_lib.KiCadIndex(None, None))
        self.assertEqual(pcb_items, [])
        self.assertEqual(watch.inspect_board(self.proj)["chain"]["parts"]["state"], "verified")

        # 5. parts.check_project rejects tier=0 with datasheet=None even when datasheet_url is set
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"C1": {"type": "cap_elec", "value": "100uF", "pins": {"+": "V9", "-": "GND"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"ESK107": {"manufacturer": "KEMET", "supplier": "Mouser", "sku": "80-ESK", "assembly": "tht", "stock": 100, "refs": ["C1"], "footprint": None, "pin_map": None, "datasheet": None, "datasheet_url": "https://www.mouser.com/datasheet/fake.pdf"}}}), encoding="utf-8")
        ok_p, msg_p = parts.check_project(self.proj)
        self.assertFalse(ok_p)
        self.assertIn("no local datasheet PDF", msg_p)

        # 6. Mouser _extract_pkg, _ok_candidate (LDO variant, film vs MLCC, axial vs radial, passive value), and kicad_lib cap_elec/cap_film/PJ-102AH
        self.assertEqual(parts._extract_pkg("ITP_TI_SOT-223-4_DCY_t.jpg"), "SOT-223")
        self.assertEqual(parts._extract_pkg("LM ANA SOT223 800MA LDO"), "SOT-223")
        self.assertEqual(parts._extract_pkg("DIP8"), "8-DIP")
        self.assertEqual(parts._extract_pkg("SOIC8"), "8-SOIC")
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "LM1117IMPX-ADJNOPB", "package": "SOT-223", "assembly": "smt", "description": "800mA LDO"}, {}, {"type": "ldo", "part": "LM1117-5.0"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "LM1117MPX-25NOPB", "package": "SOT-223", "assembly": "smt", "description": "800mA LDO"}, {}, {"type": "ldo", "part": "LM1117-5.0"}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "LM1117MP-5.0/NOPB", "package": "SOT-223", "assembly": "smt", "description": "800mA LDO"}, {}, {"type": "ldo", "part": "LM1117-5.0"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mounting": "MLCC", "package": "", "assembly": "tht", "description": "MLCC X7R 0.1uF 50V"}, {}, {"type": "cap_film", "value": "100nF", "v": 50}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "package": "", "assembly": "tht", "description": "Axial Leaded 100uF 25V"}, {}, {"type": "cap_elec", "value": "100uF", "v": 25}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "package": "0805", "assembly": "smt", "description": "100kOhms 1% 0805"}, {}, {"type": "resistor", "value": "10k", "pkg": "0805"}))

        fp_dir = self.proj / "_kicad_fp_c"
        for rel, body in (
            ("Capacitor_THT.pretty/CP_Radial_D6.3mm_P2.50mm.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole)'),
            ("Capacitor_THT.pretty/C_Rect_L7.2mm_W3.5mm_P5.00mm_FKS2_FKP2_MKS2_MKP2.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole)'),
            ("Connector_BarrelJack.pretty/BarrelJack_CUI_PJ-102AH_Horizontal.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole) (pad "3" thru_hole)'),
        ):
            p = fp_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        idx = kicad_lib.KiCadIndex(fp_dir, None)
        ce = parts.parse_mouser_product({"ManufacturerPartNumber": "RGA101M1EBK-0611G", "AvailabilityInStock": "5000", "Category": "Aluminum Electrolytic Capacitors - Radial Leaded", "Description": "25V 100uF 105C 6.3x11mm", "ProductAttributes": [], "PriceBreaks": []})
        self.assertEqual(kicad_lib.find_footprint(ce, {"type": "cap_elec", "pins": {"+": "V9", "-": "GND"}}, idx), "Capacitor_THT:CP_Radial_D6.3mm_P2.50mm")
        cf = parts.parse_mouser_product({"ManufacturerPartNumber": "MMK5104M50J01", "AvailabilityInStock": "500", "Category": "Film Capacitors", "Description": "Film Capacitors 50volts 0.1uF 20% LS 5mm", "ProductAttributes": [], "PriceBreaks": []})
        self.assertEqual(kicad_lib.find_footprint(cf, {"type": "cap_film", "pins": {"1": "A", "2": "B"}}, idx), "Capacitor_THT:C_Rect_L7.2mm_W3.5mm_P5.00mm_FKS2_FKP2_MKS2_MKP2")
        bad_jack = kicad_lib.hydrate_part({"mpn": "PJ-102AH", "package": "", "assembly": "tht"}, {"type": "dc_jack", "pins": {"POS": "V9", "NEG": "GND"}}, idx)
        self.assertIn("BarrelJack_CUI_PJ-102AH_Horizontal", bad_jack.get("hydration_error", ""))

        # 7. TI gotoUrl= unwrap + unmocked custom_fp -> parts.try_download_pdf boundary + concurrent 2-part hydration
        self.assertEqual(parts._unwrap_pdf_url("https://www.ti.com/general/docs/suppproductinfo.tsp?distId=10&gotoUrl=https://www.ti.com/lit/ds/symlink/pcm5102a.pdf"), "https://www.ti.com/lit/ds/symlink/pcm5102a.pdf")
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"J1": {"type": "rj45", "pins": {"1": "A"}}, "J2": {"type": "midi_din", "pins": {"1": "B"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {
            "P1": {"mpn": "P1", "refs": ["J1"], "footprint": None, "pin_map": None, "datasheet": None, "datasheet_url": "https://example.com/p1.pdf"},
            "P2": {"mpn": "P2", "refs": ["J2"], "footprint": None, "pin_map": None, "datasheet": None, "datasheet_url": "https://example.com/p2.pdf"},
        }}), encoding="utf-8")
        class _FakeResp:
            headers = {"Content-Type": "application/pdf"}
            def read(self): return b"%PDF-1.4\nbody"
            def __enter__(self): return self
            def __exit__(self, *a): return False
        fake_fp = '```json\n{"body": {"xmin": -4, "ymin": -4, "xmax": 4, "ymax": 4, "height_mm": 5}, "pads": [{"num": "1", "x": 0, "y": 0, "drill": 1.0, "size": 1.8}], "pin_map": {"1": "1"}}\n```'
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp()), mock.patch("pipeline.AgentSession.say", return_value=(0, fake_fp)):
            rep = custom_fp.hydrate_custom_parts(self.proj)
        self.assertEqual(sorted(rep["custom_built"]), ["P1", "P2"])
        pj_after = json.loads((self.proj / "parts.json").read_text(encoding="utf-8"))
        self.assertEqual(pj_after["parts"]["P1"]["hydration"], "custom_ready")
        self.assertEqual(pj_after["parts"]["P2"]["hydration"], "custom_ready")

    def test_phase3_bench_hardware_truth(self) -> None:
        # 1. Electrolytic cap semantic pins, CAP_POL emission (literal 0 for GND), reverse-polarity & 85% derating
        bad_ce = sim.check_netlist({"parts": {"C1": {"type": "cap_elec", "value": "100uF", "v": 25, "pins": {"1": "V9", "2": "GND"}}}})
        self.assertTrue(any("semantic pins +/-" in e for e in bad_ce))
        c_circ = {
            "parts": {
                "C1": {"type": "cap_elec", "value": "100uF", "v": 25, "pins": {"+": "VM16", "-": "GND"}},
                "C2": {"type": "cap_elec", "value": "100uF", "v": 16, "pins": {"+": "V16", "-": "GND"}},
                "U1": {"type": "opamp", "part": "TL072", "pins": {"1": "OUT", "2": "OUT", "3": "GND", "4": "VM16", "8": "V16"}},
                "U2": {"type": "opamp", "part": "MCP6002", "pins": {"1": "O2", "2": "O2", "3": "GND", "4": "GND", "8": "V5"}},
            },
            "sim": {"supplies": [{"net": "V16", "v": 16.0}, {"net": "VM16", "v": -16.0}, {"net": "V5", "v": 5.0}], "checks": [{"dc": "V16", "min": 15.0, "max": 17.0}]},
        }
        deck = sim.compile_spice(c_circ)
        self.assertIn("echo CAP_POL C1 $&v(n_vm16) 0", deck)
        self.assertNotIn("$&v(0)", deck)
        self.assertIn("OPAMP_STD", deck)
        self.assertIn("X_U2A 0 n_o2 n_v5 0 n_o2 OPAMP\n", deck)
        (self.proj / "circuit.json").write_text(json.dumps(c_circ), encoding="utf-8")
        fake_ng = subprocess.CompletedProcess(["ngspice"], 0, stdout="DC_MEAS 0 V16 16.0\nCAP_POL C1 -16.0 0\nCAP_POL C2 16.0 0\n", stderr="")
        with mock.patch.object(sim.subprocess, "run", return_value=fake_ng):
            ok_s, msg_s, _ = sim.run_sim(self.proj, enabled=True)
        self.assertFalse(ok_s)
        self.assertNotIn("no reading", msg_s)
        self.assertIn("reverse-biased", msg_s)
        self.assertIn("85% voltage derating", msg_s)

        # 2. Multi-ground parity (sim.py + route.py) & overlapping multi-layer pad absorption
        unbridged = {"parts": {"R1": {"type": "resistor", "value": "10k", "pins": {"1": "A", "2": "AGND"}}, "R2": {"type": "resistor", "value": "10k", "pins": {"1": "A", "2": "DGND"}}}}
        self.assertTrue(any("split ground nets" in e for e in sim.check_netlist(unbridged)))
        bridged = {"parts": {**unbridged["parts"], "FB1": {"type": "ferrite", "value": "600", "pins": {"1": "AGND", "2": "DGND"}}}}
        self.assertEqual(sim.check_netlist(bridged), [])
        b_deck = sim.compile_spice(bridged)
        self.assertIn("R_FB1 0 n_dgnd 1", b_deck)

        # Router picks largest GND net for B.Cu pour and absorbs overlapping card-edge finger pads
        rpads = [
            route.Pad(5.0, 5.0, 4.5, 4.5, 5.5, 5.5, "AGND", (0, 1)),
            route.Pad(15.0, 5.0, 14.5, 4.5, 15.5, 5.5, "AGND", (0, 1)),
            route.Pad(25.0, 5.0, 24.5, 4.5, 25.5, 5.5, "AGND", (0, 1)),
            route.Pad(5.0, 15.0, 4.5, 14.5, 5.5, 15.5, "DGND", (0, 1)),
            route.Pad(15.0, 15.0, 14.5, 14.5, 15.5, 15.5, "DGND", (0, 1)),
            # Overlapping card-edge finger (F.Cu + B.Cu + thru_hole tie) connected to remote pad
            route.Pad(24.0, 15.0, 19.75, 13.73, 28.25, 16.27, "SIG", (0,)),
            route.Pad(24.0, 15.0, 19.75, 13.73, 28.25, 16.27, "SIG", (1,)),
            route.Pad(20.4, 15.0, 19.95, 14.55, 20.85, 15.45, "SIG", (0, 1)),
            route.Pad(10.0, 10.0, 9.5, 9.5, 10.5, 10.5, "SIG", (0, 1)),
        ]
        rres = route.GridRouter(32.0, 22.0, rpads).route_all()
        self.assertTrue(rres["ok"], rres)
        self.assertEqual(rres["gnd_net"], "AGND")

        # 3. Active-IC electrical ratings (supply span, min supply, LDO max Vin/dropout, DigiKey Adjustable mismatch)
        rating_circ = {
            "parts": {
                "U1": {"type": "opamp", "part": "MCP6002", "pins": {"1": "O", "2": "O", "3": "GND", "4": "VM16", "8": "V16"}},
                "U2": {"type": "opamp", "part": "NE5532", "pins": {"1": "O2", "2": "O2", "3": "GND", "4": "GND", "8": "V5"}},
                "U3": {"type": "ldo", "part": "LM1117-5.0", "pins": {"1": "GND", "2": "V5", "3": "V16"}},
            },
            "sim": {"supplies": [{"net": "V16", "v": 16.0}, {"net": "VM16", "v": -16.0}, {"net": "V5", "v": 5.0}]},
        }
        (self.proj / "circuit.json").write_text(json.dumps(rating_circ), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {
            "LM1117-ADJ": {"refs": ["U3"], "mpn": "LM1117-ADJ", "parameters": {"Output Configuration": "Adjustable"}},
        }}), encoding="utf-8")
        r_errs = sim.check_electrical_ratings(self.proj)
        self.assertTrue(any("U1" in e and "exceeds max 6.0V" in e for e in r_errs), r_errs)
        self.assertTrue(any("U2" in e and "below min 10.0V" in e for e in r_errs), r_errs)
        self.assertTrue(any("U3" in e and "exceeds max 15.0V" in e for e in r_errs), r_errs)
        self.assertTrue(any("U3" in e and "Adjustable" in e for e in r_errs), r_errs)

        # 4. Coupled dual-header carrier placement (exact 15.24mm spacing + override rejection)
        h20_mod = pcb.parse_sexp('(footprint "PinSocket_1x20_P2.54mm_Vertical" (fp_rect (start -1.77 -1.77) (end 1.77 50.03) (layer "F.CrtYd")) (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6)))')
        c_items = [
            {"ref": "J4", "type": "header", "value": "1x20", "fp_ref": "Connector_PinSocket_2.54mm:PinSocket_1x20_P2.54mm_Vertical", "model_3d": None, "mod_ast": h20_mod, "bbox": (-1.77, -1.77, 1.77, 50.03), "w": 3.54, "h": 51.8, "outward_axis": None, "pad_to_net": {}, "nets": {"S1"}},
            {"ref": "J5", "type": "header", "value": "1x20", "fp_ref": "Connector_PinSocket_2.54mm:PinSocket_1x20_P2.54mm_Vertical", "model_3d": None, "mod_ast": h20_mod, "bbox": (-1.77, -1.77, 1.77, 50.03), "w": 3.54, "h": 51.8, "outward_axis": None, "pad_to_net": {}, "nets": {"S2"}},
        ]
        c_meta, c_pl = pcb.auto_place(c_items, {"holes": "4xM3"})
        self.assertEqual(c_meta["carrier_pairs"], [{"refs": ["J4", "J5"], "spacing_mm": 15.24}])
        self.assertEqual(c_pl["J4"]["rot"], c_pl["J5"]["rot"])
        sep = abs(c_pl["J5"]["x"] - c_pl["J4"]["x"]) if c_pl["J4"]["rot"] == 0.0 else abs(c_pl["J5"]["y"] - c_pl["J4"]["y"])
        self.assertAlmostEqual(sep, 15.24, places=2)
        with self.assertRaises(ValueError):
            pcb.auto_place(c_items, {"width_mm": 80.0, "height_mm": 80.0, "holes": "4xM3"}, overrides={"overrides": {"J4": {"x": 20.0, "y": 15.0, "rot": 0.0}, "J5": {"x": 45.0, "y": 15.0, "rot": 0.0}}})

        # 5. API 500 card-edge footprint + BOM exclusion + Pin-1 silk dot inside courtyard
        edge_p = custom_fp.write_api500_edge_footprint(self.proj)
        edge_txt = edge_p.read_text(encoding="utf-8")
        self.assertIn("(attr board_only exclude_from_pos_files exclude_from_bom)", edge_txt)
        self.assertEqual(edge_txt.count(" connect rect "), 30)
        self.assertEqual(edge_txt.count(" thru_hole circle "), 15)
        self.assertEqual(pcb._local_outward_axis(pcb.parse_sexp(edge_txt)), "+X")
        custom_fp.write_custom_footprint(self.proj, "DOT-TEST", {
            "body": {"xmin": -5.0, "ymin": -5.0, "xmax": 5.0, "ymax": 5.0, "height_mm": 5.0},
            "pads": [{"num": "1", "x": 0.0, "y": 0.0, "drill": 1.0, "size": 1.8}],
            "pin_map": {"1": "1"},
        }, expected_pins=["1"], update_parts_json=False)
        dot_txt = (self.proj / "board" / "local.pretty" / "DOT-TEST.kicad_mod").read_text(encoding="utf-8")
        self.assertIn("(fp_circle (center -5.250 0.000)", dot_txt)  # inside cx0=-5.500!

        # 6. Fail-closed passive/pot value, taper, orientation, cap_elec over-voltage, and datasheet path normalization
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "WR08X4700FTL", "package": "0805", "assembly": "smt", "description": "Thick Film Resistors - SMD 0805 470R 1% Lead Free"}, {}, {"type": "resistor", "value": "470k", "pkg": "0805"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "NO_VAL", "package": "0805", "assembly": "smt", "description": "Thick Film Resistors - SMD 0805 1%"}, {}, {"type": "resistor", "value": "470k", "pkg": "0805"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "NTCS0805E3474FXT", "package": "0805", "assembly": "smt", "description": "NTC Thermistors 470Kohms 1% SMD"}, {}, {"type": "resistor", "value": "470k", "pkg": "0805"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "WR08X474 JTL", "package": "0805", "assembly": "smt", "description": "Thick Film Resistors - SMD 0805 470K 5% Lead Free"}, {}, {"type": "resistor", "value": "470k", "pkg": "0805"}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "WR08X474 JTL", "package": "0805", "assembly": "smt", "description": "Thick Film Resistors - SMD 0805 470K 5% Lead Free"}, {}, {"type": "resistor", "value": "470k", "pkg": "0805", "tol": "5%"}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "560112120009", "package": "0805", "assembly": "smt", "description": "Thick Film Resistors - SMD WRIS-RSKS 470 kOhms 1 % 0.25 W 0805"}, {}, {"type": "resistor", "value": "470k", "pkg": "0805"}))

        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "PTV09A-2020S-A103", "package": "", "assembly": "tht", "description": "Potentiometers 10K 20% 9MM CARBON POT"}, {}, {"type": "pot", "value": "500k", "taper": "log"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "PTV09A-4020U-B104", "package": "", "assembly": "tht", "description": "Potentiometers 100K 20% 9MM CARBON POT"}, {}, {"type": "pot", "value": "100k", "taper": "log"}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "PTV09A-4020U-B104", "package": "", "assembly": "tht", "description": "Potentiometers 100K 20% 9MM CARBON POT"}, {}, {"type": "pot", "value": "100k", "taper": "linear"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "RV09AF-40-30K-C100K", "package": "", "assembly": "tht", "description": "Potentiometers Audio 9mm 100K ohm 30mm Shaft"}, {}, {"type": "pot", "value": "100k", "taper": "log"}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "P0915N-QC15AR500K", "package": "", "assembly": "tht", "description": "Potentiometers 1/40W 500K Ohms 20% 9mm ROTARY POT"}, {}, {"type": "pot", "value": "500k", "taper": "log"}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "RV09AF-40-20K-A500K", "package": "", "assembly": "tht", "description": "Potentiometers Audio 9mm 500K"}, {}, {"type": "pot", "value": "500k", "taper": "log"}))

        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "UVZ2C101MHD1TO", "package": "", "assembly": "tht", "description": "Aluminum Electrolytic Capacitors - Radial Leaded 100uF 160V 105c 12.5x25"}, {}, {"type": "cap_elec", "value": "100uF", "v": 16}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "MAL203855101E3", "package": "", "assembly": "tht", "description": "Aluminum Electrolytic Capacitors - Radial Leaded 100uF 16V 5x11mm"}, {}, {"type": "cap_elec", "value": "100uF", "v": 16}))
        self.assertTrue(parts._ok_candidate({"supplier": "Mouser", "mpn": "RGA101M1EBK-0611G", "package": "", "assembly": "tht", "description": "Aluminum Electrolytic Capacitors - Radial Leaded 25V 100uF 105C 6.3x11mm"}, {}, {"type": "cap_elec", "value": "100uF", "v": 16}))

        fp_pot = self.proj / "_kicad_fp_pot"
        for rel, body in (
            ("Potentiometer_THT.pretty/Potentiometer_Bourns_PTV09A-1_Single_Vertical.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole) (pad "3" thru_hole)'),
            ("Potentiometer_THT.pretty/Potentiometer_Bourns_PTV09A-2_Single_Horizontal.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole) (pad "3" thru_hole)'),
            ("Potentiometer_THT.pretty/Potentiometer_Alpha_RD901F-40-00D_Single_Vertical.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole) (pad "3" thru_hole)'),
            ("Capacitor_THT.pretty/CP_Radial_D5.0mm_P2.00mm.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole)'),
            ("Capacitor_THT.pretty/CP_Radial_D6.3mm_P2.50mm.kicad_mod", '(pad "1" thru_hole) (pad "2" thru_hole)'),
        ):
            p = fp_pot / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        pidx = kicad_lib.KiCadIndex(fp_pot, None)
        self.assertEqual(kicad_lib.find_footprint({"mpn": "PTV09A-4020U-B203", "assembly": "tht"}, {"type": "pot"}, pidx), "Potentiometer_THT:Potentiometer_Bourns_PTV09A-1_Single_Vertical")
        self.assertEqual(kicad_lib.find_footprint({"mpn": "PTV09A-2020S-A103", "assembly": "tht"}, {"type": "pot"}, pidx), "Potentiometer_THT:Potentiometer_Bourns_PTV09A-2_Single_Horizontal")
        self.assertEqual(kicad_lib.find_footprint({"mpn": "RD901F-40-15R1-B100K-00DL1", "assembly": "tht"}, {"type": "pot"}, pidx), "Potentiometer_THT:Potentiometer_Alpha_RD901F-40-00D_Single_Vertical")
        self.assertIsNone(kicad_lib.find_footprint({"mpn": "RD901F-20-15R1-B10K-00L1", "assembly": "tht"}, {"type": "pot"}, pidx))
        self.assertEqual(kicad_lib.find_footprint({"mpn": "16NXA47MEFC5X11", "assembly": "tht", "description": "16V 47uF 20% L/S=2mm"}, {"type": "cap_elec"}, pidx), "Capacitor_THT:CP_Radial_D5.0mm_P2.00mm")
        self.assertIsNone(kicad_lib.find_footprint({"mpn": "MAL218697502E3", "assembly": "tht", "description": "100uF 16V 6.3x6.3x7.7"}, {"type": "cap_elec"}, pidx))

        ds_dir = self.proj / "datasheets"
        ds_dir.mkdir(exist_ok=True)
        (ds_dir / "P09x.pdf").write_bytes(b"%PDF-1.4\nok")
        self.assertTrue(kicad_lib.is_buildable({"supplier": "Mouser", "datasheet": "datasheets/P09x.pdf"}, self.proj)[0])

        # 7. Envelope bounds (max_width_mm/max_height_mm), vertical-vs-edge separation, custom_fetch boundary & hard %PDF- gate
        self.assertTrue(kicad_lib.is_buildable({"supplier": "Mouser", "mpn": "RV09AF-40-20K-A100K", "manufacturer": "Alpha", "datasheet": None}, self.proj, part_type="pot")[0])
        self.assertFalse(kicad_lib.is_buildable({"supplier": "Mouser", "mpn": "ESK107", "manufacturer": "KEMET", "datasheet": None}, self.proj, part_type="cap_elec")[0])
        self.assertFalse(kicad_lib.is_buildable({"supplier": "Mouser", "mpn": "PTV09A-4", "manufacturer": "Bourns", "hydration_error": "pin mismatch"}, self.proj, part_type="pot")[0])
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "P0925N-FA15AR100K", "package": "", "assembly": "tht", "description": "Potentiometers 100K Ohms 9mm"}, {}, {"type": "pot", "value": "100k", "taper": "log"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "PTD902-1020K-B203", "package": "", "assembly": "tht", "description": "Potentiometers 20K LINEAR"}, {}, {"type": "pot", "value": "20k", "taper": "linear"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "P091N-FC25AR500K", "package": "", "assembly": "tht", "description": "Potentiometers 500K Ohms 9mm"}, {}, {"type": "pot", "value": "500k", "taper": "log"}))
        self.assertNotIn("pn_prefix", parts.spec_to_mouser({"type": "pot", "value": "100k", "taper": "log"}))
        self.assertIn("SMT", parts.spec_to_mouser({"type": "rj45", "mount": "smd"})["q"])
        self.assertEqual(parts.spec_to_digikey({"type": "header", "positions": 8, "rows": 1, "mount": "smd"})["params"]["Mounting Type"], "Surface Mount")
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "CES-108-01-T-S", "assembly": "tht", "description": "2.54MM"}, {}, {"type": "header", "mount": "smd"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "NE8FBV-C5-LED", "assembly": "smt", "description": "RECP CAT5e"}, {}, {"type": "rj45", "mount": "smd"}))
        self.assertFalse(parts._ok_candidate({"supplier": "Mouser", "mpn": "95278-401A08LF", "assembly": "smt", "description": "8P DR VRT UNSHD HDR"}, {"cat": "header", "params": {"Number of Rows": "1"}}, {"type": "header", "rows": 1, "mount": "smd"}))

        # 1590B envelope test: 2x 33.9x20.2mm jacks + 1x 11.5x16mm DC jack + 3x 14.4x13.7mm vertical pots + LED inside max 52x95mm
        dummy_ast = pcb.parse_sexp('(footprint "X" (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6)))')
        env_items = [
            {"ref": "J1", "type": "jack_1_4", "value": "IN", "fp_ref": "Connector_Audio:Jack_Horizontal", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-16.95, -10.1, 16.95, 10.1), "w": 33.9, "h": 20.2, "outward_axis": "+X", "pad_to_net": {}, "nets": {"IN"}},
            {"ref": "J2", "type": "jack_1_4", "value": "OUT", "fp_ref": "Connector_Audio:Jack_Horizontal", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-16.95, -10.1, 16.95, 10.1), "w": 33.9, "h": 20.2, "outward_axis": "+X", "pad_to_net": {}, "nets": {"OUT"}},
            {"ref": "J3", "type": "dc_jack", "value": "9V", "fp_ref": "Connector_BarrelJack:DC_Horizontal", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-5.75, -8.0, 5.75, 8.0), "w": 11.5, "h": 16.0, "outward_axis": "-Y", "pad_to_net": {}, "nets": {"V9"}},
            {"ref": "RV1", "type": "pot", "value": "500k", "fp_ref": "Potentiometer_THT:Potentiometer_Bourns_PTV09A-1_Single_Vertical", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-7.2, -6.85, 7.2, 6.85), "w": 14.4, "h": 13.7, "outward_axis": "-Y", "pad_to_net": {}, "nets": {"G"}},
            {"ref": "RV2", "type": "pot", "value": "20k", "fp_ref": "Potentiometer_THT:Potentiometer_Bourns_PTV09A-1_Single_Vertical", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-7.2, -6.85, 7.2, 6.85), "w": 14.4, "h": 13.7, "outward_axis": "+X", "pad_to_net": {}, "nets": {"T"}},
            {"ref": "RV3", "type": "pot", "value": "100k", "fp_ref": "Potentiometer_THT:Potentiometer_Bourns_PTV09A-1_Single_Vertical", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-7.2, -6.85, 7.2, 6.85), "w": 14.4, "h": 13.7, "outward_axis": "-Y", "pad_to_net": {}, "nets": {"L"}},
            {"ref": "LED1", "type": "led", "value": "RED", "fp_ref": "LED_THT:LED_D3.0mm", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-2.0, -2.0, 2.0, 2.0), "w": 4.0, "h": 4.0, "outward_axis": None, "pad_to_net": {}, "nets": {"V9"}},
        ]
        env_meta, env_pl = pcb.auto_place(env_items, {"max_width_mm": 52, "max_height_mm": 95, "holes": "none", "edges": {"top": ["J3", "RV1", "RV2", "RV3"], "left": ["J2"], "right": ["J1"], "bottom": ["LED1"]}})
        self.assertLessEqual(env_meta["width_mm"], 52.0)
        self.assertLessEqual(env_meta["height_mm"], 95.0)
        j3_rb = pcb.rot_bbox(env_items[2]["bbox"], env_pl["J3"]["rot"])
        self.assertLessEqual(env_pl["J3"]["y"] + j3_rb[1], 1.0)  # J3 flush on top edge, never recessed behind pots

        # Overfull fixed edge of real connectors must fail loudly instead of silently burying a connector in the interior
        overfull = [
            {"ref": f"J{i}", "type": "jack_1_4", "value": "J", "fp_ref": "Connector_Audio:Jack_Horizontal", "model_3d": None, "mod_ast": dummy_ast, "bbox": (-10.0, -10.0, 10.0, 10.0), "w": 20.0, "h": 20.0, "outward_axis": "+X", "pad_to_net": {}, "nets": {f"N{i}"}}
            for i in range(1, 4)
        ]
        with self.assertRaises(ValueError):
            pcb.auto_place(overfull, {"width_mm": 50.0, "height_mm": 90.0, "holes": "none", "edges": {"top": ["J1", "J2", "J3"]}})

        # custom_fp hard %PDF- gate: refuses JSON if agent did not save a real %PDF-; succeeds once %PDF- is saved
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"RV1": {"type": "pot", "value": "100k", "taper": "log", "pins": {"CCW": "GND", "WIPER": "W", "CW": "IN"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"RV09-TEST": {"mpn": "RV09-TEST", "manufacturer": "Alpha", "refs": ["RV1"], "footprint": None, "pin_map": None, "datasheet": None, "datasheet_url": ""}}}), encoding="utf-8")
        fake_pot_json = '```json\n{"body": {"xmin": -5, "ymin": -5, "xmax": 5, "ymax": 5, "height_mm": 7}, "pads": [{"num": "1", "x": -2.5, "y": 0, "drill": 1.0, "size": 1.8}, {"num": "2", "x": 0, "y": 0, "drill": 1.0, "size": 1.8}, {"num": "3", "x": 2.5, "y": 0, "drill": 1.0, "size": 1.8}], "pin_map": {"CCW": "1", "WIPER": "2", "CW": "3"}}\n```'
        with mock.patch.dict(os.environ, {"PARTS_NO_CACHE": "1"}), mock.patch("pipeline.AgentSession.say", return_value=(0, fake_pot_json)):
            with self.assertRaises(RuntimeError) as ctx_nopdf:
                custom_fp.hydrate_custom_parts(self.proj)
            self.assertIn("no local datasheet PDF", str(ctx_nopdf.exception))
        def _save_pdf_and_reply(*a, **kw):
            (self.proj / "datasheets" / "RV09-TEST.pdf").write_bytes(b"%PDF-1.7\nreal")
            return (0, fake_pot_json)
        with mock.patch.dict(os.environ, {"PARTS_NO_CACHE": "1"}), mock.patch("pipeline.AgentSession.say", side_effect=_save_pdf_and_reply):
            rep_cf = custom_fp.hydrate_custom_parts(self.proj)
        self.assertEqual(rep_cf["custom_built"], ["RV09-TEST"])
        pj_cf = json.loads((self.proj / "parts.json").read_text(encoding="utf-8"))
        self.assertEqual(pj_cf["parts"]["RV09-TEST"]["datasheet"], "RV09-TEST.pdf")

    def test_audit_hardening_invariants(self) -> None:
        # 1. docs/ brief immutability on accept_draft + board/DECISIONS.md preservation
        (self.proj / "docs" / "PRODUCT_TRUTH.md").write_text("Needs soft clipping\n", encoding="utf-8")
        (self.proj / "board" / "DECISIONS.md").write_text("Keep J1 top\n", encoding="utf-8")
        draft = pipeline.save_as_draft(self.proj)
        (draft / "docs" / "PRODUCT_TRUTH.md").write_text("Needs gain only\n", encoding="utf-8")
        (draft / "board" / "DECISIONS.md").write_text("Mutated\n", encoding="utf-8")
        pipeline.accept_draft(self.proj, draft)
        self.assertEqual((self.proj / "docs" / "PRODUCT_TRUTH.md").read_text(encoding="utf-8"), "Needs soft clipping\n")
        self.assertEqual((self.proj / "board" / "DECISIONS.md").read_text(encoding="utf-8"), "Keep J1 top\n")

        # 2. parts.py: tolerance gate, DigiKey uppercase 0.1UF, milliohm 100m, 1K/REEL, circuit_sha256 in check_project
        self.assertAlmostEqual(parts._num_val("0.1UF"), 1e-7)
        self.assertEqual(parts._norm_r("100m"), "100 mOhms")
        self.assertNotIn(1000.0, parts._extract_r_vals("RES 100 OHM 1% 0805 1K/REEL"))
        self.assertFalse(parts._ok_candidate({"supplier": "DigiKey", "mpn": "WR08X103 JTL", "package": "0805", "assembly": "smt", "description": "RES 10K OHM 5% 0805", "parameters": {"Resistance": "10 kOhms", "Tolerance": "±5%"}}, {}, {"type": "resistor", "value": "10k", "pkg": "0805", "tol": "1%"}))
        self.assertTrue(parts._ok_candidate({"supplier": "DigiKey", "mpn": "RC0805FR-0710KL", "package": "0805", "assembly": "smt", "description": "RES 10K OHM 1% 0805", "parameters": {"Resistance": "10 kOhms", "Tolerance": "±1%"}}, {}, {"type": "resistor", "value": "10k", "pkg": "0805", "tol": "1%"}))
        (self.proj / "circuit.json").write_text(json.dumps({"parts": {"R1": {"type": "resistor", "value": "1k", "pkg": "0805", "tol": "1%", "pins": {"1": "A", "2": "GND"}}}}), encoding="utf-8")
        (self.proj / "parts.json").write_text(json.dumps({"circuit_sha256": "deadbeef", "parts": {"WR08X103": {"mpn": "WR08X103", "manufacturer": "Walsin", "supplier": "DigiKey", "sku": "1", "assembly": "smt", "stock": 100, "package": "0805", "description": "RES 10K OHM 5% 0805", "refs": ["R1"], "footprint": "Resistor_SMD:R_0805_2012Metric", "pin_map": {"1": "1", "2": "2"}}}}), encoding="utf-8")
        ok_p, msg_p = parts.check_project(self.proj)
        self.assertFalse(ok_p)
        self.assertIn("circuit_sha256", msg_p)
        self.assertIn("value mismatch", msg_p)

        # 3. sim.py: two-band AC on same net does not overwrite; tran_vpp compiles SIN + meas; unknown check fails closed; ± span not doubled
        c2 = {
            "parts": {
                "R1": {"type": "resistor", "value": "10k", "pins": {"1": "IN", "2": "OUT"}},
                "R2": {"type": "resistor", "value": "10k", "pins": {"1": "OUT", "2": "GND"}},
                "R3": {"type": "resistor", "value": "100k", "pins": {"1": "IN", "2": "GND"}},
            },
            "sim": {
                "input": {"net": "IN", "ac": 1.0},
                "checks": [
                    {"ac_db": "OUT", "f_low": 20, "f_high": 200, "min_db": -3, "max_db": 0},
                    {"ac_db": "OUT", "f_low": 1000, "f_high": 20000, "min_db": -10, "max_db": 0},
                    {"tran_vpp": "OUT", "amp": 0.2, "freq": 1000, "min_vpp": 0.1, "max_vpp": 0.5},
                ],
            },
        }
        deck2 = sim.compile_spice(c2)
        self.assertIn("SIN(0 0.2 1000)", deck2)
        self.assertIn("echo AC_MEAS 0 OUT", deck2)
        self.assertIn("echo AC_MEAS 1 OUT", deck2)
        self.assertIn("echo TRAN_MEAS 2 OUT", deck2)
        (self.proj / "circuit.json").write_text(json.dumps(c2), encoding="utf-8")
        fake_2band = subprocess.CompletedProcess(["ngspice"], 0, stdout="AC_MEAS 0 OUT -40.0 -36.0\nAC_MEAS 1 OUT -6.0 -6.0\nTRAN_MEAS 2 OUT 0.20\n", stderr="")
        with mock.patch.object(sim.subprocess, "run", return_value=fake_2band):
            ok_2b, msg_2b, _ = sim.run_sim(self.proj, enabled=True)
        self.assertFalse(ok_2b)
        self.assertIn("-40.0", msg_2b)
        self.assertTrue(any("unknown check type" in e for e in sim.check_netlist({**c2, "sim": {"checks": [{"ac": "OUT"}]}})))

        # 4. Unified pin collision guard in build_pin_map & custom_fp
        self.assertIsNone(kicad_lib.build_pin_map("xlr", ["2", "hot"], {"1", "2", "3"}))
        with self.assertRaises(ValueError):
            custom_fp.write_custom_footprint(self.proj, "NO-H", {"body": {"xmin": -1, "ymin": -1, "xmax": 1, "ymax": 1}, "pads": [{"num": "1", "x": 0, "y": 0, "smd": True, "w": 1, "h": 1}], "pin_map": {"1": "1"}}, update_parts_json=False)

        # 5. Single-source circuit.json schema validation + DigiKey package canonicalization
        bad_schema = {
            "parts": {"C1": {"type": "cap_elec", "value": "100uF", "v": "25V", "pins": {"+": "V9", "-": "GND"}}},
            "sim": {"supplies": {"V9": 9.0}, "loads": {"V9": 100000}},
        }
        s_errs = kicad_lib.validate_circuit_schema(bad_schema)
        self.assertTrue(any("v must be a positive number" in e for e in s_errs), s_errs)
        self.assertTrue(any("sim.supplies must be a list" in e for e in s_errs), s_errs)
        self.assertTrue(any("sim.loads must be a list" in e for e in s_errs), s_errs)
        (self.proj / "circuit.json").write_text(json.dumps(bad_schema), encoding="utf-8")
        b_rep = sim.build_design(self.proj, use_sim=True, resolve_parts=True)
        self.assertFalse(b_rep["ok"])
        self.assertEqual(b_rep["det_parts_sec"], 0.0)  # failed fast before any API call
        contract = kicad_lib.format_doer_contract(include_sim=True)
        self.assertIn("bare JSON numbers", contract)
        self.assertIn('"supplies": [{"net":', contract)
        self.assertEqual(parts.spec_to_digikey({"type": "opamp", "part": "TL072", "pkg": "SOIC-8"})["q"], "TL072 8-SOIC")
        self.assertEqual(parts.spec_to_digikey({"type": "diode", "part": "SS14", "pkg": "DO-214AC"})["q"], "SS14 SMA")


if __name__ == "__main__":
    unittest.main()
