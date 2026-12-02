#!/usr/bin/env python3
"""Offline unit tests for the elementary pipeline.py state machine and Save-As drafts."""
from __future__ import annotations

import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import parts
import pipeline


class SimplePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._td.name) / "proj"
        (self.proj / "board").mkdir(parents=True)
        (self.proj / "hardware").mkdir(parents=True)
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

    def test_state_increments_and_retries_pass_error_reason(self) -> None:
        seen_errors: list[tuple[str, int, str]] = []

        def fake_do(stage: str, draft: pathlib.Path, board_name: str, attempt: int, last_error: str) -> None:
            seen_errors.append((stage, attempt, last_error))
            (draft / "board" / f"{stage}.ok").write_text(f"attempt={attempt}", encoding="utf-8")

        def fake_check(stage: str, draft: pathlib.Path, board_name: str) -> tuple[bool, str]:
            if stage == "placement" and (draft / "board" / "placement.ok").read_text(encoding="utf-8") == "attempt=1":
                return False, "silk clipped"
            return True, "ok"

        rc = pipeline.run_pipeline(self.proj, max_retries=2, do_fn=fake_do, check_fn=fake_check)
        self.assertEqual(rc, 0)
        self.assertEqual(pipeline.read_state(self.proj), len(pipeline.STAGES) - 1)
        self.assertIn(("placement", 2, "silk clipped"), seen_errors)
        self.assertTrue((self.proj / "board" / "package.ok").is_file())
        self.assertFalse((self.proj / pipeline.DRAFT_DIR).exists())

    def test_exhausted_retries_discards_draft_and_preserves_saved_state(self) -> None:
        def bad_do(stage: str, draft: pathlib.Path, board_name: str, attempt: int, last_error: str) -> None:
            (draft / "board" / "saved.txt").write_text("corrupted", encoding="utf-8")

        rc = pipeline.run_pipeline(self.proj, max_retries=2, do_fn=bad_do, check_fn=lambda *_: (False, "broken"))
        self.assertEqual(rc, 1)
        self.assertEqual(pipeline.read_state(self.proj), 0)
        self.assertEqual((self.proj / "board" / "saved.txt").read_text(encoding="utf-8"), "original")
        self.assertFalse((self.proj / pipeline.DRAFT_DIR).exists())

    def test_agent_session_resumes_conversation_and_writes_transcript(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, cwd, env=None, timeout=900):
            calls.append(list(cmd))
            payload = {"conversation_id": "conv-123", "response": f"reply-{len(calls)}", "duration_seconds": 1.2}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        transcript = self.proj / "chat_placement.txt"
        session = pipeline.AgentSession("DOER", self.proj, transcript=transcript)
        with mock.patch.object(pipeline, "run_cmd", side_effect=fake_run):
            rc1, r1 = session.say("first prompt")
            rc2, r2 = session.say("fix the silkscreen")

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
        ms = parts.parse_mouser_part({
            "MouserPartNumber": "568-NC3FD-L-1", "ManufacturerPartNumber": "NC3FD-L-1",
            "Manufacturer": "Neutrik", "Availability": "1,234 In Stock",
            "PriceBreaks": [{"Price": "$4.12"}], "DataSheetUrl": "https://example.com/xlr.pdf",
        })
        self.assertEqual((ms["stock"], ms["unit_price_usd"]), (1234, 4.12))

        (self.proj / "board" / "local.kicad_sym").write_text('(kicad_symbol_lib (symbol "TL072"))', encoding="utf-8")
        (self.proj / "board" / "local.pretty").mkdir(parents=True)
        fp_smd = self.proj / "board" / "local.pretty" / "SOIC-8.kicad_mod"
        fp_smd.write_text('(footprint "SOIC-8" (pad "1" smd rect) (pad "" np_thru_hole circle) (model "${KIPRJMOD}/models/SOIC-8.step"))', encoding="utf-8")
        fp_tht = self.proj / "board" / "local.pretty" / "DIP-8.kicad_mod"
        fp_tht.write_text('(footprint "DIP-8" (pad "1" thru_hole circle))', encoding="utf-8")
        self.assertEqual(parts.assembly_of(fp_smd), "smt")
        self.assertEqual(parts.assembly_of(fp_tht), "tht")
        (self.proj / "board" / "models").mkdir(parents=True)
        (self.proj / "board" / "models" / "SOIC-8.step").write_text("ISO-10303-21;\n#1=CARTESIAN_POINT('',(0.0,0.0,1.75));\n", encoding="utf-8")
        (self.proj / "datasheets").mkdir()
        (self.proj / "datasheets" / "TL072IDR.pdf").write_bytes(b"%PDF-1.4\n")
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"TL072IDR": {
            **dk, "assembly": "smt", "symbol": "local:TL072", "footprint": "local:SOIC-8", "datasheet": "TL072IDR.pdf", "height_mm": 1.75,
        }}}), encoding="utf-8")
        ok, msg = parts.check_project(self.proj)
        self.assertTrue(ok, msg)
        (self.proj / "parts.json").write_text(json.dumps({"parts": {"TL072IDR": {
            **dk, "assembly": "smt", "symbol": "local:TL072", "footprint": "local:SOIC-8", "datasheet": "TL072IDR.pdf", "height_mm": 5.0,
        }}}), encoding="utf-8")
        ok2, msg2 = parts.check_project(self.proj)
        self.assertFalse(ok2)
        self.assertIn("STEP height 1.75 mm", msg2)


if __name__ == "__main__":
    unittest.main()
