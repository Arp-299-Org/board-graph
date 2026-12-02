#!/usr/bin/env python3
"""Minimal parts tool: DigiKey v4 + Mouser v1 + installed KiCad libraries. Zero fallbacks."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import urllib.parse
import urllib.request

REPO = pathlib.Path(__file__).resolve().parent
UA = {"User-Agent": "Mozilla/5.0 (compatible; simple-parts/1.0)"}


def _load_dotenv() -> None:
    env_file = REPO / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _http_json(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _digikey_token() -> str:
    cid, sec = os.environ.get("DIGIKEY_CLIENT_ID", ""), os.environ.get("DIGIKEY_CLIENT_SECRET", "")
    if not cid or not sec:
        raise RuntimeError("Missing DIGIKEY_CLIENT_ID or DIGIKEY_CLIENT_SECRET")
    body = urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "grant_type": "client_credentials"}).encode()
    return _http_json("https://api.digikey.com/v1/oauth2/token", data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})["access_token"]


def _dk_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-DIGIKEY-Client-Id": os.environ["DIGIKEY_CLIENT_ID"],
        "X-DIGIKEY-Locale-Site": os.environ.get("DIGIKEY_LOCALE_SITE", "US"),
        "X-DIGIKEY-Locale-Language": os.environ.get("DIGIKEY_LOCALE_LANGUAGE", "en"),
        "X-DIGIKEY-Locale-Currency": os.environ.get("DIGIKEY_LOCALE_CURRENCY", "USD"),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def parse_digikey_product(p: dict) -> dict:
    vars_ = p.get("ProductVariations") or []
    best = min(vars_, key=lambda v: (int(v.get("MinimumOrderQuantity") or 999999), "Reel" in str((v.get("PackageType") or {}).get("Name", "")))) if vars_ else {}
    pricing = best.get("StandardPricing") or []
    price = float(pricing[0].get("UnitPrice", 0.0)) if pricing else float(p.get("UnitPrice") or 0.0)
    params = {str(x.get("ParameterText") or ""): str(x.get("ValueText") or "") for x in (p.get("Parameters") or [])}
    return {
        "supplier": "DigiKey",
        "sku": str(best.get("DigiKeyProductNumber") or p.get("ManufacturerProductNumber") or ""),
        "mpn": str(p.get("ManufacturerProductNumber") or ""),
        "manufacturer": str((p.get("Manufacturer") or {}).get("Name") or ""),
        "stock": int(p.get("QuantityAvailable") or 0),
        "unit_price_usd": price,
        "mounting": params.get("Mounting Type", ""),
        "package": params.get("Package / Case", "") or params.get("Supplier Device Package", ""),
        "description": str((p.get("Description") or {}).get("ProductDescription") or ""),
        "datasheet_url": str(p.get("DatasheetUrl") or ""),
    }


def search_digikey(query: str, limit: int = 8) -> list[dict]:
    token = _digikey_token()
    body = json.dumps({"Keywords": query, "Limit": limit, "FilterOptionsRequest": {"MinimumQuantityAvailable": 1}}).encode()
    res = _http_json("https://api.digikey.com/products/v4/search/keyword", data=body, headers=_dk_headers(token))
    return [r for p in (res.get("Products") or []) if (r := parse_digikey_product(p))["stock"] > 0][:limit]


def lookup_digikey(sku: str) -> dict:
    token = _digikey_token()
    url = f"https://api.digikey.com/products/v4/search/{urllib.parse.quote(sku, safe='')}/productdetails"
    res = _http_json(url, headers=_dk_headers(token))
    return parse_digikey_product(res.get("Product") or res)


def parse_mouser_part(p: dict) -> dict:
    avail = re.search(r"([\d,]+)", str(p.get("Availability") or ""))
    stock = int(avail.group(1).replace(",", "")) if avail else 0
    breaks = p.get("PriceBreaks") or []
    price_m = re.search(r"([\d.]+)", str(breaks[0].get("Price") or "")) if breaks else None
    return {
        "supplier": "Mouser",
        "sku": str(p.get("MouserPartNumber") or ""),
        "mpn": str(p.get("ManufacturerPartNumber") or ""),
        "manufacturer": str(p.get("Manufacturer") or ""),
        "stock": stock,
        "unit_price_usd": float(price_m.group(1)) if price_m else 0.0,
        "mounting": "",
        "package": str(p.get("Category") or ""),
        "description": str(p.get("Description") or ""),
        "datasheet_url": str(p.get("DataSheetUrl") or ""),
    }


def search_mouser(query: str, limit: int = 8, *, by_part: bool = False) -> list[dict]:
    key = os.environ.get("MOUSER_API_KEY", "")
    if not key:
        raise RuntimeError("Missing MOUSER_API_KEY")
    if by_part:
        url = f"https://api.mouser.com/api/v1/search/partnumber?apiKey={urllib.parse.quote(key)}"
        body = json.dumps({"SearchByPartRequest": {"mouserPartNumber": query, "partSearchOptions": "Exact"}}).encode()
    else:
        url = f"https://api.mouser.com/api/v1/search/keyword?apiKey={urllib.parse.quote(key)}"
        body = json.dumps({"SearchByKeywordRequest": {"keyword": query, "records": limit, "startingRecord": 0, "searchOptions": "InStock"}}).encode()
    res = _http_json(url, data=body, headers={"Content-Type": "application/json", "Accept": "application/json"})
    return [parse_mouser_part(p) for p in ((res.get("SearchResults") or {}).get("Parts") or [])[:limit]]


def _kicad_dirs(kind: str) -> list[pathlib.Path]:
    env = os.environ.get({"symbols": "KICAD_SYMBOL_DIR", "footprints": "KICAD_FOOTPRINT_DIR", "3dmodels": "KICAD_3DMODEL_DIR"}[kind])
    candidates = [pathlib.Path(env)] if env else []
    candidates += [pathlib.Path(f"/usr/share/kicad-nightly/{kind}"), pathlib.Path(f"/usr/share/kicad/{kind}")]
    for ver in ("10.0", "9.0", "8.0"):
        candidates.append(pathlib.Path(rf"C:\Program Files\KiCad\{ver}\share\kicad\{kind}"))
    return [d for d in candidates if d.is_dir()]


def resolve_model(project_dir: pathlib.Path, fp_path: pathlib.Path) -> pathlib.Path:
    refs = re.findall(r'\(model\s+"([^"]+)"', fp_path.read_text(encoding="utf-8", errors="ignore"))
    if not refs:
        raise FileNotFoundError(f"{fp_path.stem}: no (model ...) in footprint")
    for raw in refs:
        if "${KIPRJMOD}" in raw:
            p = project_dir / "board" / raw.split("${KIPRJMOD}/", 1)[1]
            if p.is_file():
                return p
        elif re.search(r"\$\{KICAD\d*_3DMODEL_DIR\}", raw):
            rel = re.sub(r"^\$\{KICAD\d*_3DMODEL_DIR\}/?", "", raw)
            for base in _kicad_dirs("3dmodels"):
                p = base / rel
                if p.is_file():
                    return p
        elif pathlib.Path(raw).is_file():
            return pathlib.Path(raw)
    raise FileNotFoundError(f"{fp_path.stem}: 3D model missing on disk ({refs[0]})")


def find_kicad_libs(query: str, kind: str = "all", limit: int = 20) -> list[str]:
    q = query.lower()
    hits: list[str] = []
    if kind in ("all", "sym"):
        for root in _kicad_dirs("symbols"):
            for sym_file in sorted(root.glob("*.kicad_sym")):
                for m in re.finditer(r'^\t\(symbol "([^"]+)"', sym_file.read_text(encoding="utf-8", errors="ignore"), re.M):
                    item = f"{sym_file.stem}:{m.group(1)}"
                    if q in item.lower():
                        hits.append(f"SYM  {item}")
                        if len(hits) >= limit:
                            return hits
            break
    if kind in ("all", "fp"):
        for root in _kicad_dirs("footprints"):
            for mod in sorted(root.glob("*.pretty/*.kicad_mod")):
                item = f"{mod.parent.stem}:{mod.stem}"
                if q in item.lower():
                    hits.append(f"FP   {item}")
                    if len(hits) >= limit:
                        return hits
            break
    return hits


def resolve_footprint(project_dir: pathlib.Path, fp_id: str) -> pathlib.Path:
    if ":" not in fp_id:
        raise ValueError(f"footprint must be Lib:Name, got {fp_id!r}")
    lib, name = fp_id.split(":", 1)
    for base in [project_dir / "board", *_kicad_dirs("footprints")]:
        p = base / f"{lib}.pretty" / f"{name}.kicad_mod"
        if p.is_file():
            return p
    raise FileNotFoundError(f"footprint not found: {fp_id}")


def resolve_symbol(project_dir: pathlib.Path, sym_id: str) -> pathlib.Path:
    if ":" not in sym_id:
        raise ValueError(f"symbol must be Lib:Name, got {sym_id!r}")
    lib, name = sym_id.split(":", 1)
    for base in [project_dir / "board", *_kicad_dirs("symbols")]:
        p = base / f"{lib}.kicad_sym"
        if p.is_file() and f'(symbol "{name}"' in p.read_text(encoding="utf-8", errors="ignore"):
            return p
    raise FileNotFoundError(f"symbol not found: {sym_id}")


def download_datasheet(url: str, dest_dir: pathlib.Path, mpn: str) -> str | None:
    if not url:
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", mpn).strip("_") or "part"
    target = dest_dir / f"{safe}.pdf"
    dest_dir.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read()
    if not data.startswith(b"%PDF-"):
        raise RuntimeError(f"datasheet URL did not return a PDF: {url}")
    target.write_bytes(data)
    return target.name


def check_project(project_dir: pathlib.Path) -> tuple[bool, str]:
    pj = project_dir / "parts.json"
    if not pj.is_file():
        return False, "missing parts.json"
    parts = json.loads(pj.read_text(encoding="utf-8")).get("parts", {})
    if not parts:
        return False, "parts.json has no parts"
    errors: list[str] = []
    for mpn, p in parts.items():
        for k in ("manufacturer", "supplier", "sku", "assembly", "height_mm", "symbol", "footprint"):
            if p.get(k) in (None, ""):
                errors.append(f"{mpn}: missing {k}")
        if int(p.get("stock") or 0) <= 0:
            errors.append(f"{mpn}: stock <= 0")
        sheet = p.get("datasheet")
        if not sheet or not (project_dir / "datasheets" / sheet).is_file():
            errors.append(f"{mpn}: missing datasheet PDF {sheet!r}")
        for fn, key in ((resolve_symbol, "symbol"), (resolve_footprint, "footprint")):
            if p.get(key):
                try:
                    res = fn(project_dir, p[key])
                    if key == "footprint":
                        resolve_model(project_dir, res)
                except Exception as exc:
                    errors.append(f"{mpn}: {exc}")
    return (False, "; ".join(errors)) if errors else (True, f"{len(parts)} parts verified")


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--source", choices=("digikey", "mouser"), default="digikey")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--json", action="store_true")
    l = sub.add_parser("libs")
    l.add_argument("query")
    l.add_argument("--kind", choices=("all", "sym", "fp"), default="all")
    l.add_argument("--limit", type=int, default=20)
    a = sub.add_parser("add")
    a.add_argument("project", type=pathlib.Path)
    a.add_argument("sku")
    a.add_argument("--source", choices=("digikey", "mouser"), default="digikey")
    a.add_argument("--sym", required=True)
    a.add_argument("--fp", required=True)
    a.add_argument("--height", type=float, required=True)
    c = sub.add_parser("check")
    c.add_argument("project", type=pathlib.Path)
    args = ap.parse_args(argv)

    if args.cmd == "search":
        rows = search_digikey(args.query, args.limit) if args.source == "digikey" else search_mouser(args.query, args.limit)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(f"{r['sku']} | {r['mpn']} | {r['manufacturer']} | stock={r['stock']} | ${r['unit_price_usd']:.4f} | {r['mounting'] or '-'} | {r['package']} | {r['description'][:60]}")
        return 0
    if args.cmd == "libs":
        for hit in find_kicad_libs(args.query, args.kind, args.limit):
            print(hit)
        return 0
    if args.cmd == "add":
        item = lookup_digikey(args.sku) if args.source == "digikey" else (search_mouser(args.sku, 1, by_part=True) or [None])[0]
        if not item or not item["mpn"]:
            raise SystemExit(f"part not found: {args.sku}")
        resolve_symbol(args.project, args.sym)
        fp_path = resolve_footprint(args.project, args.fp)
        model_path = resolve_model(args.project, fp_path)
        assembly = "tht" if "thru_hole" in fp_path.read_text(encoding="utf-8", errors="ignore") else "smt"
        sheet = download_datasheet(item["datasheet_url"], args.project / "datasheets", item["mpn"])
        pj = args.project / "parts.json"
        data = json.loads(pj.read_text(encoding="utf-8")) if pj.is_file() else {"parts": {}}
        data["parts"][item["mpn"]] = {**item, "assembly": assembly, "symbol": args.sym, "footprint": args.fp, "model": model_path.name, "datasheet": sheet, "height_mm": args.height}
        pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"added {item['mpn']} ({item['supplier']} {item['sku']}, {assembly}, model={model_path.name})")
        return 0
    ok, msg = check_project(args.project)
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
