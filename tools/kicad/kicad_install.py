"""Where KiCad 10 is installed on this Linux VM.

Every repository script that needs a KiCad executable, library, or template
takes the path from here, respecting KICAD_* environment overrides.
"""

from __future__ import annotations

import os
import pathlib
import shutil

KICAD_CONFIG_VERSION = os.environ.get("KICAD_CONFIG_VERSION") or "10.0"

KICAD_CLI = pathlib.Path(os.environ.get("KICAD_CLI") or shutil.which("kicad-cli") or "/usr/bin/kicad-cli")
KICAD_PCBNEW = pathlib.Path(os.environ.get("KICAD_PCBNEW") or shutil.which("pcbnew") or "/usr/bin/pcbnew")
_DEFAULT_PYTHON = "/usr/bin/python3" if pathlib.Path("/usr/bin/python3").is_file() else (shutil.which("python3") or "/usr/bin/python3")
KICAD_PYTHON = pathlib.Path(os.environ.get("KICAD_PYTHON") or _DEFAULT_PYTHON)
KICAD_SHARE = pathlib.Path(os.environ.get("KICAD_SHARE") or "/usr/share/kicad")

KICAD_TEMPLATES = KICAD_SHARE / "template"
KICAD_STOCK_FOOTPRINTS = KICAD_SHARE / "footprints"


def headless_ipc_enabled() -> bool:
    """Whether KiCad 11+ headless IPC (`kicad-cli api-server`) is enabled via environment."""
    return os.environ.get("BOARD_GRAPH_HEADLESS_IPC", "").strip().lower() in ("1", "true", "yes")
