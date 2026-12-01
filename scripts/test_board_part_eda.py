#!/usr/bin/env python3
"""Offline tests for importing EasyEDA converter output into a KiCad project."""
from __future__ import annotations

import contextlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import board_description
import board_part_eda
import board_part_fetch
import kicad_sexp


CODE = "C51904508"
SECOND_CODE = "C2040"
SYMBOL = """(symbol "{name}"
  (pin_names (offset 0.508))
  (in_bom yes) (on_board yes)
  (property "Reference" "U" (id 0) (at 0 5.08 0) (effects (font (size 1.27 1.27))))
  (property "Value" "{name}" (id 1) (at 0 -5.08 0) (effects (font (size 1.27 1.27))))
  (property
    "Footprint" "eda:{footprint}" (id 2)
    (at 0 -7.62 0) (effects (font (size 1.27 1.27)) hide))
  (symbol "{name}_0_1"
    (rectangle (start -2.54 2.54) (end 2.54 -2.54)
      (stroke (width 0) (type default)) (fill (type background))))
  (symbol "{name}_1_1"
    (pin power_in line (at -5.08 0 0) (length 2.54)
      (name "{pin}" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
  (symbol "{name}_2_1"
    (pin passive line (at 5.08 0 180) (length 2.54)
      (name "OUT (A)" (effects (font (size 1.27 1.27))))
      (number "A2" (effects (font (size 1.27 1.27)))))))
"""
FOOTPRINT = """(module easyeda2kicad:{name} (layer F.Cu) (tedit 5DC5F6A4)
  (attr smd)
  (fp_text reference REF** (at 0 -4) (layer F.SilkS)
    (effects (font (size 1 1) (thickness 0.15))))
  (fp_text value {name} (at 0 4) (layer F.Fab)
    (effects (font (size 1 1) (thickness 0.15))))
  (pad 1 smd rect (at 0 0) (size 0.45 0.6) (layers F.Cu F.Paste F.Mask))
  (pad A2 smd rect (at 0.8 0) (size 0.45 0.6) (layers F.Cu F.Paste F.Mask))
  (model "{model}"
    (offset (xyz 0.2 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 90))))
"""
STEP = (
    b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
    b"#1 = CARTESIAN_POINT('p1', (0.0, 0.0, 0.0));\n"
    b"#2 = CARTESIAN_POINT('p2', (1.0, 1.0, 3.0));\n"
    b"#3 = VERTEX_POINT('v1', #1);\n"
    b"#4 = VERTEX_POINT('v2', #2);\n"
    b"ENDSEC;\nEND-ISO-10303-21;\n"
)
FLAT_STEP = (
    b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
    b"#1 = CARTESIAN_POINT('p1', (0.0, 0.0, 0.0));\n"
    b"#2 = VERTEX_POINT('v1', #1);\n"
    b"ENDSEC;\nEND-ISO-10303-21;\n"
)
WRL = b"#VRML V2.0 utf8\n"


class PartEdaTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.board = self.root / "custom board"
        self.board.mkdir()
        base = pathlib.Path(__file__).resolve().parents[1] / "board" / "board.json"
        data = json.loads(base.read_text(encoding="utf-8"))
        data.update({
            "folder": "custom board",
            "kicad_project": "custom board/project.kicad_pro",
            "footprint_library": "custom board/local.pretty",
            "footprint_table": "custom board/fp-lib-table",
        })
        self.description = self.board / "description.json"
        self.description.write_text(json.dumps(data), encoding="utf-8")
        self.desc = board_description.load(self.description, root=self.root)
        self.sym_lib = self.board / "project.kicad_sym"
        self.pin = "VCC"
        self.model_suffixes = (".wrl", ".step")

    def _fake_export(self, command, **kwargs):
        if "upgrade" in command:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        code = command[2].split("=")[1]
        output = pathlib.Path(command[4])
        self.assertEqual(command, ["easyeda", "--full", f"--lcsc_id={code}", "--output", str(output), "--overwrite"])
        self.assertEqual(output.name, "eda")
        name, footprint = ("WS2812", "LED-SMD-4") if code == CODE else ("Connector", "HDR-2")
        symbol = SYMBOL.format(name=name, footprint=footprint, pin=self.pin)
        output.with_suffix(".kicad_sym").write_text(
            f"(kicad_symbol_lib (version 20211014) (generator easyeda2kicad)\n  {symbol})\n",
            encoding="utf-8",
        )
        fp_dir = output.with_suffix(".pretty")
        fp_dir.mkdir()
        models = output.with_suffix(".3dshapes")
        models.mkdir()
        (fp_dir / f"{footprint}.kicad_mod").write_text(
            FOOTPRINT.format(name=footprint, model=(models / f"{footprint}.wrl").as_posix()),
            encoding="utf-8",
        )
        for suffix in self.model_suffixes:
            (models / f"{footprint}{suffix}").write_bytes(STEP if suffix == ".step" else WRL)
        return subprocess.CompletedProcess(command, 0, stdout="EasyEDA exporter output", stderr="")

    def _import(self, codes=(CODE,), **kwargs):
        with mock.patch.object(board_part_eda.shutil, "which", return_value="easyeda") as which, \
                mock.patch.object(board_part_eda.subprocess, "run", side_effect=self._fake_export) as run:
            result = board_part_eda.fetch_eda_parts(codes, self.desc, **kwargs)
        which.assert_called_once_with("easyeda2kicad")
        easyeda_calls = [call for call in run.call_args_list if call.args and call.args[0] and call.args[0][0] == "easyeda"]
        self.assertEqual(len(easyeda_calls), len(codes))
        return result

    def _read(self, path):
        return kicad_sexp.parse(path.read_text(encoding="utf-8"))

    def test_import_creates_project_libraries_and_extracts_pins(self):
        [part] = self._import((" c51904508 ",))
        self.assertEqual(part["lcsc"], CODE)
        self.assertEqual(part["symbol_lib_id"], "project:WS2812")
        self.assertEqual(part["footprint_id"], "local:LED-SMD-4")
        self.assertEqual(part["model"], "${KIPRJMOD}/models/LED-SMD-4.step")
        self.assertEqual(part["model_status"], "ok")
        self.assertEqual(part["model_height_mm"], 3.0)
        self.assertEqual(part["qualification_state"], "candidate")
        self.assertEqual(part["pins"], [{"number": "1", "name": "VCC"}, {"number": "A2", "name": "OUT (A)"}])
        manifest = json.loads((self.desc.path("datasheets") / "eda_imports.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["parts"][CODE]["qualification_state"], "candidate")
        lib = self._read(self.sym_lib)
        self.assertEqual(kicad_sexp.child(lib, "version"), ["version", "20231120"])
        self.assertEqual(kicad_sexp.child(lib, "generator"), ["generator", "board-graph"])
        symbol = kicad_sexp.child(lib, "symbol")
        self.assertEqual(kicad_sexp.prop(symbol, "Footprint"), "local:LED-SMD-4")
        for filename, tag, name, uri in (
            ("sym-lib-table", "sym_lib_table", "project", "${KIPRJMOD}/project.kicad_sym"),
            ("fp-lib-table", "fp_lib_table", "local", "${KIPRJMOD}/local.pretty"),
        ):
            with self.subTest(filename=filename):
                table = self._read(self.board / filename)
                self.assertEqual(table[0], tag)
                [entry] = kicad_sexp.children(table, "lib")
                self.assertEqual(kicad_sexp.child(entry, "name"), ["name", name])
                self.assertEqual(kicad_sexp.child(entry, "type"), ["type", "KiCad"])
                self.assertEqual(kicad_sexp.child(entry, "uri"), ["uri", uri])
        fp = self._read(self.board / "local.pretty" / "LED-SMD-4.kicad_mod")
        model = kicad_sexp.child(fp, "model")
        self.assertEqual(model[1], part["model"])
        self.assertEqual(kicad_sexp.child(model, "offset"), ["offset", ["xyz", "0.2", "0", "0"]])
        self.assertEqual(kicad_sexp.child(model, "rotate"), ["rotate", ["xyz", "0", "0", "90"]])
        self.assertEqual((self.board / "models" / "LED-SMD-4.step").read_bytes(), STEP)
        self.assertFalse((self.board / "models" / "LED-SMD-4.wrl").exists())

    def test_merge_preserves_unrelated_entries_and_updates_in_place(self):
        other_symbol = '(symbol "Original" (symbol "Original_0_1"))'
        other_entry = '(lib (name "Other")(type "KiCad")(uri "${KIPRJMOD}/Other.kicad_sym")(options "")(descr "Keep"))'
        self.sym_lib.write_text(f'(kicad_symbol_lib (version 20231120) (generator "kicad")\n  {other_symbol}\n)\n',
                                encoding="utf-8")
        table = self.board / "sym-lib-table"
        table.write_text(f"(sym_lib_table (version 7)\n  {other_entry}\n)\n", encoding="utf-8")
        self._import((CODE, SECOND_CODE))
        before = {p: p.read_bytes() for p in self.board.rglob("*") if p.is_file()}
        self._import((CODE, SECOND_CODE))
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.pin = "VIN"
        with self.assertRaisesRegex(ValueError, "--overwrite"):
            self._import()
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        [updated] = self._import(overwrite=True)
        self.assertEqual(updated["pins"][0], {"number": "1", "name": "VIN"})
        symbols = kicad_sexp.children(self._read(self.sym_lib), "symbol")
        self.assertEqual([s[1] for s in symbols], ["Original", "WS2812", "Connector"])
        self.assertEqual([p["name"] for p in board_part_eda._pins(symbols[1])], ["VIN", "OUT (A)"])
        self.assertIn(other_symbol, self.sym_lib.read_text(encoding="utf-8"))
        self.assertIn(other_entry, table.read_text(encoding="utf-8"))

    def test_wrl_only_and_missing_model_are_rejected_cleanly(self):
        self.model_suffixes = (".wrl",)
        [part] = self._import()
        self.assertIsNone(part["model"])
        self.assertEqual(part["model_status"], "rejected_wrl_only")
        self.assertFalse((self.board / "models" / "LED-SMD-4.wrl").exists())
        self.model_suffixes = ()
        [part] = self._import((SECOND_CODE,))
        self.assertIsNone(part["model"])
        self.assertEqual(part["model_status"], "missing")
        self.assertIsNone(kicad_sexp.child(self._read(self.board / "local.pretty" / "HDR-2.kicad_mod"), "model"))

    def test_sanitizes_edge_cuts_and_zero_annular_pegs_and_rolls_back_on_failure(self):
        hazards_fp = (
            '(footprint "RJ45" (layer "F.Cu")\n'
            '  (fp_line (start 0 0) (end 10 0) (layer "Edge.Cuts") (width 0.25))\n'
            '  (pad "" thru_hole circle (at 5 5) (size 1.8 1.8) (drill 1.8) (layers "*.Cu" "*.Mask"))\n'
            ')\n'
        )
        tree = kicad_sexp.parse(hazards_fp)
        sanitizations, warnings = board_part_eda._sanitize_footprint_tree(tree)
        self.assertEqual(len(sanitizations), 2)
        self.assertTrue(any("Edge.Cuts" in s for s in sanitizations))
        self.assertTrue(any("np_thru_hole" in s for s in sanitizations))
        self.assertEqual(kicad_sexp.child(kicad_sexp.child(tree, "fp_line"), "layer"), ["layer", "F.Fab"])
        self.assertEqual(kicad_sexp.child(tree, "pad")[2], "np_thru_hole")

        # Second-part failure must leave project completely untouched (first part not published).
        def fail_second(command, **kwargs):
            if "upgrade" in command:
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            if len(command) > 2 and SECOND_CODE in command[2]:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")
            return self._fake_export(command, **kwargs)

        with mock.patch.object(board_part_eda.shutil, "which", return_value="easyeda"), \
                mock.patch.object(board_part_eda.subprocess, "run", side_effect=fail_second):
            with self.assertRaisesRegex(ValueError, SECOND_CODE):
                board_part_eda.fetch_eda_parts((CODE, SECOND_CODE), self.desc)
        self.assertFalse((self.board / "local.pretty" / "LED-SMD-4.kicad_mod").exists())
        self.assertFalse((self.board / "models" / "LED-SMD-4.step").exists())
        self.assertFalse(self.sym_lib.exists())

    def test_cli_accepts_multiple_codes_and_board_description(self):
        output = io.StringIO()
        with mock.patch.object(board_part_eda.tool_paths, "project_root", return_value=self.root), \
                mock.patch.object(board_part_eda.shutil, "which", return_value="easyeda"), \
                mock.patch.object(board_part_eda.subprocess, "run", side_effect=self._fake_export), \
                contextlib.redirect_stdout(output):
            status = board_part_eda.main([
                "--lcsc", CODE, "--lcsc", SECOND_CODE, "--json", "--overwrite",
                "--board-description", str(self.description.relative_to(self.root)),
            ])
        self.assertEqual(status, 0)
        self.assertEqual([part["lcsc"] for part in json.loads(output.getvalue())], [CODE, SECOND_CODE])

    def test_converter_discovery_uses_python_directories_and_has_install_hint(self):
        ipc_python = self.root / "ipc" / "python"
        with mock.patch.dict(board_part_eda.os.environ, {"KICAD_IPC_PYTHON": str(ipc_python)}), \
                mock.patch.object(board_part_eda.shutil, "which", side_effect=[None, None, "ipc/easyeda"]) as which:
            self.assertEqual(board_part_eda._find_converter(), "ipc/easyeda")
        self.assertEqual(which.call_args_list, [
            mock.call("easyeda2kicad"),
            mock.call("easyeda2kicad", path=str(pathlib.Path(sys.executable).parent)),
            mock.call("easyeda2kicad", path=str(ipc_python.parent)),
        ])
        with mock.patch.object(board_part_eda.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "pip install easyeda2kicad==1.0.1"):
                board_part_eda.fetch_eda_parts([CODE], self.desc)

    def test_part_fetch_forwards_eda_and_reports_it_with_rendered_datasheets(self):
        record = {"part": CODE, "listed_manufacturer": "Maker", "listed_mpn": "WS2812",
                  "class": "Basic", "stock": 320, "unit_price_usd": 0.14, "package": "SMD"}
        imported = {"lcsc": CODE, "symbol_lib_id": "project:WS2812", "footprint_id": "local:LED-SMD-4",
                    "model": "${KIPRJMOD}/models/LED-SMD-4.step", "pins": []}
        for flags in (["--eda"], ["--eda", "--json"], ["--json"]):
            output = io.StringIO()
            want_eda = "--eda" in flags
            with self.subTest(flags=flags), mock.patch.object(board_part_fetch, "ROOT", self.root), \
                    mock.patch.object(board_part_fetch, "fetch_lcsc_detail", return_value=record), \
                    mock.patch.object(board_part_fetch, "fetch_datasheet", return_value="WS2812.pdf"), \
                    mock.patch.object(board_part_fetch, "render_datasheet", return_value={"pages": ["WS2812_p-1.png"]}) as render, \
                    mock.patch.object(board_part_eda, "fetch_eda_parts", return_value=[imported]) as fetch, \
                    contextlib.redirect_stdout(output):
                self.assertEqual(board_part_fetch.main([
                    "--lcsc", CODE, "--render", "--board-description", str(self.description), *flags,
                ]), 0)
                render.assert_called_once()
                if want_eda:
                    fetch.assert_called_once_with([CODE], mock.ANY)
                    self.assertEqual(fetch.call_args.args[1].file, self.description)
                else:
                    fetch.assert_not_called()
                if "--json" in flags:
                    self.assertEqual(json.loads(output.getvalue()).get("eda"), [imported] if want_eda else None)
                else:
                    self.assertIn("rendered=1p", output.getvalue())
                    self.assertIn(board_part_eda.format_part(imported), output.getvalue())


if __name__ == "__main__":
    unittest.main()
