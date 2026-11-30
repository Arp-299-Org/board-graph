#!/usr/bin/env python3
"""Linux KiCad 10 preflight, script-mode registry enforcement, and guarded script runner."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import tool_paths  # noqa: E402

TOOL_ROOT = tool_paths.TOOL_ROOT
sys.path.insert(0, str(TOOL_ROOT / "tools" / "kicad"))
import kicad_install  # noqa: E402

MIN_KICAD = (10, 0, 8)
EXPECTED_IPC_PACKAGES = ("0.7.1", "5.29.6", "0.9.0")
PRERELEASE_RE = re.compile(r"(?:^|[._-])(rc|alpha|beta|dev|pre)(?:\d*|[._+-]|$)", re.IGNORECASE)
VERSION_RE = re.compile(r"^(\d+\.\d+\.\d+)(?:[+-].*)?$")


class PreflightError(RuntimeError):
    """Raised when KiCad environment or project preflight fails with a machine status."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def _project_root(repo_root: pathlib.Path | None = None) -> pathlib.Path:
    if repo_root is not None:
        return pathlib.Path(repo_root).resolve()
    env_proj = os.environ.get(tool_paths.ENV)
    if env_proj:
        return pathlib.Path(env_proj).resolve()
    return tool_paths.project_root().resolve()


def resolve_project_identity(
    repo_root: pathlib.Path,
    requested: str,
    *,
    schematic_only: bool = False,
    allow_historical_v2: bool = False,
) -> dict:
    """Resolve and validate project directory, .kicad_pro, .kicad_pcb, and .kicad_sch."""
    raw = pathlib.Path(requested)
    candidate = raw if raw.is_absolute() else (repo_root / raw)
    if not candidate.exists():
        raise PreflightError("project_missing", f"Project does not exist: {candidate}")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(repo_root.resolve())
    except ValueError:
        raise PreflightError("project_outside_repository", f"Refusing a project outside the repository: {resolved}") from None

    if resolved.is_dir():
        project_dir = resolved
        pro_files = sorted(project_dir.glob("*.kicad_pro"))
        if len(pro_files) != 1:
            raise PreflightError(
                "project_ambiguous",
                f"Expected exactly one .kicad_pro under '{project_dir}'; found {len(pro_files)}.",
            )
        project_file = pro_files[0]
    elif resolved.suffix == ".kicad_pro":
        project_file = resolved
        project_dir = resolved.parent
    else:
        raise PreflightError("project_invalid", f"Project must be a directory or .kicad_pro file: {resolved}")

    rel_project = project_dir.relative_to(repo_root.resolve()).as_posix()
    if rel_project == "v2-kicad" and not allow_historical_v2:
        raise PreflightError(
            "historical_project_blocked",
            "v2-kicad is historical/reference. Use board, or pass --allow-historical-v2 explicitly.",
        )

    base = project_file.stem
    board_file = project_dir / f"{base}.kicad_pcb"
    schematic_file = project_dir / f"{base}.kicad_sch"
    required = [schematic_file] if schematic_only else [schematic_file, board_file]
    for path in required:
        if not path.is_file():
            raise PreflightError("source_missing", f"Required KiCad source is missing: {path}")
    return {
        "directory": project_dir,
        "project_file": project_file,
        "board_file": board_file,
        "schematic_file": schematic_file,
        "base_name": base,
        "relative_project": rel_project,
    }


def resolve_script(
    repo_root: pathlib.Path,
    tool_root: pathlib.Path,
    script: str,
    mode: str,
) -> pathlib.Path:
    """Resolve `script` and verify it is allowlisted for `mode` in kicad-script-modes."""
    raw = pathlib.Path(script)
    if raw.is_absolute():
        candidate = raw
    elif repo_root.resolve() != tool_root.resolve() and (repo_root / raw).is_file():
        candidate = repo_root / raw
    else:
        candidate = tool_root / raw
    if not candidate.is_file():
        raise PreflightError("script_missing", f"KiCad script does not exist: {candidate}")
    script_path = candidate.resolve()
    if script_path.suffix != ".py":
        raise PreflightError("script_invalid", f"The guarded runner accepts Python scripts only: {script_path}")

    registries: list[tuple[pathlib.Path, str]] = []
    for base, fname in (
        (tool_root.resolve(), "kicad-script-modes.json"),
        (repo_root.resolve(), "kicad-script-modes.project.json"),
    ):
        reg_path = base / "scripts" / fname
        try:
            rel = script_path.relative_to(base).as_posix()
        except ValueError:
            continue
        if reg_path.is_file():
            registries.append((reg_path, rel))

    if not registries:
        raise PreflightError("script_outside_repository", f"Refusing to run a script outside the repository: {script_path}")

    found_modes: list[str] | None = None
    for reg_path, rel in registries:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        if data.get("schema_version") != 1:
            raise PreflightError("registry_invalid", f"Unsupported script-mode registry schema in {reg_path}")
        modes = (data.get("scripts") or {}).get(rel)
        if modes is not None:
            if found_modes is not None:
                raise PreflightError("registry_duplicate", f"KiCad script is named in both registries: {rel}")
            found_modes = list(modes)

    if found_modes is None:
        raise PreflightError("script_unreviewed", f"KiCad script is not reviewed in script-mode registries: {script}")
    if mode not in found_modes:
        raise PreflightError("mode_forbidden", f"'{script_path}' allows mode(s) {', '.join(found_modes)}, not {mode}.")
    return script_path


def _parse_kicad_version(raw: str) -> tuple[tuple[int, int, int], str]:
    match = VERSION_RE.match(raw)
    if not match or PRERELEASE_RE.search(raw):
        raise PreflightError(
            "offline_version_unreadable",
            f"Expected a stable pcbnew release (X.Y.Z); got '{raw}'.",
        )
    base_str = match.group(1)
    ver = tuple(int(part) for part in base_str.split("."))
    if kicad_install.headless_ipc_enabled():
        if ver < MIN_KICAD:
            min_text = ".".join(map(str, MIN_KICAD))
            raise PreflightError("kicad_outdated", f"KiCad {base_str} is older than minimum {min_text}.")
        return ver, base_str
    if ver[:2] != MIN_KICAD[:2]:
        raise PreflightError(
            "kicad_series_mismatch",
            f"KiCad {base_str} is not a {MIN_KICAD[0]}.{MIN_KICAD[1]} release.",
        )
    if ver < MIN_KICAD:
        min_text = ".".join(map(str, MIN_KICAD))
        raise PreflightError("kicad_outdated", f"KiCad {base_str} is older than minimum {min_text}.")
    return ver, base_str


def ipc_python_path(tool_root: pathlib.Path = TOOL_ROOT, repo_root: pathlib.Path | None = None) -> pathlib.Path:
    """Return configured KICAD_IPC_PYTHON or `.venv-kicad-ipc/bin/python`."""
    env_py = os.environ.get("KICAD_IPC_PYTHON")
    if env_py:
        return pathlib.Path(env_py)
    tool_venv = tool_root / ".venv-kicad-ipc" / "bin" / "python"
    if tool_venv.is_file() or repo_root is None:
        return tool_venv
    return repo_root / ".venv-kicad-ipc" / "bin" / "python"


def ensure_ipc_venv(tool_root: pathlib.Path = TOOL_ROOT) -> pathlib.Path:
    """Create `.venv-kicad-ipc` and install pinned IPC requirements when absent."""
    venv_dir = tool_root / ".venv-kicad-ipc"
    py_bin = venv_dir / "bin" / "python"
    if py_bin.is_file():
        return py_bin
    base_py = str(kicad_install.KICAD_PYTHON)
    subprocess.run([base_py, "-m", "venv", str(venv_dir)], check=True)
    req = tool_root / "scripts" / "kicad-ipc-requirements.txt"
    subprocess.run([str(py_bin), "-m", "pip", "install", "--quiet", "-r", str(req)], check=True)
    return py_bin


def _verify_live_project_path(kv: dict[str, str], identity: dict) -> pathlib.Path:
    """Confirm the live KiCad editor's project_path matches the target project (verify_live_project)."""
    raw_project = kv.get("project_path", "").strip()
    if not raw_project:
        raise PreflightError("wrong_live_project", f"Expected project_path={identity['project_file']}, got empty")
    live_proj = pathlib.Path(raw_project).resolve()
    if live_proj not in (identity["project_file"].resolve(), identity["directory"].resolve()):
        raise PreflightError("wrong_live_project", f"Expected {identity['project_file']}, got {live_proj}")
    return live_proj


def _check_live_ipc(
    live_py: pathlib.Path,
    py_ver: str,
    offline_base: str,
    identity: dict,
) -> tuple[str, list[str]]:
    if not live_py.is_file():
        raise PreflightError("live_environment_missing", f"KiCad IPC Python missing at {live_py}")
    probe = subprocess.run(
        [
            str(live_py),
            "-c",
            "import importlib.metadata as m,sys; "
            "print('|'.join([f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}', "
            "m.version('kicad-python'), m.version('protobuf'), m.version('pynng')]))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        raise PreflightError("live_environment_invalid", f"IPC env failed import probe: {(probe.stdout + probe.stderr).strip()}")
    parts = probe.stdout.strip().split("|")
    expected = [py_ver, *EXPECTED_IPC_PACKAGES]
    if not kicad_install.headless_ipc_enabled() and parts != expected:
        raise PreflightError("live_version_mismatch", f"Expected '{'|'.join(expected)}', got '{probe.stdout.strip()}'.")

    status_script = HERE / "kicad_ipc_status.py"
    ipc_run = subprocess.run([str(live_py), str(status_script)], capture_output=True, text=True, check=False)
    lines = [line.strip() for line in ipc_run.stdout.splitlines() if line.strip()]
    if ipc_run.returncode != 0 or "status=ready" not in lines:
        raise PreflightError("ipc_not_ready", f"KiCad IPC is not ready: {' '.join(lines)}")
    kv = dict(line.split("=", 1) for line in lines if "=" in line)
    _, live_base = _parse_kicad_version(kv.get("kicad_version", ""))
    if live_base != offline_base:
        raise PreflightError("live_kicad_version_mismatch", f"Running KiCad {live_base} != installed {offline_base}")
    if kv.get("board_filename") != identity["board_file"].name:
        raise PreflightError("wrong_live_board", f"Expected {identity['board_file'].name}, got {kv.get('board_filename')}")
    _verify_live_project_path(kv, identity)
    return "|".join(parts), lines


def preflight(
    project: str,
    mode: str,
    *,
    repo_root: pathlib.Path | None = None,
    tool_root: pathlib.Path = TOOL_ROOT,
    schematic_only: bool = False,
    allow_historical_v2: bool = False,
) -> dict:
    """Validate KiCad installation, project files, and (for Live) open IPC editor."""
    if schematic_only and mode != "Offline":
        raise PreflightError("invalid_mode", "Schematic-only preflight requires Offline mode.")
    resolved_repo = _project_root(repo_root)
    identity = resolve_project_identity(
        resolved_repo,
        project,
        schematic_only=schematic_only,
        allow_historical_v2=allow_historical_v2,
    )
    kicad_py = pathlib.Path(os.environ.get("KICAD_PYTHON") or kicad_install.KICAD_PYTHON)
    if not kicad_py.is_file():
        raise PreflightError("offline_python_missing", f"KiCad Python not found at '{kicad_py}'.")
    if kicad_install.headless_ipc_enabled():
        cli_probe = subprocess.run([str(kicad_install.KICAD_CLI), "--version"], capture_output=True, text=True, check=False)
        if cli_probe.returncode != 0:
            raise PreflightError("offline_python_invalid", f"kicad-cli --version failed: {(cli_probe.stdout + cli_probe.stderr).strip()}")
        raw_ver = cli_probe.stdout.strip()
        _, offline_base = _parse_kicad_version(raw_ver)
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        parts = [py_ver, raw_ver]
    else:
        probe = subprocess.run(
            [
                str(kicad_py),
                "-c",
                "import pcbnew,sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}|{pcbnew.GetBuildVersion()}')",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            raise PreflightError("offline_python_invalid", f"KiCad Python could not import pcbnew: {(probe.stdout + probe.stderr).strip()}")
        parts = probe.stdout.strip().split("|")
        if len(parts) != 2:
            raise PreflightError("offline_version_unreadable", f"Unexpected probe output: {probe.stdout.strip()}")
        _, offline_base = _parse_kicad_version(parts[1])
    info = {
        "status": "ready",
        "mode": mode,
        "project": str(identity["project_file"]),
        "board": str(identity["board_file"]),
        "schematic": str(identity["schematic_file"]),
        "offline_python": str(kicad_py),
        "offline_identity": f"python-{parts[0]} pcbnew-{parts[1]}",
    }
    if mode == "Live":
        live_py = ipc_python_path(tool_root, resolved_repo)
        live_id, ipc_lines = _check_live_ipc(live_py, parts[0], offline_base, identity)
        info["live_python"] = str(live_py)
        info["live_identity"] = live_id
        info["ipc_lines"] = ipc_lines
    return info


def run_script(
    mode: str,
    project: str,
    script: str,
    script_args: list[str],
    *,
    timeout: int = 180,
    repo_root: pathlib.Path | None = None,
    tool_root: pathlib.Path = TOOL_ROOT,
    allow_historical_v2: bool = False,
) -> int:
    """Preflight and execute an allowlisted KiCad Python script."""
    resolved_repo = _project_root(repo_root)
    script_path = resolve_script(resolved_repo, tool_root, script, mode)
    info = preflight(
        project,
        mode,
        repo_root=resolved_repo,
        tool_root=tool_root,
        allow_historical_v2=allow_historical_v2,
    )
    python_bin = info["live_python"] if mode == "Live" else info["offline_python"]
    print(f"runner_mode={mode}")
    print(f"runner_python={python_bin}")
    print(f"runner_script={script_path}")
    try:
        done = subprocess.run([python_bin, str(script_path), *script_args], timeout=timeout or None, check=False)
        return done.returncode
    except subprocess.TimeoutExpired:
        print(f"ERROR: kicad_runner timed out after {timeout}s running {script_path}", file=sys.stderr)
        return 124


def _normalize_argv(raw: list[str]) -> list[str]:
    """Map legacy `-Mode`/`-Project`/`-Script`/`-TimeoutSeconds` flags to POSIX `--...` flags."""
    mapping = {
        "-Mode": "--mode",
        "-Project": "--project",
        "-Script": "--script",
        "-TimeoutSeconds": "--timeout",
        "-SchematicOnly": "--schematic-only",
        "-AllowHistoricalV2": "--allow-historical-v2",
    }
    out: list[str] = []
    i = 0
    while i < len(raw):
        tok = raw[i]
        if tok == "--":
            out.extend(raw[i:])
            break
        if tok == "-ScriptArgs":
            i += 1
            while i < len(raw) and raw[i] != "--" and raw[i] not in mapping and raw[i] not in (
                "--mode", "--project", "--script", "--timeout", "--schematic-only", "--allow-historical-v2", "--arg"
            ):
                out.extend(["--arg", raw[i]])
                i += 1
            continue
        out.append(mapping.get(tok, tok))
        i += 1
    return out


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    normalized = _normalize_argv(raw)
    parser = argparse.ArgumentParser(description="Linux KiCad 10 preflight and guarded script runner.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("preflight", "run"):
        p = sub.add_parser(name)
        p.add_argument("--mode", required=True, choices=("Offline", "Live"))
        p.add_argument("--project", required=True)
        p.add_argument("--allow-historical-v2", action="store_true")
        if name == "preflight":
            p.add_argument("--schematic-only", action="store_true")
        else:
            p.add_argument("--script", required=True)
            p.add_argument("--timeout", type=int, default=180)
            p.add_argument("--arg", dest="script_args", action="append", default=[])
            p.add_argument("rest", nargs=argparse.REMAINDER)

    args = parser.parse_args(normalized)
    try:
        if args.command == "preflight":
            info = preflight(
                args.project,
                args.mode,
                schematic_only=args.schematic_only,
                allow_historical_v2=args.allow_historical_v2,
            )
            for key in ("project", "board", "schematic", "offline_python", "offline_identity", "live_python", "mode", "status"):
                if key in info:
                    print(f"{key}={info[key]}")
            return 0
        rest = list(args.rest)
        if rest and rest[0] == "--":
            rest = rest[1:]
        return run_script(
            args.mode,
            args.project,
            args.script,
            [*args.script_args, *rest],
            timeout=args.timeout,
            allow_historical_v2=args.allow_historical_v2,
        )
    except PreflightError as exc:
        print(f"status={exc.status}")
        print(f"error={exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
