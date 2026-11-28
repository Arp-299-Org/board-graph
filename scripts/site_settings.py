#!/usr/bin/env python3
"""Project site settings for self-contained Linux VMs (`tools/board_graph_site.json` or `BOARD_GRAPH_SITE`)."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess

import tool_paths

if __name__ == "__main__":
    tool_paths.take_argument()

ROOT = tool_paths.project_root()
DEFAULT = "tools/board_graph_site.json"
ENV = "BOARD_GRAPH_SITE"

TOP = ("state_database",)
ONE_MACHINE_PAGE = "http://127.0.0.1:8000"
ONE_MACHINE = {
    "steps": "~/.cache/board-graph/steps",
    "editor_lock": "~/.cache/board-graph/steps/EDITOR_BUSY.d",
    "worktree_prefix": "~/board-graph-",
    "cache": "~/.cache/board-graph",
    "disposable_copies": "/tmp/board-graph-copy-",
}


def env_name(name, environ=None):
    """Return `name` when set to a non-empty value in `environ`, else None."""
    environ = os.environ if environ is None else environ
    return name if environ.get(name) else None


def env(name, default=None, environ=None):
    """The value of `name` in `environ` when set, else `default`."""
    environ = os.environ if environ is None else environ
    which = env_name(name, environ)
    return environ[which] if which else default


def both_names(name, value):
    """Return `{name: value}` for child-process environments."""
    return {name: value}


class SiteError(ValueError):
    """Raised when site settings cannot be found, read, or validated."""


def _text(where, key, value):
    if not isinstance(value, str) or not value:
        raise SiteError(f"{where}: {key} must be text")
    return value


def validate(data, where="site settings"):
    """Validate single-machine Linux VM site settings and reject legacy `kicad_machine` configs."""
    if not isinstance(data, dict):
        raise SiteError(f"{where}: must be a JSON object")
    if "kicad_machine" in data:
        raise SiteError(f"{where}: kicad_machine (two-machine SSH mode) is no longer supported; remove kicad_machine")
    one_machine = data.get("one_machine", True)
    if not isinstance(one_machine, bool) or not one_machine:
        raise SiteError(f"{where}: one_machine must be true when set")
    for key in TOP:
        if key not in data:
            raise SiteError(f"{where}: missing required key {key}")
        _text(where, key, data[key])
    if pathlib.PurePosixPath(data["state_database"]).is_absolute():
        raise SiteError(f"{where}: state_database must be relative to the repository's main checkout")
    page = data.get("graph_page", {})
    if not isinstance(page, dict):
        raise SiteError(f"{where}: graph_page must be an object")
    if "address" in page:
        _text(where, "graph_page.address", page["address"])
    if "://" not in page.get("address", ONE_MACHINE_PAGE):
        raise SiteError(f"{where}: graph_page.address must be a URL, such as http://127.0.0.1:8000")
    return data


class Settings:
    """Loaded settings: values as attributes and `[key]` for raw JSON access."""

    def __init__(self, data, file, root=ROOT):
        self.data = data
        self.file = pathlib.Path(file)
        self.one_machine = True
        page = data.get("graph_page", {})
        self.checkout = main_checkout(root)
        self.steps = ONE_MACHINE["steps"]
        self.editor_lock = ONE_MACHINE["editor_lock"]
        self.worktree_prefix = ONE_MACHINE["worktree_prefix"]
        self.cache = ONE_MACHINE["cache"]
        self.disposable_copies = ONE_MACHINE["disposable_copies"]
        self.page_address = page.get("address", ONE_MACHINE_PAGE).rstrip("/")
        self.state_database = data["state_database"]
        self.tool_checkout = None

    def __getitem__(self, key):
        return self.data[key]

    def worktree(self, branch):
        """Return default worktree path for `branch`."""
        return f"{self.worktree_prefix}{branch.rsplit('/', 1)[-1]}"


def main_checkout(root=ROOT):
    """Return the repository's main checkout path (`.git` parent when inside a worktree)."""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return pathlib.Path(root).resolve().as_posix()
    common = pathlib.Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None
    if common is not None and common.name == ".git":
        return common.parent.as_posix()
    return pathlib.Path(root).resolve().as_posix()


def find(root=ROOT, environ=None):
    """Return site settings path from `BOARD_GRAPH_SITE` or `tools/board_graph_site.json`."""
    environ = os.environ if environ is None else environ
    path = pathlib.Path(environ.get(ENV) or DEFAULT).expanduser()
    return path if path.is_absolute() else pathlib.Path(root) / path


def load(root=ROOT, environ=None):
    """Find, read, and validate site settings."""
    file = find(root, environ)
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    except OSError as error:
        raise SiteError(f"site settings {file} cannot be read: {error}") from None
    except ValueError as error:
        raise SiteError(f"site settings {file} is not JSON: {error}") from None
    return Settings(validate(data, str(file)), file, root)


def main():
    try:
        settings = load()
    except SiteError as error:
        print(error, file=sys.stderr)
        return 1
    print(f"from {settings.file}")
    print(json.dumps(settings.data, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(main())
