"""KiCad inputs used by revision-scoped reviews."""
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

import kicad_canon
import kicad_sexp
from board_space import STOCK_MODEL_INSTALLS
from kicad_sexp import parse


MODEL_ENV_VARS = ("KICAD11_3DMODEL_DIR", "KICAD10_3DMODEL_DIR")


def _stock_model_roots(variable: str) -> list[Path]:
    ordered_vars = (variable, *(name for name in MODEL_ENV_VARS if name != variable))
    configured = [Path(value) for name in ordered_vars if (value := os.environ.get(name))]
    nightly = Path("/usr/share/kicad-nightly/3dmodels")
    stock = [nightly, *STOCK_MODEL_INSTALLS] if variable == MODEL_ENV_VARS[0] else [*STOCK_MODEL_INSTALLS, nightly]
    return [*configured, *stock]


def resolve_model_path(
    reference: str,
    board_dir,
    root,
    *,
    project_model_dirs=None,
    allowed_suffixes=(".step", ".stp", ".wrl"),
    require_exists: bool = True,
):
    """Resolve a KiCad 3D model path (${KIPRJMOD}, ${KICAD11_3DMODEL_DIR}, ${KICAD10_3DMODEL_DIR}) safely."""
    board_dir = Path(board_dir).resolve()
    root = Path(root).resolve()
    variable = next((name for name in MODEL_ENV_VARS if reference.startswith(f"${{{name}}}/")), None)
    if variable:
        relative = reference.split("/", 1)[1]
        if "${" in relative or PureWindowsPath(relative).anchor or PurePosixPath(relative).is_absolute():
            raise ValueError(f"Unsupported saved model path: {reference}")
        for base in _stock_model_roots(variable):
            base_resolved = base.resolve()
            path = (base_resolved / relative).resolve()
            if not path.is_relative_to(base_resolved):
                raise ValueError(f"Stock model is outside KiCad's model directories: {reference}")
            if path.exists():
                if not path.is_file():
                    raise ValueError(f"Model is not a regular file: {reference}")
                if allowed_suffixes and path.suffix.lower() not in allowed_suffixes:
                    raise ValueError(f"Unsupported model file type: {reference}")
                return path, True
        if require_exists:
            raise ValueError("Stock model unavailable")
        return None, True
    if not reference.startswith("${KIPRJMOD}/") and "${" in reference:
        raise ValueError(f"Unsupported saved model path: {reference}")
    relative = reference.removeprefix("${KIPRJMOD}/")
    if "${" in relative or ":" in relative or PureWindowsPath(relative).anchor or PurePosixPath(relative).is_absolute():
        raise ValueError(f"Unsupported saved model path: {reference}")
    path = (board_dir / relative).resolve()
    allowed_roots = [Path(d).resolve() for d in project_model_dirs] if project_model_dirs is not None else [root]
    if not any(path.is_relative_to(base) for base in allowed_roots):
        raise ValueError(f"Model path leaves allowed directories: {reference}")
    if path.exists() and not path.is_file():
        raise ValueError(f"Model is not a regular file: {reference}")
    if allowed_suffixes and path.suffix.lower() not in allowed_suffixes:
        raise ValueError(f"Unsupported model file type: {reference}")
    if require_exists and not path.is_file():
        return path, False
    return (path if path.is_file() else None) if not require_exists else path, False


def model_path(reference, board_dir, root):
    return resolve_model_path(reference, board_dir, root, allowed_suffixes=None, require_exists=True)


def model_inputs(text, board_dir, root, *, freeze=None, git_read=None):
    """Hash every model reference. For rendering, point the private PCB at those exact frozen bytes."""
    root = Path(root).resolve()
    spans = []
    parse(text, model_spans=spans)
    models, frozen = {}, {}
    for ref in dict.fromkeys(ref for _, _, ref in spans):
        try:
            path, stock = model_path(ref, board_dir, root)
            suffix = path.suffix.lower()
            if suffix not in (".step", ".stp", ".wrl"):
                raise ValueError("Unsupported model format")
            data = git_read(path.relative_to(root).as_posix()) if git_read and not stock else path.read_bytes()
            if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
                oid = re.search(rb"(?m)^oid sha256:([0-9a-f]{64})\r?$", data)
                if git_read and not stock and oid:
                    models[ref] = oid[1].decode("ascii")
                    continue
                raise ValueError("Model file needs Git LFS content")
            if not data or (suffix == ".wrl" and re.search(rb"\b(?:url|Inline|EXTERNPROTO)\b", data)):
                raise ValueError("Model is empty or needs external files")
            fingerprint = hashlib.sha256(data).hexdigest()
            if freeze is not None:
                target = freeze / (fingerprint + suffix)
                target.write_bytes(data)
                frozen[ref] = json.dumps(target.as_posix(), ensure_ascii=False)
            models[ref] = fingerprint
        except (OSError, ValueError):
            models[ref] = None
    if frozen:
        parts, end = [], 0
        for start, stop, ref in spans:
            parts.extend((text[end:start], frozen.get(ref, text[start:stop])))
            end = stop
        text = "".join([*parts, text[end:]])
    return models, text


def routing_project(data):
    """Project constraints, class assignments and routing geometry, independent of display preferences."""
    if not isinstance(data, dict) or not isinstance(data.get("board", {}), dict):
        raise ValueError("Invalid KiCad project board settings")
    design = data.get("board", {}).get("design_settings", {})
    if not isinstance(design, dict) or not isinstance(design.get("defaults", {}), dict):
        raise ValueError("Invalid KiCad design settings")
    design = dict(design)
    defaults = design.pop("defaults", {})
    design["defaults"] = {k: v for k, v in defaults.items() if k in ("pads", "zones") or k.startswith("copper_")}
    nets = data.get("net_settings", {})
    if not isinstance(nets, dict) or not isinstance(nets.get("classes", []), list) or not all(
            isinstance(group, dict) for group in nets.get("classes", [])):
        raise ValueError("Invalid KiCad net class settings")
    nets = dict(nets)
    nets.pop("net_colors", None)
    if "classes" in nets:
        style = {"pcb_color", "schematic_color", "line_style", "wire_width", "bus_width"}
        nets["classes"] = [{k: v for k, v in group.items() if k not in style} for group in nets["classes"]]
    return {"design_settings": design, "net_settings": nets,
            **{key: data.get(key) for key in ("component_class_settings", "tuning_profiles", "text_variables")}}


def _strip_ids(item: list) -> list:
    return [p for p in item if not (isinstance(p, list) and p and p[0] in ("uuid", "tstamp"))]


def models_view(text: str) -> str:
    """Hash footprint 3D model references on the board, ignoring placement and copper."""
    rows = []
    board = kicad_canon.canonicalize_guard_node(kicad_sexp.normalize_angles(kicad_sexp.parse(text)), {})
    for fp in kicad_sexp.children(board, "footprint"):
        ref = kicad_sexp.prop(fp, "Reference") or ""
        fp_id = fp[1] if len(fp) > 1 else ""
        models = [_strip_ids(m) for m in kicad_sexp.children(fp, "model")]
        rows.append([ref, fp_id, models])
    return hashlib.sha256(json.dumps(sorted(rows, key=json.dumps), ensure_ascii=False).encode("utf-8")).hexdigest()


def footprints_view(text: str) -> str:
    """Hash footprint definitions as saved on the board, ignoring instance placement and nets."""
    instance_fields = {"at", "transform", "layer", "uuid", "tstamp", "tedit", "path", "sheetname", "sheetfile"}
    instance_properties = {"Reference", "Value", "Sheetname", "Sheetfile"}
    rows = []
    board = kicad_canon.canonicalize_guard_node(kicad_sexp.normalize_angles(parse(text)), {})
    for fp in kicad_sexp.children(board, "footprint"):
        row = [*fp[:2], kicad_sexp.prop(fp, "Reference") or ""]
        for item in fp[2:]:
            if isinstance(item, list) and item:
                tag = item[0]
                if tag in instance_fields or (tag == "property" and len(item) > 1 and item[1] in instance_properties):
                    continue
                if tag == "pad":
                    item = [part for part in _strip_ids(item)
                            if not (isinstance(part, list) and part and part[0] == "net")]
                elif tag.startswith("fp_") or tag == "property":
                    item = _strip_ids(item)
            row.append(item)
        rows.append(row)
    return hashlib.sha256(json.dumps(sorted(rows, key=json.dumps), ensure_ascii=False).encode("utf-8")).hexdigest()
