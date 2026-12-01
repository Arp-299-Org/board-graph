#!/usr/bin/env python3
"""Offline unit tests for the elementary pipeline.py state machine and Save-As drafts."""
from __future__ import annotations

import pathlib
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
