#!/usr/bin/env python3
"""Audit lifecycle enforcement: generate, handle, dispose.

A dated report is evidence about one exact board state. The moment the board
changes, that evidence is void, but the file keeps sitting there looking
authoritative. That is how a stale audit gets cited as current truth, and how a
manufacturing package can be certified against gates that were run on a
different board.

This tool closes that gap by recording SHA-256 hashes of each report and the
design sources it describes:

  stamp    record the report and current design source hashes
  check    classify every report as fresh, stale, or unknown, and fail if a
           required report is not fresh
  dispose  move non-fresh reports into reports/superseded/<date>/ so nothing
           can mistake them for current evidence

A report with no provenance entry is UNKNOWN, which counts as not fresh. That
default is deliberate: unverifiable evidence gets regenerated, never trusted.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import pathlib
import shutil
import sys

PROVENANCE_NAME = "provenance.json"


def sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def source_hashes(board: pathlib.Path) -> dict[str, str]:
    sources = {
        "board_sha256": board,
        "schematic_sha256": board.with_suffix(".kicad_sch"),
        "dru_sha256": board.with_suffix(".kicad_dru"),
        "project_sha256": board.with_suffix(".kicad_pro"),
    }
    return {key: sha256(path) if path.is_file() else "absent" for key, path in sources.items()}


def _dir_digest(folder: pathlib.Path) -> str:
    if not folder.is_dir():
        return "absent"
    entries = {
        p.relative_to(folder).as_posix(): sha256(p)
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest().upper()


def _subsheets_digest(schematic: pathlib.Path) -> str:
    if not schematic.is_file():
        return "absent"
    import kicad_sexp

    root_dir = schematic.parent.resolve()
    pending, seen, hashes = [schematic.resolve()], set(), {}
    while pending:
        cur = pending.pop()
        if cur in seen or not cur.is_file():
            continue
        seen.add(cur)
        try:
            tree = kicad_sexp.parse(cur.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for sheet in kicad_sexp.children(tree, "sheet"):
            fname = kicad_sexp.prop(sheet, "Sheetfile") or kicad_sexp.prop(sheet, "Sheet file")
            if not fname:
                continue
            base = root_dir if fname.startswith("${KIPRJMOD}/") else cur.parent
            rel = pathlib.Path(fname.removeprefix("${KIPRJMOD}/"))
            if not rel.is_absolute():
                nxt = (base / rel).resolve()
                if nxt != schematic.resolve():
                    key = nxt.relative_to(root_dir).as_posix() if nxt.is_relative_to(root_dir) else str(nxt)
                    hashes[key] = sha256(nxt) if nxt.is_file() else "absent"
                    pending.append(nxt)
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode("utf-8")).hexdigest().upper() if hashes else "absent"


def _opt_desc_path(desc, key: str) -> pathlib.Path | None:
    try:
        return desc.path(key)
    except (KeyError, AttributeError, ValueError):
        return None


def validation_inputs(desc, *, board_path: pathlib.Path | None = None, tool_root: pathlib.Path | None = None) -> dict[str, str]:
    """Complete deterministic fingerprint of every file and tool input `validate_board.py` consumes."""
    import routing_evidence
    import tool_paths

    troot = pathlib.Path(tool_root or tool_paths.TOOL_ROOT).resolve()
    board = _opt_desc_path(desc, "pcb") or board_path
    if board is None:
        raise ValueError("missing board path for validation_inputs")
    sch = _opt_desc_path(desc, "schematic") or board.with_suffix(".kicad_sch")
    proj = _opt_desc_path(desc, "kicad_project") or board.with_suffix(".kicad_pro")
    proj_dir = proj.parent
    opt = lambda p: sha256(p) if p and p.is_file() else "absent"  # noqa: E731
    elec = getattr(desc, "electrical_audit", None) or {}
    baud = getattr(desc, "board_audit", None) or {}
    receipt_hashes = {}
    try:
        pcb_rel = desc.rel("pcb")
        for rdir in routing_evidence.routing_receipt_dirs(desc.root, pcb_rel, getattr(desc, "routing_agent", None)):
            if rdir.is_dir():
                for rf in sorted(rdir.rglob("run-*.jsonl")):
                    if rf.is_file():
                        rel = rf.resolve().relative_to(desc.root.resolve()).as_posix() if rf.resolve().is_relative_to(desc.root.resolve()) else str(rf)
                        receipt_hashes[rel] = sha256(rf)
    except (KeyError, AttributeError, ValueError):
        pass
    manifest = troot / "tools" / "board_graph_tool.json"
    if manifest.is_file():
        tool_hash = sha256(manifest)
    else:
        val_py = troot / "scripts" / "validate_board.py"
        tool_hash = sha256(val_py) if val_py.is_file() else "absent"
    try:
        import kicad_ipc

        cli_launcher = kicad_ipc.invoke_kicad_cli_path()
        cli_hash = f"{kicad_ipc._cli_version(cli_launcher)}:{kicad_ipc._cli_fingerprint(cli_launcher)}"
    except Exception:
        cli_hash = "unknown"
    fp_lib = _opt_desc_path(desc, "footprint_library")
    return {
        **source_hashes(board),
        "subsheets_sha256": _subsheets_digest(sch),
        "parts_data_sha256": opt(_opt_desc_path(desc, "parts_data")),
        "drc_exclusions_sha256": opt(_opt_desc_path(desc, "drc_exclusions")),
        "board_description_sha256": opt(getattr(desc, "file", None)),
        "fp_lib_table_sha256": opt(_opt_desc_path(desc, "footprint_table")),
        "sym_lib_table_sha256": opt(proj_dir / "sym-lib-table"),
        "footprint_library_sha256": _dir_digest(fp_lib) if fp_lib is not None else "absent",
        "symbol_library_sha256": opt(proj.with_suffix(".kicad_sym")),
        "electrical_audit_script_sha256": opt(desc.root / elec["script"]) if elec.get("script") else "absent",
        "electrical_audit_waivers_sha256": opt(desc.root / elec["waivers"]) if elec.get("waivers") else "absent",
        "board_audit_script_sha256": opt(desc.root / baud["script"]) if baud.get("script") else "absent",
        "board_audit_args_sha256": hashlib.sha256(json.dumps(baud.get("args", [])).encode("utf-8")).hexdigest().upper() if baud else "absent",
        "routing_receipts_sha256": hashlib.sha256(json.dumps(receipt_hashes, sort_keys=True).encode("utf-8")).hexdigest().upper() if receipt_hashes else "absent",
        "tool_build_sha256": tool_hash,
        "kicad_cli_sha256": cli_hash,
    }


def validation_digest(inputs: dict[str, str]) -> str:
    """Single SHA-256 summary of a `validation_inputs()` mapping."""
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode("utf-8")).hexdigest().upper()


def load_provenance(reports: pathlib.Path) -> dict:
    path = reports / PROVENANCE_NAME
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_provenance(reports: pathlib.Path, data: dict) -> None:
    (reports / PROVENANCE_NAME).write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def self_declared_date(path: pathlib.Path) -> datetime.datetime | None:
    """The date a report claims for itself, if it carries one.

    KiCad's JSON reports record when they were generated. That is the one piece
    of evidence a stamp cannot fake, because it comes from the tool that produced
    the file rather than from whoever is stamping it.
    """
    if path.suffix.lower() != ".json":
        return None
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        value = report.get("date") if isinstance(report, dict) else None
        return datetime.datetime.fromisoformat(value) if value else None
    except (json.JSONDecodeError, ValueError, OSError):
        return None


def refuse_stale_stamp(path: pathlib.Path, board: pathlib.Path) -> str | None:
    """Why this file must not be stamped against this board, or None.

    A stamp is an assertion by whoever runs it, and an assertion made in a loop
    over a list of filenames is not an inspection. This is what makes the stamp
    mean something: a report that says it was generated before the board was last
    saved cannot possibly describe it, so refuse regardless of intent.

    Paid for on 2026-07-25, when a July 12 DRC report was batch-stamped against a
    July 25 board with a generator string about reviewing 3D renders. The stamp
    made a stale file look fresh, and the safeguard became the vector.
    """
    utc = datetime.timezone.utc
    board_mtime = datetime.datetime.fromtimestamp(board.stat().st_mtime, utc)
    declared = self_declared_date(path)
    # astimezone interprets a naive report date in the local time zone.
    if declared is not None and declared.astimezone(utc) < board_mtime:
        return (f"{path.name} says it was generated {declared.isoformat(timespec='seconds')}, "
                f"before the board was last saved "
                f"{board_mtime.isoformat(timespec='seconds')}. Regenerate it; "
                f"stamping cannot make it describe this board.")
    file_mtime = datetime.datetime.fromtimestamp(path.stat().st_mtime, utc)
    if file_mtime < board_mtime - datetime.timedelta(seconds=1):
        return (f"{path.name} was last written {file_mtime.isoformat(timespec='seconds')}, "
                f"before the board at {board_mtime.isoformat(timespec='seconds')}. "
                f"Regenerate it rather than stamping it.")
    return None


def classify(
    reports: pathlib.Path,
    board: pathlib.Path,
    *,
    extra_hashes: dict[str, str] | None = None,
    desc=None,
) -> dict[str, str]:
    """Return {report filename: fresh|stale|unknown} for every report present."""
    current = source_hashes(board)
    if extra_hashes:
        current.update(extra_hashes)
    provenance = load_provenance(reports)
    current_val_sha: str | None = None
    if desc is not None and any(isinstance(r, dict) and "validation_sha256" in r for r in provenance.values()):
        effective_desc = desc
        if hasattr(desc, "root") and not board.resolve().is_relative_to(pathlib.Path(desc.root).resolve()):
            try:
                rel_pcb = pathlib.Path(desc.rel("pcb"))
                inferred_root = board.resolve().parents[len(rel_pcb.parts) - 1]
                desc_file = getattr(desc, "file", None)
                candidate = inferred_root / pathlib.Path(desc_file).relative_to(desc.root) if desc_file else None
                if candidate and candidate.is_file():
                    import board_description

                    effective_desc = board_description.load(candidate, root=inferred_root)
                else:
                    effective_desc = None
            except Exception:
                effective_desc = None
        if effective_desc is not None:
            current_val_sha = validation_digest(validation_inputs(effective_desc, board_path=board))
    verdicts: dict[str, str] = {}
    for path in sorted(reports.iterdir()):
        if not path.is_file() or path.name == PROVENANCE_NAME:
            continue
        if path.suffix.lower() not in {".json", ".md"}:
            continue
        record = provenance.get(path.name)
        if not isinstance(record, dict):
            verdicts[path.name] = "unknown"
            continue
        val_ok = True
        if current_val_sha is not None and "validation_sha256" in record:
            val_ok = record.get("validation_sha256") == current_val_sha
        matches = (
            current["board_sha256"] != "absent"
            and all(record.get(key, "absent") == digest for key, digest in current.items())
            and val_ok
            and "report_sha256" in record
            and sha256(path) == record["report_sha256"]
        )
        verdicts[path.name] = "fresh" if matches else "stale"
    return verdicts


def require_fresh(reports: pathlib.Path, board: pathlib.Path, required: list[str]) -> None:
    """Raise if any required report does not describe the current sources.

    Intended for callers that turn reports into claims, above all the
    manufacturing packager.
    """
    verdicts = classify(reports, board)
    problems = []
    for name in required:
        verdict = verdicts.get(name, "missing")
        if verdict != "fresh":
            problems.append(f"{name}: {verdict}")
    if problems:
        raise RuntimeError(
            "Refusing to consume reports that do not describe the current board "
            f"({board.name}):\n  " + "\n  ".join(problems) +
            "\nRegenerate the gates against this board and stamp them with "
            "scripts/kicad_report_freshness.py stamp."
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["stamp", "check", "dispose"])
    parser.add_argument("--reports", type=pathlib.Path, required=True)
    parser.add_argument("--board", type=pathlib.Path, required=True)
    parser.add_argument("--report", action="append", default=[],
                        help="stamp: report filename to bind to the current sources")
    parser.add_argument("--generator", default="",
                        help="stamp: command that produced the report, for the record")
    parser.add_argument("--require", action="append", default=[],
                        help="check: report that must be fresh, else exit non-zero")
    args = parser.parse_args()

    reports = args.reports.resolve()
    board = args.board.resolve()
    if not board.is_file():
        print(f"No such board: {board}", file=sys.stderr)
        return 2

    if args.action == "stamp":
        if not args.report:
            print("stamp needs at least one --report", file=sys.stderr)
            return 2
        provenance = load_provenance(reports)
        stamped_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        refusals = []
        for name in args.report:
            if not (reports / name).is_file():
                print(f"No such report: {reports / name}", file=sys.stderr)
                return 2
            reason = refuse_stale_stamp(reports / name, board)
            if reason:
                refusals.append(reason)
        if refusals:
            print("Refusing to stamp:\n  " + "\n  ".join(refusals), file=sys.stderr)
            return 2
        hashes = source_hashes(board)
        for name in args.report:
            provenance[name] = {
                **hashes,
                "report_sha256": sha256(reports / name),
                "board": board.name,
                "generated_utc": stamped_at,
                "generator": args.generator,
            }
        save_provenance(reports, provenance)
        print(f"stamped {len(args.report)} report(s) against {board.name}")
        return 0

    verdicts = classify(reports, board)
    if args.action == "check":
        for name, verdict in verdicts.items():
            print(f"{verdict:8} {name}")
        stale = [n for n, v in verdicts.items() if v != "fresh"]
        for name in args.require:
            if verdicts.get(name, "missing") != "fresh":
                print(f"\nFAIL: required report not fresh: {name} "
                      f"({verdicts.get(name, 'missing')})", file=sys.stderr)
                return 1
        print(f"\n{len(verdicts) - len(stale)} fresh, {len(stale)} not fresh")
        return 0

    # dispose
    # Only reports that were stamped and no longer match are disposed. An
    # unstamped report is not necessarily stale evidence: narrative documents,
    # inspection records, and anything predating this system live here too, and
    # some are inputs the packager requires. Unknown gets reported, never moved.
    stale = [name for name, verdict in verdicts.items() if verdict == "stale"]
    unknown = [name for name, verdict in verdicts.items() if verdict == "unknown"]
    if unknown:
        print("not stamped, left in place (stamp them or treat as narrative):")
        for name in unknown:
            print(f"   {name}")
    if not stale:
        print("nothing to dispose: no stamped report describes a superseded board")
        return 0
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    destination = reports / "superseded" / stamp
    destination.mkdir(parents=True, exist_ok=True)
    provenance = load_provenance(reports)
    for name in stale:
        shutil.move(str(reports / name), str(destination / name))
        provenance.pop(name, None)
    save_provenance(reports, provenance)
    (destination / "WHY_SUPERSEDED.md").write_text(
        f"""# Superseded reports, disposed {stamp}

These reports describe a board state that no longer exists. They were moved out
of the project reports directory so they cannot be read as current evidence.

Current board at disposal time: `{board.name}`
SHA-256: `{source_hashes(board)['board_sha256']}`

Disposed: {', '.join(sorted(stale))}

Point-in-time observations only. Verify against the board or the code before
citing anything here.
""",
        encoding="utf-8",
    )
    print(f"disposed {len(stale)} report(s) to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
