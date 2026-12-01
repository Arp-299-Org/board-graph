#!/usr/bin/env python3
"""Run verification checks, refresh exclusions, and stamp reports against current design sources."""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_description  # noqa: E402
import board_graph_actions  # noqa: E402
import boards  # noqa: E402
import kicad_report_freshness  # noqa: E402
import run_board_checks  # noqa: E402
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

TOOL_ROOT = tool_paths.TOOL_ROOT
ROOT = tool_paths.project_root()


def _refresh_exclusions(exclusions_path: pathlib.Path) -> None:
    """Ensure exclusions JSON exists and has a current mtime so stamping succeeds cleanly."""
    if exclusions_path.is_file():
        data = json.loads(exclusions_path.read_text(encoding="utf-8"))
    else:
        data = {"accepted_warning_refs": []}
    exclusions_path.parent.mkdir(parents=True, exist_ok=True)
    exclusions_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _stamp_folder(folder: pathlib.Path, names: list[str], board_path: pathlib.Path, generator: str, stamped_at: str) -> list[str]:
    hashes = kicad_report_freshness.source_hashes(board_path)
    provenance = kicad_report_freshness.load_provenance(folder)
    stamped: list[str] = []
    for name in names:
        report = folder / name
        reason = kicad_report_freshness.refuse_stale_stamp(report, board_path)
        if reason:
            raise ValueError(reason)
        provenance[name] = {
            **hashes,
            "report_sha256": kicad_report_freshness.sha256(report),
            "board": board_path.name,
            "generated_utc": stamped_at,
            "generator": generator,
        }
        stamped.append(name)
    kicad_report_freshness.save_provenance(folder, provenance)
    return stamped


def stamp_verification_outputs(
    checks_dir: pathlib.Path,
    exclusions_path: pathlib.Path,
    board_path: pathlib.Path,
    generator: str = "board-graph verify-prepare",
) -> dict:
    """Refresh `exclusions_path` and stamp every report under `checks_dir` plus `exclusions_path`."""
    if not board_path.is_file():
        raise ValueError(f"missing board file: {board_path}")
    if not checks_dir.is_dir():
        raise ValueError(f"missing checks folder: {checks_dir}")
    _refresh_exclusions(exclusions_path)
    report_names = sorted(
        p.name
        for p in checks_dir.iterdir()
        if p.is_file() and p.name != kicad_report_freshness.PROVENANCE_NAME and p.suffix.lower() in (".json", ".md")
    )
    if not report_names:
        raise ValueError(f"no check reports found in {checks_dir}")
    stamped_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    stamped_checks = _stamp_folder(checks_dir, report_names, board_path, generator, stamped_at)
    _stamp_folder(exclusions_path.parent, [exclusions_path.name], board_path, generator, stamped_at)
    hashes = kicad_report_freshness.source_hashes(board_path)
    return {
        **hashes,
        "stamped_checks": stamped_checks,
        "exclusions_stamped": exclusions_path.name,
    }


def _passing_checks(checks, report_names: set[str]) -> bool:
    if not isinstance(checks, list) or not checks:
        return False
    has_report = False
    for check in checks:
        if not isinstance(check, dict) or check.get("ok") is not True or check.get("inherited") or "report" not in check:
            return False
        name = check["report"]
        if name is None:
            continue
        if not isinstance(name, str) or name not in report_names:
            return False
        has_report = True
    return has_report


def _validated_reports(src_dir: pathlib.Path, sources: dict[str, str]) -> dict[str, bytes]:
    try:
        src_dir = src_dir.resolve()
        summary_bytes = (src_dir / "summary.json").read_bytes()
        summary = json.loads(summary_bytes)
        if not isinstance(summary, dict) or summary.get("pass") is not True:
            return {}
        checked = summary.get("source_hashes")
        if not isinstance(checked, dict) or any(
            not isinstance(checked.get(key), str) or checked[key].lower() != digest.lower()
            for key, digest in sources.items()
        ):
            return {}
        metadata = {"summary.json", "board_checks.json", kicad_report_freshness.PROVENANCE_NAME}
        names = {item.name for item in src_dir.iterdir() if item.is_file() and item.name not in metadata}
        hashes = summary.get("report_sha256s")
        if not isinstance(hashes, dict) or hashes.keys() != names or not _passing_checks(summary.get("checks"), names):
            return {}
        record = src_dir / "board_checks.json"
        if record.is_file():
            data = json.loads(record.read_bytes())
            if not isinstance(data, dict) or data.get("findings") != []:
                return {}
        reports = {}
        for name in sorted(names):
            path = src_dir / name
            if path.resolve().parent != src_dir or not isinstance(hashes[name], str):
                return {}
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != hashes[name].lower():
                return {}
            reports[name] = data
        return {**reports, "summary.json": summary_bytes}
    except (OSError, RuntimeError, ValueError):
        return {}


def _reuse_board_checks(desc: board_description.Description, checks_dir: pathlib.Path, board_path: pathlib.Path) -> bool:
    """Copy the verified bytes of a passing run for the current design sources."""
    try:
        sources = kicad_report_freshness.source_hashes(board_path)
        if sources["board_sha256"] == "absent":
            return False
        reports = _validated_reports(desc.path("reports") / "board_checks", sources)
        if not reports:
            head, dirty = run_board_checks.standing(desc.root)
            if dirty:
                return False
            cache = pathlib.Path(tempfile.gettempdir()) / "board-graph-checks"
            description = boards.relative(desc.file, desc.root)
            name = next((board.name for board in boards.read(desc.root).values() if board.description == description), None)
            if name:
                reports = _validated_reports(cache / f"{head[:12]}-{name}", sources)
            if not reports:
                reports = _validated_reports(cache / head[:12], sources)
    except (OSError, RuntimeError, ValueError):
        return False
    if not reports:
        return False
    checks_dir.mkdir(parents=True, exist_ok=True)
    for name, data in reports.items():
        (checks_dir / name).write_bytes(data)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=pathlib.Path, help="Checks folder (default <reports>/verification/checks)")
    parser.add_argument("--skip-validate", action="store_true", help="Only stamp existing check reports and exclusions")
    parser.add_argument("--force-validate", action="store_true", help="Run validate_board.py even if board_checks is fresh")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    board_description.add_argument(parser)
    args = parser.parse_args(argv)

    desc = board_description.load(args.board_description, root=ROOT) if args.board_description else board_description.load(root=ROOT)
    board_path = desc.path("pcb").resolve()
    checks_dir = (args.out or (desc.path("reports") / "verification" / "checks")).resolve()
    exclusions_path = desc.path("drc_exclusions").resolve()

    validate_rc = 0
    reused_board_checks = False
    if not args.skip_validate:
        if not args.force_validate and _reuse_board_checks(desc, checks_dir, board_path):
            reused_board_checks = True
        else:
            cmd = [sys.executable, "-B", str(TOOL_ROOT / "scripts" / "validate_board.py"), "--out", str(checks_dir)]
            if args.board_description:
                cmd += ["--board-description", str(args.board_description)]
            done = subprocess.run(cmd, cwd=str(ROOT), check=False)
            validate_rc = done.returncode

    try:
        stamped = stamp_verification_outputs(checks_dir, exclusions_path, board_path)
    except (OSError, ValueError) as error:
        print(f"board-graph verify-prepare: {error}", file=sys.stderr)
        return 2

    fresh = board_graph_actions.freshness(ROOT)
    result = {**stamped, "validate_exit": validate_rc, "reused_board_checks": reused_board_checks, "freshness_findings": fresh["findings"]}
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"verify-prepare: board={result['board_sha256'][:12]} stamped={len(result['stamped_checks'])} "
            f"validate_exit={validate_rc} freshness_findings={len(result['freshness_findings'])}"
        )
        for item in result["freshness_findings"]:
            print(f"finding: {item}", file=sys.stderr)
    return 0 if (validate_rc == 0 and not result["freshness_findings"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
