#!/usr/bin/env python3
"""Offline unit tests for pipeline.py, parts.py, and sim.py."""
from __future__ import annotations

import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import parts
import pipeline
import sim


class SimplePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._td.name) / "proj"
        (self.proj / "board").mkdir(parents=True)
        (self.proj / "docs").mkdir(parents=True)
        (self.proj / "board" / "saved.txt").write_text("original", encoding="utf-8")

    def tearDown(self) -> None:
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

        (self.proj / "parts.json").write_text(json.dumps({"parts": {"TL072IDR": dk}}), encoding="utf-8")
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
        bad_circuit = {"parts": {"R1": {"type": "resistor", "value": "10k", "pins": {"1": "VCC", "2": "FLOATING"}}}}
        errs = sim.check_netlist(bad_circuit)
        self.assertTrue(any("GND" in e for e in errs))
        self.assertTrue(any("FLOATING" in e for e in errs))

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


if __name__ == "__main__":
    unittest.main()
