#!/usr/bin/env python3
"""Minimal Stage 1 parts tool: live DigiKey v4 + Mouser v1 sourcing only. Zero fallbacks."""
from __future__ import annotations

import argparse, json, os, pathlib, re, urllib.parse, urllib.request

REPO = pathlib.Path(__file__).resolve().parent
UA = {"User-Agent": "Mozilla/5.0 (compatible; simple-parts/1.0)"}


def _load_dotenv() -> None:
    f = REPO / ".env"
    if not f.is_file():
        return
    for ln in f.read_text(encoding="utf-8").splitlines():
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _http_json(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers={**UA, **(headers or {})}), timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _dk_headers() -> dict[str, str]:
    cid, sec = os.environ.get("DIGIKEY_CLIENT_ID", ""), os.environ.get("DIGIKEY_CLIENT_SECRET", "")
    if not cid or not sec:
        raise RuntimeError("Missing DIGIKEY_CLIENT_ID or DIGIKEY_CLIENT_SECRET")
    tok = _http_json("https://api.digikey.com/v1/oauth2/token", data=urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "grant_type": "client_credentials"}).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})["access_token"]
    return {"Authorization": f"Bearer {tok}", "X-DIGIKEY-Client-Id": cid, "X-DIGIKEY-Locale-Site": os.environ.get("DIGIKEY_LOCALE_SITE", "US"), "X-DIGIKEY-Locale-Language": os.environ.get("DIGIKEY_LOCALE_LANGUAGE", "en"), "X-DIGIKEY-Locale-Currency": os.environ.get("DIGIKEY_LOCALE_CURRENCY", "USD"), "Content-Type": "application/json", "Accept": "application/json"}


def _infer_assembly(mounting: str, package: str, desc: str) -> str:
    txt = f"{mounting} {package} {desc}".lower()
    if any(k in txt for k in ("surface mount", "smd", "smt", "soic", "sot-", "tssop", "qfn", "0805", "0603", "0402", "sod-", "sma")):
        return "smt"
    if any(k in txt for k in ("through hole", "through-hole", "tht", "radial", "axial", "panel", "dip", "pcb")):
        return "tht"
    return "other"


def parse_digikey_product(p: dict) -> dict:
    vars_ = p.get("ProductVariations") or []
    best = min(vars_, key=lambda v: (int(v.get("MinimumOrderQuantity") or 999999), "Reel" in str((v.get("PackageType") or {}).get("Name", "")))) if vars_ else {}
    pricing = best.get("StandardPricing") or []
    params = {str(x.get("ParameterText") or ""): str(x.get("ValueText") or "") for x in (p.get("Parameters") or [])}
    mounting, pkg, desc = params.get("Mounting Type", ""), params.get("Package / Case", "") or params.get("Supplier Device Package", ""), str((p.get("Description") or {}).get("ProductDescription") or "")
    return {"supplier": "DigiKey", "sku": str(best.get("DigiKeyProductNumber") or p.get("ManufacturerProductNumber") or ""), "mpn": str(p.get("ManufacturerProductNumber") or ""), "manufacturer": str((p.get("Manufacturer") or {}).get("Name") or ""), "stock": int(p.get("QuantityAvailable") or 0), "unit_price_usd": float(pricing[0].get("UnitPrice", 0.0)) if pricing else float(p.get("UnitPrice") or 0.0), "assembly": _infer_assembly(mounting, pkg, desc), "mounting": mounting, "package": pkg, "description": desc, "datasheet_url": str(p.get("DatasheetUrl") or "")}


def search_digikey(query: str, limit: int = 8) -> list[dict]:
    res = _http_json("https://api.digikey.com/products/v4/search/keyword", data=json.dumps({"Keywords": query, "Limit": limit, "FilterOptionsRequest": {"MinimumQuantityAvailable": 1}}).encode(), headers=_dk_headers())
    return [r for p in (res.get("Products") or []) if (r := parse_digikey_product(p))["stock"] > 0][:limit]


def lookup_digikey(sku: str) -> dict:
    res = _http_json(f"https://api.digikey.com/products/v4/search/{urllib.parse.quote(sku, safe='')}/productdetails", headers=_dk_headers())
    return parse_digikey_product(res.get("Product") or res)


def parse_mouser_part(p: dict) -> dict:
    avail = re.search(r"([\d,]+)", str(p.get("Availability") or ""))
    breaks = p.get("PriceBreaks") or []
    pm = re.search(r"([\d.]+)", str(breaks[0].get("Price") or "")) if breaks else None
    pkg, desc = str(p.get("Category") or ""), str(p.get("Description") or "")
    return {"supplier": "Mouser", "sku": str(p.get("MouserPartNumber") or ""), "mpn": str(p.get("ManufacturerPartNumber") or ""), "manufacturer": str(p.get("Manufacturer") or ""), "stock": int(avail.group(1).replace(",", "")) if avail else 0, "unit_price_usd": float(pm.group(1)) if pm else 0.0, "assembly": _infer_assembly("", pkg, desc), "mounting": "", "package": pkg, "description": desc, "datasheet_url": str(p.get("DataSheetUrl") or "")}


def search_mouser(query: str, limit: int = 8, *, by_part: bool = False) -> list[dict]:
    key = os.environ.get("MOUSER_API_KEY", "")
    if not key:
        raise RuntimeError("Missing MOUSER_API_KEY")
    ep, body = ("partnumber", {"SearchByPartRequest": {"mouserPartNumber": query, "partSearchOptions": "Exact"}}) if by_part else ("keyword", {"SearchByKeywordRequest": {"keyword": query, "records": limit, "startingRecord": 0, "searchOptions": "InStock"}})
    res = _http_json(f"https://api.mouser.com/api/v1/search/{ep}?apiKey={urllib.parse.quote(key)}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "Accept": "application/json"})
    return [parse_mouser_part(p) for p in ((res.get("SearchResults") or {}).get("Parts") or [])[:limit]]


def try_download_pdf(url: str, dest_dir: pathlib.Path, mpn: str) -> str | None:
    if not url:
        return None
    url = f"https:{url}" if url.startswith("//") else url
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15) as r:
            data = r.read()
        if data.startswith(b"%PDF-"):
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', mpn).strip('_') or 'part'}.pdf"
            target.write_bytes(data)
            return target.name
    except Exception:
        pass
    return None


def check_project(project_dir: pathlib.Path) -> tuple[bool, str]:
    pj = project_dir / "parts.json"
    if not pj.is_file():
        return False, "missing parts.json"
    parts = json.loads(pj.read_text(encoding="utf-8")).get("parts", {})
    if not parts:
        return False, "parts.json has no parts"
    errors: list[str] = []
    for mpn, p in parts.items():
        for k in ("manufacturer", "supplier", "sku", "assembly"):
            if p.get(k) in (None, ""):
                errors.append(f"{mpn}: missing {k}")
        if p.get("supplier") != "module":
            if int(p.get("stock") or 0) <= 0:
                errors.append(f"{mpn}: stock <= 0")
            if not p.get("datasheet") and not p.get("datasheet_url"):
                errors.append(f"{mpn}: no datasheet PDF or URL")
    return (False, "; ".join(errors)) if errors else (True, f"{len(parts)} parts verified")


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("query"); s.add_argument("--source", choices=("digikey", "mouser"), default="digikey"); s.add_argument("--limit", type=int, default=8); s.add_argument("--json", action="store_true")
    a = sub.add_parser("add"); a.add_argument("project", type=pathlib.Path); a.add_argument("skus", nargs="+"); a.add_argument("--source", choices=("digikey", "mouser"), default="digikey"); a.add_argument("--assembly", choices=("smt", "tht", "module"))
    m = sub.add_parser("add-module"); m.add_argument("project", type=pathlib.Path); m.add_argument("name"); m.add_argument("--role", default="")
    sub.add_parser("check").add_argument("project", type=pathlib.Path)
    args = ap.parse_args(argv)

    if args.cmd == "search":
        rows = search_digikey(args.query, args.limit) if args.source == "digikey" else search_mouser(args.query, args.limit)
        print(json.dumps(rows, indent=2) if args.json else "\n".join(f"{r['sku']} | {r['mpn']} | {r['manufacturer']} | {r['assembly']} | stock={r['stock']} | ${r['unit_price_usd']:.4f} | {r['package']} | {r['description'][:60]}" for r in rows))
        return 0
    pj = args.project / "parts.json"
    if args.cmd == "add":
        data = json.loads(pj.read_text(encoding="utf-8")) if pj.is_file() else {"parts": {}}
        for sku in args.skus:
            item = lookup_digikey(sku) if args.source == "digikey" else (search_mouser(sku, 1, by_part=True) or [None])[0]
            if not item or not item["mpn"] or item["stock"] <= 0:
                raise SystemExit(f"part not found or out of stock: {sku}")
            if args.assembly:
                item["assembly"] = args.assembly
            item["datasheet"] = try_download_pdf(item["datasheet_url"], args.project / "datasheets", item["mpn"])
            data["parts"][item["mpn"]] = item
            print(f"added {item['mpn']} ({item['supplier']} {item['sku']}, {item['assembly']}, stock={item['stock']})")
        pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return 0
    if args.cmd == "add-module":
        data = json.loads(pj.read_text(encoding="utf-8")) if pj.is_file() else {"parts": {}}
        data["parts"][args.name] = {"mpn": args.name, "manufacturer": args.name, "supplier": "module", "sku": args.name, "assembly": "module", "stock": 1, "unit_price_usd": 0.0, "description": args.role}
        pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"added module {args.name}")
        return 0
    ok, msg = check_project(args.project)
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
