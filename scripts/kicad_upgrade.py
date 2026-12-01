#!/usr/bin/env python3
"""Atomic file writes and native KiCad CLI upgrade helpers for offline board/library writers."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
TOOLS_KICAD = HERE.parent / "tools" / "kicad"
for _p in (str(HERE), str(TOOLS_KICAD)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    """Write `data` to `path` via a same-directory temp file and atomic replace."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    staged = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, target)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def atomic_write_text(path: pathlib.Path, text: str, *, encoding: str = "utf-8") -> None:
    """Write UTF-8 text to `path` via a same-directory temp file and atomic replace."""
    atomic_write_bytes(path, text.encode(encoding))


def cli_available() -> bool:
    """True when the configured KiCad CLI executable and standard library tables exist on this machine."""
    try:
        import kicad_install

        cli = getattr(kicad_install, "KICAD_CLI", None)
        tpl = getattr(kicad_install, "KICAD_TEMPLATES", None)
        return (
            isinstance(cli, pathlib.Path) and cli.is_file()
            and isinstance(tpl, pathlib.Path)
            and (tpl / "sym-lib-table").is_file()
            and (tpl / "fp-lib-table").is_file()
        )
    except Exception:
        return False


def _run_upgrade(args: list[str], label: str) -> bool:
    if not cli_available():
        return False
    from invoke_kicad_cli import run_kicad_cli

    done = run_kicad_cli(args, capture_output=True)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise RuntimeError(f"kicad-cli {label} failed (exit {done.returncode}): {detail}".rstrip())
    return True


def upgrade_pcb(pcb_path: pathlib.Path) -> bool:
    """Upgrade a `.kicad_pcb` file in place to the installed KiCad version's native format."""
    path = pathlib.Path(pcb_path).resolve()
    if not path.is_file():
        raise ValueError(f"PCB file does not exist: {path}")
    return _run_upgrade(["pcb", "upgrade", "--force", str(path)], "pcb upgrade")


def upgrade_footprint_library(pretty_dir: pathlib.Path) -> bool:
    """Upgrade a `.pretty` footprint library directory in place to native KiCad format."""
    path = pathlib.Path(pretty_dir).resolve()
    if not path.is_dir() or path.suffix != ".pretty":
        raise ValueError(f"Footprint upgrade requires a .pretty directory: {path}")
    return _run_upgrade(["fp", "upgrade", "--force", str(path)], "fp upgrade")


def upgrade_symbol_library(sym_path: pathlib.Path) -> bool:
    """Upgrade a `.kicad_sym` symbol library file in place to native KiCad format."""
    path = pathlib.Path(sym_path).resolve()
    if not path.is_file():
        raise ValueError(f"Symbol library does not exist: {path}")
    return _run_upgrade(["sym", "upgrade", "--force", str(path)], "sym upgrade")
