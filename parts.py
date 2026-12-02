#!/usr/bin/env python3
"""DigiKey v4 parametric + parallel batch part sourcing from circuit.json. Zero fallbacks."""
from __future__ import annotations

import argparse, concurrent.futures, json, os, pathlib, re, sys, threading, time, urllib.error, urllib.parse, urllib.request

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib
UA = {"User-Agent": "Mozilla/5.0 (compatible; simple-parts/1.0)"}
DK_URL = "https://api.digikey.com/products/v4/search/keyword"
MOUSER_KW_URL = "https://api.mouser.com/api/v1/search/keyword"
MOUSER_PN_URL = "https://api.mouser.com/api/v1/search/partnumber"
CATS = {
    "resistor": "52", "mlcc": "60", "electrolytic": "58", "film": "62", "pot": "84",
    "opamp": "687", "ldo": "699", "dac": "701", "diode": "280", "led": "105",
    "ferrite": "841", "opto": "2058", "audio_jack": "434", "dc_jack": "435", "xlr": "436",
    "header": "315", "encoder": "507", "tactile": "197", "pushbutton": "199", "toggle": "201",
}
_TOKEN_LOCK, _TOKEN = threading.Lock(), None
_CACHE_FILE = REPO / ".dk_filters_cache.json"
_CAT_CACHE: dict[str, list[dict]] | None = None


def _load_dotenv() -> None:
    f = REPO / ".env"
    if not f.is_file():
        return
    for ln in f.read_text(encoding="utf-8").splitlines():
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _http_json(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> dict:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers={**UA, **(headers or {})}), timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                ra = int(e.headers.get("Retry-After") or 0) if e.headers else 0
                if ra > 30:
                    raise RuntimeError(f"DigiKey daily rate limit exceeded (resets {e.headers.get('x-ratelimit-resettime', '?')})") from None
            if e.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            time.sleep(0.5 * (attempt + 1))
    raise AssertionError("unreachable")


def _dk_headers() -> dict[str, str]:
    global _TOKEN
    cid, sec = os.environ.get("DIGIKEY_CLIENT_ID", ""), os.environ.get("DIGIKEY_CLIENT_SECRET", "")
    if not cid or not sec:
        raise RuntimeError("Missing DIGIKEY_CLIENT_ID or DIGIKEY_CLIENT_SECRET")
    with _TOKEN_LOCK:
        if _TOKEN is None:
            body = urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "grant_type": "client_credentials"}).encode()
            _TOKEN = _http_json("https://api.digikey.com/v1/oauth2/token", data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})["access_token"]
    return {"Authorization": f"Bearer {_TOKEN}", "X-DIGIKEY-Client-Id": cid, "X-DIGIKEY-Locale-Site": os.environ.get("DIGIKEY_LOCALE_SITE", "US"), "X-DIGIKEY-Locale-Language": os.environ.get("DIGIKEY_LOCALE_LANGUAGE", "en"), "X-DIGIKEY-Locale-Currency": os.environ.get("DIGIKEY_LOCALE_CURRENCY", "USD"), "Content-Type": "application/json", "Accept": "application/json"}


def _infer_assembly(mounting: str, package: str, desc: str) -> str:
    txt = f"{mounting} {package} {desc}".lower()
    if any(k in txt for k in ("surface mount", "edge mount", "smd", "smt", "soic", "sot-", "tssop", "qfn", "0805", "0603", "0402", "sod-", "sma")):
        return "smt"
    if any(k in txt for k in ("through hole", "through-hole", "tht", "radial", "axial", "dip", "pc pin")):
        return "tht"
    if "panel" in txt:
        return "panel_only"
    return "other"


def parse_digikey_product(p: dict) -> dict:
    vars_ = p.get("ProductVariations") or []
    best = min(vars_, key=lambda v: (int(v.get("MinimumOrderQuantity") or 999999), "Reel" in str((v.get("PackageType") or {}).get("Name", "")))) if vars_ else {}
    pricing = best.get("StandardPricing") or []
    params = {str(x.get("ParameterText") or ""): str(x.get("ValueText") or "") for x in (p.get("Parameters") or [])}
    mounting, pkg, desc = params.get("Mounting Type", ""), params.get("Package / Case", "") or params.get("Supplier Device Package", ""), str((p.get("Description") or {}).get("ProductDescription") or "")
    return {"supplier": "DigiKey", "sku": str(best.get("DigiKeyProductNumber") or p.get("ManufacturerProductNumber") or ""), "mpn": str(p.get("ManufacturerProductNumber") or ""), "manufacturer": str((p.get("Manufacturer") or {}).get("Name") or ""), "stock": int(p.get("QuantityAvailable") or 0), "unit_price_usd": float(pricing[0].get("UnitPrice", 0.0)) if pricing else float(p.get("UnitPrice") or 0.0), "assembly": _infer_assembly(mounting, pkg, desc), "mounting": mounting, "package": pkg, "description": desc, "datasheet_url": str(p.get("DatasheetUrl") or ""), "parameters": params}


def parse_mouser_product(p: dict) -> dict:
    lc = str(p.get("LifecycleStatus") or "").lower()
    raw_stk = re.sub(r"[^0-9]", "", str(p.get("AvailabilityInStock") or ""))
    stock = 0 if any(x in lc for x in ("obsolete", "end of life", "not recommended")) else (int(raw_stk) if raw_stk else 0)
    pbs = p.get("PriceBreaks") or []
    price = 0.0
    if pbs:
        rp = pbs[0].get("RawPrice")
        price = float(rp) if rp is not None else float(re.sub(r"[^0-9.]", "", str(pbs[0].get("Price") or "0")) or 0.0)
    cat, desc = str(p.get("Category") or ""), str(p.get("Description") or "")
    img = str(p.get("ImagePath") or "").rsplit("/", 1)[-1]
    params = {str(a.get("AttributeName") or ""): str(a.get("AttributeValue") or "") for a in (p.get("ProductAttributes") or [])}
    txt = f"{cat} {desc} {img}"
    pkg = ""
    for pat, norm in (
        (r"(?:20[-_]TSSOP|TSSOP[-_]20)", "20-TSSOP"), (r"(?:16[-_]TSSOP|TSSOP[-_]16)", "16-TSSOP"),
        (r"(?:16[-_]SOIC|SOIC[-_]16|SO[-_]16)", "16-SOIC"), (r"(?:14[-_]SOIC|SOIC[-_]14|SO[-_]14)", "14-SOIC"),
        (r"(?:8[-_]SOIC|SOIC[-_]8|SO[-_]8)", "8-SOIC"),
        (r"(?:16[-_]DIP|DIP[-_]16)", "16-DIP"), (r"(?:14[-_]DIP|DIP[-_]14)", "14-DIP"), (r"(?:8[-_]DIP|DIP[-_]8|PDIP[-_]8)", "8-DIP"),
        (r"(SOT[-_]223|SOT[-_]23[-_]5|SOT[-_]23|TO[-_]220[-_]3|TO[-_]220|TO[-_]92|DO[-_]214AC|SMA|SMB|SOD[-_]123|SOD[-_]323|DO[-_]35|DO[-_]41)", None),
        (r"\b(0402|0603|0805|1206|1210)\b", None),
    ):
        if m := re.search(pat, txt, re.IGNORECASE):
            pkg = norm or m.group(1).upper().replace("_", "-")
            break
    if m := re.search(r"(\d+(?:\.\d+)?)\s*mm\s*[xX]\s*(\d+(?:\.\d+)?)\s*mm", txt):
        params.setdefault("Size / Dimension", f"({m.group(1)}mm)")
    if m := re.search(r"(?:LS[=:]?|lead\s*spacing\s*)(\d+(?:\.\d+)?)\s*mm", txt, re.IGNORECASE):
        params.setdefault("Lead Spacing", f"({m.group(1)}mm)")
    if "2.54" in txt or "0.100" in txt:
        params.setdefault("Pitch - Mating", '0.100" (2.54mm)')
    low = f"{cat} {desc}".lower()
    if "panel mount" in low:
        asm = "panel_only"
    else:
        asm = _infer_assembly(cat, pkg, desc)
        if asm == "other":
            packaging = str(params.get("Packaging") or "").lower()
            if (p.get("Reeling") or any(w in packaging for w in ("reel", "cut tape"))) and not any(w in low for w in ("radial", "axial", "through hole", "ammo")):
                asm = "smt"
            elif any(w in low for w in ("pcb", "pin", "dip", "radial", "axial", "phone", "dc power", "din", "xlr", "potentiometer", "encoder", "led", "header", "socket", "switch", "optocoupler")):
                asm = "tht"
    return {"supplier": "Mouser", "sku": str(p.get("MouserPartNumber") or p.get("ManufacturerPartNumber") or ""), "mpn": str(p.get("ManufacturerPartNumber") or ""), "manufacturer": str(p.get("Manufacturer") or ""), "stock": stock, "unit_price_usd": price, "assembly": asm, "mounting": cat, "package": pkg, "description": desc, "datasheet_url": str(p.get("DataSheetUrl") or ""), "product_url": str(p.get("ProductDetailUrl") or ""), "parameters": params}


def mouser_search(keyword: str, *, part_number: bool = False, min_stock: int = 1, limit: int = 20) -> list[dict]:
    key = os.environ.get("MOUSER_API_KEY") or os.environ.get("MOUSER_SEARCH_API_KEY") or ""
    if not key:
        raise RuntimeError("Missing MOUSER_API_KEY")
    if part_number:
        url = f"{MOUSER_PN_URL}?apiKey={urllib.parse.quote(key)}"
        body = {"SearchByPartRequest": {"mouserPartNumber": keyword, "partSearchOptions": "None"}}
    else:
        url = f"{MOUSER_KW_URL}?apiKey={urllib.parse.quote(key)}"
        body = {"SearchByKeywordRequest": {"keyword": keyword, "records": min(50, limit), "startingRecord": 0, "searchOptions": "InStock", "searchWithYourSignUpLanguage": "en"}}
    res = _http_json(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "Accept": "application/json"})
    if errs := res.get("Errors"):
        raise RuntimeError(f"Mouser API error: {errs[0]}")
    pts = (res.get("SearchResults") or {}).get("Parts") or []
    return [r for p in pts if (r := parse_mouser_product(p))["stock"] >= min_stock and r["assembly"] in ("smt", "tht")][:limit]


def _num_val(text: str) -> float | None:
    m = re.match(r"^\s*([-+]?\d+(?:\.\d+)?)\s*([mkµu]?)\s*[a-zA-Z]*", text.replace(" ", ""))
    if not m:
        return None
    scale = {"m": 1e-3, "u": 1e-6, "µ": 1e-6, "k": 1e3, "": 1.0}.get(m.group(2), 1.0)
    return float(m.group(1)) * scale


def match_parametric_filters(avail: list[dict], want: dict[str, str]) -> list[dict]:
    out = []
    for k, v in want.items():
        pf = next((x for x in avail if k.lower() in str(x.get("ParameterName") or "").lower()), None)
        if not pf:
            raise ValueError(f"param {k!r} not in {[x.get('ParameterName') for x in avail[:10]]}")
        fvs = pf.get("FilterValues") or []
        if v.startswith((">=", "<=")):
            op, thresh = v[:2], _num_val(v[2:])
            ids = [{"Id": str(fv["ValueId"])} for fv in fvs if (n := _num_val(str(fv.get("ValueName") or ""))) is not None and thresh is not None and (n >= thresh if op == ">=" else n <= thresh)]
        else:
            norm = v.replace(" ", "").lstrip("±").lower()
            if norm[:1].isdigit():
                ids = [{"Id": str(fv["ValueId"])} for fv in fvs if str(fv.get("ValueName") or "").replace(" ", "").lstrip("±").lower() == norm]
            else:
                ids = [{"Id": str(fv["ValueId"])} for fv in fvs if norm in str(fv.get("ValueName") or "").replace(" ", "").lower()]
        if not ids:
            raise ValueError(f"param {pf['ParameterName']}={v!r} matched none of {[fv.get('ValueName') for fv in fvs[:10]]}")
        out.append({"ParameterId": int(pf["ParameterId"]), "FilterValues": ids[:12]})
    return out


def _get_cat_filters(cat_id: str) -> list[dict]:
    global _CAT_CACHE
    with _TOKEN_LOCK:
        if _CAT_CACHE is None:
            _CAT_CACHE = json.loads(_CACHE_FILE.read_text(encoding="utf-8")) if _CACHE_FILE.is_file() else {}
        if cat_id in _CAT_CACHE:
            return _CAT_CACHE[cat_id]
    fo = {"CategoryFilter": [{"Id": cat_id}], "MarketPlaceFilter": "ExcludeMarketPlace", "MinimumQuantityAvailable": 1, "StatusFilter": [{"Id": "0"}]}
    res = _http_json(DK_URL, data=json.dumps({"Keywords": "", "Limit": 1, "FilterOptionsRequest": fo}).encode(), headers=_dk_headers())
    pfs = (res.get("FilterOptions") or {}).get("ParametricFilters") or []
    with _TOKEN_LOCK:
        _CAT_CACHE[cat_id] = pfs
        _CACHE_FILE.write_text(json.dumps(_CAT_CACHE), encoding="utf-8")
    return pfs


def dk_search(keywords: str, *, cat: str | None = None, params: dict[str, str] | None = None, min_stock: int = 10, sort: str = "stock", limit: int = 5) -> list[dict]:
    cat_id = CATS.get(cat, cat) if cat else None
    if cat and not str(cat_id).isdigit():
        raise ValueError(f"unknown category {cat!r}; valid: {sorted(CATS)}")
    fo: dict = {"MarketPlaceFilter": "ExcludeMarketPlace", "MinimumQuantityAvailable": min_stock, "StatusFilter": [{"Id": "0"}]}
    if params and cat_id:
        pfs = match_parametric_filters(_get_cat_filters(str(cat_id)), params)
        fo["ParameterFilterRequest"] = {"CategoryFilter": {"Id": str(cat_id)}, "ParameterFilters": pfs}
    elif cat_id:
        fo["CategoryFilter"] = [{"Id": str(cat_id)}]
    sort_opt = {"Field": "Price", "SortOrder": "Ascending"} if sort == "price" else {"Field": "QuantityAvailable", "SortOrder": "Descending"}
    res = _http_json(DK_URL, data=json.dumps({"Keywords": keywords, "Limit": limit, "FilterOptionsRequest": fo, "SortOptions": sort_opt}).encode(), headers=_dk_headers())
    return [r for p in (res.get("Products") or []) if (r := parse_digikey_product(p))["stock"] >= min_stock][:limit]


def try_download_pdf(url: str, dest_dir: pathlib.Path, mpn: str) -> str | None:
    if not url:
        return None
    url = f"https:{url}" if url.startswith("//") else url
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=5) as r:
            data = r.read()
        if data.startswith(b"%PDF-"):
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', mpn).strip('_') or 'part'}.pdf"
            target.write_bytes(data)
            return target.name
    except Exception:
        pass
    return None


def _ok_candidate(row: dict, spec: dict) -> bool:
    params = row.get("parameters") or {}
    if spec.get("single_led"):
        color = str(params.get("Color") or "")
        txt = f"{params.get('Configuration', '')} {row.get('package', '')} {row.get('description', '')}".lower()
        if "," in color or any(k in txt for k in ("3 lead", "4 lead", "tri-lead", "bi-color", "bicolor", "rgb", "common cathode", "common anode", "independent")):
            return False
    if spec.get("cat") == "header" and spec.get("params"):
        for k in ("Number of Rows", "Number of Positions"):
            want = spec["params"].get(k)
            got = params.get(k)
            if want and got and str(got).strip() != str(want).strip():
                return False
    return True


def resolve_specs(project_dir: pathlib.Path, specs: list[dict], *, supplier: str | None = None) -> tuple[list[dict], list[str], float]:
    sup = (supplier or os.environ.get("PARTS_SUPPLIER") or "digikey").lower()
    t0 = time.monotonic()
    def one(spec: dict) -> dict:
        cspec = spec.get("_cspec")
        if spec.get("module"):
            n = str(spec["module"])
            return {"mpn": n, "manufacturer": n, "supplier": "module", "sku": n, "assembly": "module", "stock": 1, "unit_price_usd": 0.0, "description": str(spec.get("role") or ""), "footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom"}
        if sup == "mouser":
            if spec.get("mpn"):
                rows = mouser_search(str(spec["mpn"]), part_number=True, min_stock=int(spec.get("min_stock", 1)), limit=10)
            else:
                rows = mouser_search(str(spec.get("q") or ""), min_stock=int(spec.get("min_stock", 1)), limit=20)
            rows = [r for r in rows if _ok_candidate(r, spec)]
            if not rows:
                raise ValueError(f"0 matching in-stock Mouser hits for {spec}")
            scored = [(kicad_lib.hydrate_part(r, cspec), r) for r in rows]
            hyd, pick = max(scored, key=lambda x: (x[0]["tier"], bool(x[1]["datasheet_url"]), x[1]["stock"], -x[1]["unit_price_usd"]))
        elif spec.get("mpn"):
            rows = dk_search(str(spec["mpn"]), min_stock=int(spec.get("min_stock", 1)), limit=5)
            pick = next((r for r in rows if r["mpn"].upper() == str(spec["mpn"]).upper()), rows[0] if rows else None)
            if not pick:
                raise ValueError(f"MPN not in stock on DigiKey: {spec['mpn']}")
            hyd = kicad_lib.hydrate_part(pick, cspec)
        else:
            rows = dk_search(str(spec.get("q") or ""), cat=spec.get("cat"), params=spec.get("params"), min_stock=int(spec.get("min_stock", 10)), sort=str(spec.get("sort") or "stock"), limit=20)
            rows = [r for r in rows if _ok_candidate(r, spec)]
            if not rows:
                raise ValueError(f"0 matching in-stock DigiKey hits for {spec}")
            scored = [(kicad_lib.hydrate_part(r, cspec), r) for r in rows]
            hyd, pick = max(scored, key=lambda x: (x[0]["tier"], x[1]["stock"], -x[1]["unit_price_usd"]))
        pick["footprint"] = hyd["footprint"]
        pick["model_3d"] = hyd["model_3d"]
        pick["pin_map"] = hyd["pin_map"]
        pick["hydration"] = hyd["hydration"]
        pick["datasheet"] = try_download_pdf(pick["datasheet_url"], project_dir / "datasheets", pick["mpn"])
        return pick

    added, errors = [], []
    workers = 2 if sup == "mouser" else 3
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [(spec, pool.submit(one, spec)) for spec in specs]
        for spec, fut in futs:
            try:
                added.append(fut.result())
            except Exception as exc:
                errors.append(f"{spec}: {exc}")
    dt = round(time.monotonic() - t0, 2)
    pj = project_dir / "parts.json"
    data = json.loads(pj.read_text(encoding="utf-8")) if pj.is_file() else {"parts": {}}
    for item in added:
        data["parts"][item["mpn"]] = item
    data["unresolved"] = errors
    data["det_sec"] = round(float(data.get("det_sec") or 0.0) + dt, 2)
    pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return added, errors, dt


def _norm_r(val: str) -> str:
    m = re.match(r"^\s*([0-9.]+)\s*([kKmMrR]?)", str(val).strip())
    if not m:
        return str(val)
    u = {"k": "kOhms", "K": "kOhms", "m": "MOhms", "M": "MOhms", "r": "Ohms", "R": "Ohms", "": "Ohms"}[m.group(2)]
    return f"{m.group(1)} {u}"


def _norm_c(val: str) -> str:
    m = re.match(r"^\s*([0-9.]+)\s*([pPnNuUµ]?)[fF]?$", str(val).strip())
    if not m:
        return str(val)
    n, u = float(m.group(1)), m.group(2).lower()
    if u == "n":
        return f"{n * 1000:g}pF" if n < 10 else f"{n / 1000:g}uF"
    return f"{n:g}{'u' if u == 'µ' else u}F"


def spec_to_digikey(spec: dict) -> dict:
    """Translate a supplier-agnostic engineering part spec into an exact DigiKey v4 query."""
    t = str(spec.get("type") or "").lower()
    if t == "module":
        return {"module": str(spec.get("part") or spec.get("name") or "Module"), "role": str(spec.get("role") or "")}
    pkg, mnt = str(spec.get("pkg") or "0805"), str(spec.get("mount") or "tht").lower()
    mnt_dk = "Surface Mount" if mnt == "smt" else "Through Hole"
    if t == "resistor":
        return {"cat": "resistor", "q": pkg, "params": {"Resistance": _norm_r(spec["value"]), "Tolerance": str(spec.get("tol") or "1%")}}
    if t == "cap_cer":
        pm = {"Voltage - Rated": f">={spec.get('v', 25)}V"}
        if spec.get("dielectric"):
            pm["Temperature Coefficient"] = str(spec["dielectric"])
        return {"cat": "mlcc", "q": f"{_norm_c(spec['value'])} {pkg}", "params": pm}
    if t == "cap_elec":
        return {"cat": "electrolytic", "q": _norm_c(spec["value"]), "params": {"Voltage - Rated": f">={spec.get('v', 25)}V", "Mounting Type": mnt_dk}}
    if t == "cap_film":
        return {"cat": "film", "q": _norm_c(spec["value"]), "params": {"Voltage Rating - DC": f">={spec.get('v', 50)}V", "Mounting Type": "Through Hole"}}
    if t == "pot":
        taper = "Logarithmic" if "log" in str(spec.get("taper") or "").lower() else "Linear"
        return {"cat": "pot", "q": f"{spec.get('size', '9mm')} {spec['value']}", "params": {"Taper": taper, "Mounting Type": "Through Hole"}}
    if t in ("opamp", "ldo", "dac", "opto", "diode", "ic"):
        part = str(spec.get("part") or "")
        return {"mpn": part} if len(part) >= 5 and any(c.isdigit() for c in part) else {"cat": t if t in CATS else "opamp", "q": f"{part} {spec.get('pkg', '')}".strip()}
    if t == "led":
        return {"cat": "led", "q": f"{spec.get('color', 'red')} {spec.get('pkg', '0805' if mnt == 'smt' else '3mm')}", "params": {"Mounting Type": mnt_dk}, "single_led": True}
    if t == "ferrite":
        return {"cat": "ferrite", "q": f"{spec.get('value', '600')} {pkg}"}
    if t == "jack_1_4":
        return {"cat": "audio_jack", "q": f"6.35mm {spec.get('poles', 'mono')}", "params": {"Mounting Type": "Through Hole"}}
    if t == "jack_3_5":
        return {"cat": "audio_jack", "q": f"3.5mm {spec.get('poles', 'stereo')}", "params": {"Mounting Type": "Through Hole"}}
    if t == "dc_jack":
        return {"cat": "dc_jack", "q": f"{spec.get('size', '2.1mm')} barrel", "params": {"Mounting Type": "Through Hole"}}
    if t == "xlr":
        return {"cat": "xlr", "q": f"Neutrik XLR {spec.get('gender', 'female')} 3", "params": {"Mounting Type": "Through Hole"}}
    if t == "midi_din":
        return {"cat": "xlr", "q": "DIN 5 pin", "params": {"Mounting Type": "Through Hole"}}
    if t == "toggle":
        return {"cat": "toggle", "q": str(spec.get("poles") or "SPDT"), "params": {"Mounting Type": "Through Hole"}}
    if t == "tactile":
        return {"cat": "tactile", "q": "tactile", "params": {"Mounting Type": mnt_dk}}
    if t == "footswitch":
        return {"cat": "pushbutton", "q": "3PDT", "params": {"Mounting Type": "Through Hole"}}
    if t == "encoder":
        return {"cat": "encoder", "q": str(spec.get("part") or "EC11"), "params": {"Mounting Type": "Through Hole"}}
    if t == "rj45":
        return {"q": f"RJ45 8P8C modular jack {'SMT' if mnt == 'smt' else 'through hole'}"}
    if t == "header":
        pos, rows = int(spec.get("positions", 10)), int(spec.get("rows", 1))
        return {"cat": "header", "q": f"{pos} pos 2.54mm", "params": {"Mounting Type": mnt_dk, "Number of Positions": str(pos), "Number of Rows": str(rows)}}
    raise ValueError(f"unknown part type {t!r}")


def spec_to_mouser(spec: dict) -> dict:
    """Translate a supplier-agnostic engineering part spec into a Mouser API v1 query."""
    t = str(spec.get("type") or "").lower()
    if t == "module":
        return {"module": str(spec.get("part") or spec.get("name") or "Module"), "role": str(spec.get("role") or "")}
    pkg, mnt = str(spec.get("pkg") or "0805"), str(spec.get("mount") or "tht").lower()
    if t == "resistor":
        return {"q": f"{spec['value']} {spec.get('tol', '1%')} {pkg} thick film resistor"}
    if t == "cap_cer":
        return {"q": f"{_norm_c(spec['value'])} {spec.get('v', 25)}V {spec.get('dielectric', 'X7R')} {pkg} MLCC"}
    if t == "cap_elec":
        return {"q": f"{_norm_c(spec['value'])} {spec.get('v', 25)}V radial electrolytic capacitor"}
    if t == "cap_film":
        return {"q": f"{_norm_c(spec['value'])} {spec.get('v', 50)}V film capacitor through hole"}
    if t == "pot":
        return {"q": f"Bourns PTV09A {spec['value']} {'audio' if 'log' in str(spec.get('taper', '')).lower() else 'linear'}"}
    if t in ("opamp", "ldo", "dac", "opto", "diode", "ic"):
        part = str(spec.get("part") or "")
        return {"q": f"{part} {spec.get('pkg', '')}".strip()}
    if t == "led":
        return {"q": f"Standard LEDs Through Hole {spec.get('color', 'red')} {spec.get('pkg', '3mm')}" if mnt != "smt" else f"{spec.get('color', 'red')} {pkg} SMD LED", "single_led": True}
    if t == "ferrite":
        return {"q": f"{spec.get('value', '600')} ohm {pkg} ferrite bead"}
    if t == "jack_1_4":
        return {"q": "NMJ4" if str(spec.get("poles", "mono")).lower() == "mono" else "NMJ6"}
    if t == "jack_3_5":
        return {"q": "SJ1-3523N"}
    if t == "dc_jack":
        return {"q": "PJ-102AH"}
    if t == "xlr":
        return {"q": "Neutrik NC3FAH" if str(spec.get("gender", "female")).lower() == "female" else "Neutrik NC3MAH"}
    if t == "midi_din":
        return {"q": "5 pin DIN PCB jack"}
    if t == "toggle":
        return {"q": f"{spec.get('poles', 'SPDT')} PCB toggle switch"}
    if t == "tactile":
        return {"q": "6mm tactile switch through hole" if mnt != "smt" else "tactile switch SMD"}
    if t == "footswitch":
        return {"q": "3PDT pushbutton switch PCB"}
    if t == "encoder":
        return {"q": "Bourns PEC11R switch"}
    if t == "rj45":
        return {"q": "RJ45 8P8C right angle SMT unshielded" if mnt == "smt" else "RJ45 8P8C PCB jack"}
    if t == "header":
        pos, rows = int(spec.get("positions", 10)), int(spec.get("rows", 1))
        if mnt == "smt":
            return {"cat": "header", "q": f"{pos} position {rows} row 2.54mm SMD vertical male pin header", "params": {"Number of Positions": str(pos), "Number of Rows": str(rows)}}
        return {"cat": "header", "q": f"{pos} position {rows} row 2.54mm header socket", "params": {"Number of Positions": str(pos), "Number of Rows": str(rows)}}
    raise ValueError(f"unknown part type {t!r}")


def resolve_circuit(project_dir: pathlib.Path, *, supplier: str | None = None) -> tuple[list[dict], list[str], float]:
    sup = (supplier or os.environ.get("PARTS_SUPPLIER") or "digikey").lower()
    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    groups: dict[str, tuple[dict, dict, list[str]]] = {}
    for ref, spec in (circuit.get("parts") or {}).items():
        q = spec_to_mouser(spec) if sup == "mouser" else spec_to_digikey(spec)
        key = json.dumps(q, sort_keys=True)
        groups.setdefault(key, (q, spec, []))[2].append(ref)
    unique = [{**q, "_cspec": cspec} for q, cspec, _ in groups.values()]
    added, errors, dt = resolve_specs(project_dir, unique, supplier=sup)
    pj = project_dir / "parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    if not errors and len(added) == len(groups):
        for item, (_, _, refs) in zip(added, groups.values()):
            if item["mpn"] in data["parts"]:
                data["parts"][item["mpn"]]["refs"] = sorted(refs)
                data["parts"][item["mpn"]]["qty"] = len(refs)
        pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return added, errors, dt


def check_project(project_dir: pathlib.Path) -> tuple[bool, str]:
    pj = project_dir / "parts.json"
    if not pj.is_file():
        return False, "missing parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    unres = data.get("unresolved") or []
    if unres:
        return False, f"{len(unres)} unresolved spec(s): {unres[0]}"
    parts = data.get("parts", {})
    if not parts:
        return False, "parts.json has no parts"
    errors = []
    for mpn, p in parts.items():
        for k in ("manufacturer", "supplier", "sku", "assembly"):
            if p.get(k) in (None, ""):
                errors.append(f"{mpn}: missing {k}")
        if p.get("assembly") not in ("smt", "tht", "module"):
            errors.append(f"{mpn}: invalid assembly {p.get('assembly')!r} (need smt, tht, or module)")
        if p.get("supplier") != "module":
            if int(p.get("stock") or 0) <= 0:
                errors.append(f"{mpn}: stock <= 0")
            has_doc = bool(p.get("datasheet") or p.get("datasheet_url") or (p.get("supplier") == "Mouser" and p.get("product_url") and p.get("footprint")))
            if not has_doc:
                errors.append(f"{mpn}: no datasheet PDF or URL")
    return (False, "; ".join(errors)) if errors else (True, f"{len(parts)} parts verified")


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("cats")
    s = sub.add_parser("search"); s.add_argument("query"); s.add_argument("--cat"); s.add_argument("--param", action="append", default=[]); s.add_argument("--sort", choices=("stock", "price"), default="stock"); s.add_argument("--limit", type=int, default=5); s.add_argument("--json", action="store_true")
    r = sub.add_parser("resolve"); r.add_argument("project", type=pathlib.Path); r.add_argument("--stdin", action="store_true"); r.add_argument("--supplier", choices=("digikey", "mouser"), default=None)
    rc = sub.add_parser("resolve-circuit"); rc.add_argument("project", type=pathlib.Path); rc.add_argument("--supplier", choices=("digikey", "mouser"), default=None)
    sub.add_parser("check").add_argument("project", type=pathlib.Path)
    args = ap.parse_args(argv)

    if args.cmd == "cats":
        print("\n".join(f"{k:<14} {v}" for k, v in sorted(CATS.items())))
        return 0
    if args.cmd == "search":
        pm = dict(p.split("=", 1) for p in args.param)
        rows = dk_search(args.query, cat=args.cat, params=pm or None, sort=args.sort, limit=args.limit)
        print(json.dumps(rows, indent=2) if args.json else "\n".join(f"{x['sku']} | {x['mpn']} | {x['manufacturer']} | {x['assembly']} | stock={x['stock']} | ${x['unit_price_usd']:.4f} | {x['package']} | {x['description'][:60]}" for x in rows))
        return 0
    if args.cmd in ("resolve", "resolve-circuit"):
        added, errors, dt = resolve_circuit(args.project, supplier=args.supplier) if args.cmd == "resolve-circuit" else resolve_specs(args.project, json.loads(sys.stdin.read()), supplier=args.supplier)
        for item in added:
            print(f"OK  {item['mpn']} ({item['supplier']} {item['sku']}, {item['assembly']}, stk={item['stock']}, ${item['unit_price_usd']:.2f}, hyd={item.get('hydration')}, fp={item.get('footprint') or 'custom'})")
        for err in errors:
            print(f"ERR {err}", file=sys.stderr)
        print(f"DET_SEC={dt:.2f}")
        return 1 if errors else 0
    ok, msg = check_project(args.project)
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
