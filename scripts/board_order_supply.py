#!/usr/bin/env python3
"""Quote-bound final supply gate for the Order card (`board/reports/order/supply.json`)."""
from __future__ import annotations

import datetime
import pathlib

from kicad_sexp import child, prop

VALID_SCOPES = ("smt_only", "smt_and_tht", "custom")


def _order_needed_parts(project, scope: str, factory_refs: list[str] | None) -> tuple[dict, list[str], list[str]]:
    """Derive factory parts from the saved board for the selected quote assembly scope."""
    needed: dict[str, dict] = {}
    unnamed: list[str] = []
    findings: list[str] = []
    ref_filter = set(factory_refs or ()) if scope == "custom" else None
    if scope == "custom":
        missing_refs = sorted(ref_filter - set(project.fps))
        if missing_refs:
            findings.append(f"custom assembly_scope names footprint(s) not on the board: {', '.join(missing_refs)}")
    for ref, fp in sorted(project.fps.items()):
        attr = child(fp, "attr") or []
        if any(flag in attr for flag in ("exclude_from_bom", "dnp")):
            continue
        if scope == "smt_only" and "smd" not in attr:
            continue
        if scope == "custom" and ref not in ref_filter:
            continue
        part = (prop(fp, "Supplier Part") or "").strip()
        if not part:
            unnamed.append(ref)
            continue
        entry = needed.setdefault(part, {"refs": [], "mpn": (prop(fp, ("Manufacturer Part", "MPN")) or "").strip()})
        entry["refs"].append(ref)
    return needed, unnamed, findings


def order_supply_receipt(root, now=None) -> dict:
    """Verify final supply against the selected quote's exact order_quantity and assembly_scope."""
    import board_graph_actions as actions

    now = now or datetime.datetime.now(datetime.timezone.utc)
    root = pathlib.Path(root)
    supply_rel = f"{actions.REPORTS}/order/supply.json"
    if not (root / actions.BOARD).is_file():
        return actions.result(actions.not_there_yet(root, actions.BOARD), {"supply": supply_rel})
    project = actions.Project(root)
    path = root / supply_rel
    detail: dict = {
        "supply": supply_rel,
        "oldest_allowed_days": actions.LISTING_AGE_DAYS,
        "scope": "Final order supply check bound to the selected quote's order_quantity and assembly_scope.",
    }
    if not path.is_file():
        if project.no_parts:
            detail["notes"] = [actions.NO_PARTS + f": no factory parts to order, so {supply_rel} is not needed"]
            return actions.result([], detail)
        return actions.result([f"{supply_rel} is not there: record final quote-bound supply (quote_ref, order_quantity, assembly_scope, factory_parts)"], detail)
    try:
        data = actions.read_json(path)
    except ValueError as error:
        return actions.result([f"{supply_rel} cannot be read: {error}"], detail)
    if not isinstance(data, dict):
        return actions.result([f"{supply_rel} is not a JSON object"], detail)

    findings: list[str] = []
    quote_ref = data.get("quote_ref")
    if not isinstance(quote_ref, str) or not quote_ref.strip():
        findings.append("quote_ref is missing: name the selected quote this order supply check binds to")
    order_qty = data.get("order_quantity")
    if not isinstance(order_qty, int) or isinstance(order_qty, bool) or order_qty < 1:
        findings.append("order_quantity is missing or not a whole number of boards >= 1")
    scope = data.get("assembly_scope")
    if scope not in VALID_SCOPES:
        findings.append(f"assembly_scope must be one of {', '.join(VALID_SCOPES)} (got {scope!r})")
    factory_refs = data.get("factory_refs")
    if scope == "custom" and (not isinstance(factory_refs, list) or not factory_refs or not all(isinstance(r, str) and r.strip() for r in factory_refs)):
        findings.append("custom assembly_scope requires a non-empty factory_refs list")
    if findings:
        return actions.result(findings, detail)

    needed, unnamed, scope_findings = _order_needed_parts(project, scope, factory_refs)
    findings.extend(scope_findings)
    findings.extend(f"{ref}: a quoted factory part with no Supplier Part, so no listing can name it" for ref in unnamed)
    listings_view = {"planning_quantity": order_qty, "factory_parts": data.get("factory_parts")}
    found, notes = actions.supply_findings(needed, listings_view, now)
    detail.update(
        quote_ref=quote_ref.strip(),
        order_quantity=order_qty,
        assembly_scope=scope,
        factory_parts=len(needed),
        factory_placements=sum(len(w["refs"]) for w in needed.values()),
        notes=notes,
    )
    return actions.result(findings + found, detail)
