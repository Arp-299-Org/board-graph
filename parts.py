#!/usr/bin/env python3
"""DigiKey v4 + Mouser v1 parallel part sourcing with strict verification and hydration ranking."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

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
_SEARCH_CACHE_FILE = REPO / ".parts_search_cache.json"
_PDF_CACHE_DIR = REPO / ".parts_pdf_cache"
_SEARCH_CACHE_TTL = 12 * 3600
_SEARCH_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: dict[str, dict] | None = None
_MOUSER_PACE_LOCK = threading.Lock()
_MOUSER_LAST_TS = 0.0
_CAT_CACHE: dict[str, list[dict]] | None = None
_SMT_RE = re.compile(r"(?:surface\s+mount|edge\s+mount|\bsmd\b|\bsmt\b|\bsoic\b|\btssop\b|\bssop\b|\bmsop\b|\bqfn\b|\blqfp\b|\bdfn\b|\bsot[-_]?\d+\b|\bsod[-_]?\d+\b|\bsma\b|\bsmb\b|\bto[-_]?252\b|\bdpak\b|\b0402\b|\b0603\b|\b0805\b|\b1206\b|\b1210\b)", re.I)
_THT_RE = re.compile(r"(?:through[\s-]+hole|\btht\b|\bradial\b|\baxial\b|\bdip\b|\bpc\s+pin\b|\bdo[-_]?35\b|\bdo[-_]?41\b|\bto[-_]?92\b|\bto[-_]?220\b)", re.I)
_PKG_PATS = (
    (r"(?<![A-Z0-9])(?:28[-_]?TSSOP|TSSOP[-_]?28)(?![A-Z0-9])", "28-TSSOP"),
    (r"(?<![A-Z0-9])(?:20[-_]?TSSOP|TSSOP[-_]?20)(?![A-Z0-9])", "20-TSSOP"),
    (r"(?<![A-Z0-9])(?:16[-_]?TSSOP|TSSOP[-_]?16)(?![A-Z0-9])", "16-TSSOP"),
    (r"(?<![A-Z0-9])(?:20[-_]?SSOP|SSOP[-_]?20)(?![A-Z0-9])", "20-SSOP"),
    (r"(?<![A-Z0-9])(?:16[-_]?SOIC|SOIC[-_]?16|SO[-_]?16)(?![A-Z0-9])", "16-SOIC"),
    (r"(?<![A-Z0-9])(?:14[-_]?SOIC|SOIC[-_]?14|SO[-_]?14)(?![A-Z0-9])", "14-SOIC"),
    (r"(?<![A-Z0-9])(?:8[-_]?SOIC|SOIC[-_]?8|SO[-_]?8)(?![A-Z0-9])", "8-SOIC"),
    (r"(?<![A-Z0-9])MSOP[-_]?8(?![A-Z0-9])", "MSOP-8"),
    (r"(?<![A-Z0-9])(?:16[-_]?DIP|DIP[-_]?16)(?![A-Z0-9])", "16-DIP"),
    (r"(?<![A-Z0-9])(?:14[-_]?DIP|DIP[-_]?14)(?![A-Z0-9])", "14-DIP"),
    (r"(?<![A-Z0-9])(?:8[-_]?DIP|DIP[-_]?8|PDIP[-_]?8)(?![A-Z0-9])", "8-DIP"),
    (r"(?<![A-Z0-9])SOT[-_]?223(?:[-_][34])?(?![A-Z0-9])", "SOT-223"),
    (r"(?<![A-Z0-9])SOT[-_]?23[-_]?5(?![A-Z0-9])", "SOT-23-5"),
    (r"(?<![A-Z0-9])SOT[-_]?23(?![A-Z0-9-])", "SOT-23"),
    (r"(?<![A-Z0-9])TO[-_]?252(?![A-Z0-9-])", "TO-252"),
    (r"(?<![A-Z0-9])TO[-_]?220[-_]?3(?![A-Z0-9])", "TO-220"),
    (r"(?<![A-Z0-9])TO[-_]?220(?![A-Z0-9-])", "TO-220"),
    (r"(?<![A-Z0-9])TO[-_]?92(?![A-Z0-9-])", "TO-92"),
    (r"(?<![A-Z0-9])DO[-_]?214AC(?![A-Z0-9-])", "SMA"),
    (r"(?<![A-Z0-9])DO[-_]?214AA(?![A-Z0-9-])", "SMB"),
    (r"(?<![A-Z0-9])DO[-_]?214AB(?![A-Z0-9-])", "SMC"),
    (r"(?<![A-Z0-9])(SMA|SMB|SMC)(?![A-Z0-9-])", None),
    (r"(?<![A-Z0-9])SOD[-_]?123(?![A-Z0-9-])", "SOD-123"),
    (r"(?<![A-Z0-9])SOD[-_]?323(?![A-Z0-9-])", "SOD-323"),
    (r"(?<![A-Z0-9])(?:DO[-_]?35|DO[-_]?204AH)(?![A-Z0-9-])", "DO-35"),
    (r"(?<![A-Z0-9])(?:DO[-_]?41|DO[-_]?204AL)(?![A-Z0-9-])", "DO-41"),
    (r"(?<![A-Z0-9])(0402|0603|0805|1206|1210)(?![A-Z0-9])", None),
)
_load_dotenv = kicad_lib.load_dotenv


def _search_cache_get(key: str) -> list[dict] | None:
    global _SEARCH_CACHE
    if os.environ.get("PARTS_NO_CACHE") == "1":
        return None
    now = time.time()
    with _SEARCH_CACHE_LOCK:
        if _SEARCH_CACHE is None:
            try:
                _SEARCH_CACHE = json.loads(_SEARCH_CACHE_FILE.read_text(encoding="utf-8")) if _SEARCH_CACHE_FILE.is_file() else {}
            except Exception:
                _SEARCH_CACHE = {}
        entry = _SEARCH_CACHE.get(key)
        if isinstance(entry, dict) and now - float(entry.get("ts", 0.0)) < _SEARCH_CACHE_TTL and isinstance(entry.get("rows"), list):
            return [dict(r) for r in entry["rows"]]
    return None


def _search_cache_put(key: str, rows: list[dict]) -> None:
    global _SEARCH_CACHE
    if not rows or os.environ.get("PARTS_NO_CACHE") == "1":
        return
    with _SEARCH_CACHE_LOCK:
        if _SEARCH_CACHE is None:
            _SEARCH_CACHE = {}
        _SEARCH_CACHE[key] = {"ts": time.time(), "rows": rows}
        try:
            _SEARCH_CACHE_FILE.write_text(json.dumps(_SEARCH_CACHE), encoding="utf-8")
        except OSError:
            pass


def _pace_mouser() -> None:
    global _MOUSER_LAST_TS
    with _MOUSER_PACE_LOCK:
        wait = 2.1 - (time.monotonic() - _MOUSER_LAST_TS)
        if wait > 0:
            time.sleep(wait)
        _MOUSER_LAST_TS = time.monotonic()


def _http_json(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> dict:
    global _TOKEN
    for attempt in range(3):
        try:
            if "api.mouser.com" in url:
                _pace_mouser()
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers={**UA, **(headers or {})}), timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401 and "digikey.com" in url and "/oauth2/token" not in url and attempt == 0:
                with _TOKEN_LOCK:
                    _TOKEN = None
                headers = _dk_headers()
                continue
            if e.code == 429 and "digikey.com" in url:
                raw_ra = (e.headers.get("Retry-After") or "0") if e.headers else "0"
                ra = int(raw_ra) if raw_ra.isdigit() else 0
                if ra > 30:
                    raise RuntimeError(f"DigiKey daily rate limit exceeded (resets {e.headers.get('x-ratelimit-resettime', '?')})") from None
            if e.code == 403 and "api.mouser.com" in url and attempt < 2:
                time.sleep(2.5 * (attempt + 1))
                continue
            if e.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            time.sleep((1.5 if e.code == 429 else 0.5) * (attempt + 1))
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 2:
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
    txt = f"{mounting} {package} {desc}"
    if _THT_RE.search(txt):
        return "tht"
    if _SMT_RE.search(txt):
        return "smt"
    if "panel" in txt.lower():
        return "tht" if "pcb" in txt.lower() else "panel_only"
    return "other"


def _extract_pkg(text: str) -> str:
    for pat, norm in _PKG_PATS:
        if m := re.search(pat, text, re.I):
            return norm or m.group(1).upper().replace("_", "-")
    return ""


def parse_digikey_product(p: dict) -> dict:
    vars_ = p.get("ProductVariations") or []
    in_stk = [v for v in vars_ if int(v.get("QuantityAvailableforPackageType") or 1) > 0] or vars_
    best = min(in_stk, key=lambda v: (int(v.get("MinimumOrderQuantity") or 999999), "Reel" in str((v.get("PackageType") or {}).get("Name", "")))) if in_stk else {}
    pricing = best.get("StandardPricing") or []
    params = {str(x.get("ParameterText") or ""): str(x.get("ValueText") or "") for x in (p.get("Parameters") or [])}
    mounting, desc = params.get("Mounting Type", ""), str((p.get("Description") or {}).get("ProductDescription") or "")
    p1, p2 = params.get("Package / Case", ""), params.get("Supplier Device Package", "")
    pkg = f"{p1} / {p2}" if p1 and p2 and p2 not in p1 else (p1 or p2)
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
    attr_pkg = " ".join(params.get(k, "") for k in ("Package / Case", "Case Code - in", "Mounting Style", "Termination Style") if params.get(k))
    pkg = _extract_pkg(f"{attr_pkg} {cat} {desc} {img}")
    txt = f"{attr_pkg} {cat} {desc}"
    if m := re.search(r"(\d+(?:\.\d+)?)\s*(?:mm)?\s*[xX\u00d7]\s*(\d+(?:\.\d+)?)\s*mm", txt):
        params.setdefault("Size / Dimension", f"{m.group(1)}mm x {m.group(2)}mm")
    if m := re.search(r"(?:LS[\s=:]?|lead\s*spacing\s*)(\d+(?:\.\d+)?)\s*mm", txt, re.I):
        params.setdefault("Lead Spacing", f"({m.group(1)}mm)")
    if re.search(r"(?:2\.54\s*mm|0\.100?\s*(?:\"|in\b))", txt, re.I):
        params.setdefault("Pitch - Mating", '0.100" (2.54mm)')
    low = txt.lower()
    asm = _infer_assembly(f"{cat} {params.get('Mounting Style', '')}", pkg, desc)
    if asm == "other":
        packaging = str(params.get("Packaging") or "").lower()
        tht_hint = any(w in low for w in ("radial", "axial", "through hole", "ammo", "dip", "do-35", "do-41", "to-92", "to-220", "phone", "dc power", "din", "xlr", "potentiometer", "encoder", "led", "header", "socket", "switch", "optocoupler", "film capacitor")) or bool(params.get("Lead Spacing"))
        if (p.get("Reeling") or any(w in packaging for w in ("reel", "cut tape"))) and not tht_hint:
            asm = "smt"
        elif tht_hint or "pcb" in low:
            asm = "tht"
    return {"supplier": "Mouser", "sku": str(p.get("MouserPartNumber") or p.get("ManufacturerPartNumber") or ""), "mpn": str(p.get("ManufacturerPartNumber") or ""), "manufacturer": str(p.get("Manufacturer") or ""), "stock": stock, "unit_price_usd": price, "assembly": asm, "mounting": cat, "package": pkg, "description": desc, "datasheet_url": str(p.get("DataSheetUrl") or ""), "product_url": str(p.get("ProductDetailUrl") or ""), "parameters": params}


def mouser_search(keyword: str, *, part_number: bool = False, min_stock: int = 1, limit: int = 50) -> list[dict]:
    ck = json.dumps(["mouser", "pn" if part_number else "kw", keyword, min_stock, limit], sort_keys=True)
    if (cached := _search_cache_get(ck)) is not None:
        return cached
    key = os.environ.get("MOUSER_API_KEY") or os.environ.get("MOUSER_SEARCH_API_KEY") or ""
    if not key:
        raise RuntimeError("Missing MOUSER_API_KEY")
    if part_number:
        url = f"{MOUSER_PN_URL}?apiKey={urllib.parse.quote(key)}"
        body = {"SearchByPartRequest": {"mouserPartNumber": keyword, "partSearchOptions": "BeginsWith"}}
    else:
        url = f"{MOUSER_KW_URL}?apiKey={urllib.parse.quote(key)}"
        body = {"SearchByKeywordRequest": {"keyword": keyword, "records": min(50, limit), "startingRecord": 0, "searchOptions": "InStock", "searchWithYourSignUpLanguage": "en"}}
    res = _http_json(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "Accept": "application/json"})
    if errs := res.get("Errors"):
        raise RuntimeError(f"Mouser API error: {errs[0]}")
    pts = (res.get("SearchResults") or {}).get("Parts") or []
    rows = [r for p in pts if (r := parse_mouser_product(p))["stock"] >= min_stock and r["assembly"] in ("smt", "tht")][:limit]
    _search_cache_put(ck, rows)
    return rows


def mouser_batch_partnumbers(mpns: list[str], *, min_stock: int = 1) -> dict[str, list[dict]]:
    """Batch up to 10 pipe-delimited MPN prefixes per Mouser /partnumber call with per-prefix caching."""
    out: dict[str, list[dict]] = {}
    missing: list[str] = []
    for m in dict.fromkeys(x.strip() for x in mpns if x and x.strip()):
        ck = json.dumps(["mouser", "pn_batch", m.upper(), min_stock], sort_keys=True)
        if (cached := _search_cache_get(ck)) is not None:
            out[m] = cached
        else:
            missing.append(m)
    if not missing:
        return out
    key = os.environ.get("MOUSER_API_KEY") or os.environ.get("MOUSER_SEARCH_API_KEY") or ""
    if not key:
        raise RuntimeError("Missing MOUSER_API_KEY")
    url = f"{MOUSER_PN_URL}?apiKey={urllib.parse.quote(key)}"
    for i in range(0, len(missing), 10):
        chunk = missing[i : i + 10]
        body = {"SearchByPartRequest": {"mouserPartNumber": "|".join(chunk), "partSearchOptions": "BeginsWith"}}
        res = _http_json(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "Accept": "application/json"})
        if errs := res.get("Errors"):
            raise RuntimeError(f"Mouser API error: {errs[0]}")
        parsed = [r for p in ((res.get("SearchResults") or {}).get("Parts") or []) if (r := parse_mouser_product(p))["stock"] >= min_stock and r["assembly"] in ("smt", "tht")]
        for pref in chunk:
            pu = pref.upper()
            hits = [r for r in parsed if r["mpn"].upper().startswith(pu) or pu in r["mpn"].upper()]
            out[pref] = hits
            ck = json.dumps(["mouser", "pn_batch", pu, min_stock], sort_keys=True)
            _search_cache_put(ck, hits)
    return out


def _num_val(text: str) -> float | None:
    s = str(text).replace(",", "").replace(" ", "").replace("µ", "u").replace("μ", "u")
    m = re.match(r"^([-+]?\d+(?:\.\d+)?)([pPnNuUmMkKgG]?)[a-zA-ZΩ]*", s)
    if not m:
        return None
    u = m.group(2)
    scale = {
        "p": 1e-12, "P": 1e-12, "n": 1e-9, "N": 1e-9, "u": 1e-6, "U": 1e-6,
        "m": 1e-3, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "g": 1e9, "G": 1e9,
    }[u]
    return float(m.group(1)) * scale


def match_parametric_filters(avail: list[dict], want: dict[str, str]) -> list[dict]:
    out = []
    for k, v in want.items():
        pf = next((x for x in avail if str(x.get("ParameterName") or "").lower() == k.lower()), None) or next((x for x in avail if k.lower() in str(x.get("ParameterName") or "").lower()), None)
        if not pf:
            raise ValueError(f"param {k!r} not in {[x.get('ParameterName') for x in avail[:10]]}")
        fvs = pf.get("FilterValues") or []
        if v.startswith((">=", "<=")):
            op, thresh = v[:2], _num_val(v[2:])
            pairs = [(n, str(fv["ValueId"])) for fv in fvs if (n := _num_val(str(fv.get("ValueName") or ""))) is not None and thresh is not None and (n >= thresh if op == ">=" else n <= thresh)]
            pairs.sort(key=lambda x: x[0], reverse=(op == "<="))
            ids = [{"Id": vid} for _, vid in pairs[:12]]
        else:
            norm = v.replace(" ", "").replace("µ", "u").replace("μ", "u").lstrip("±").lower()
            if norm[:1].isdigit():
                ids = [{"Id": str(fv["ValueId"])} for fv in fvs if str(fv.get("ValueName") or "").replace(" ", "").replace("µ", "u").replace("μ", "u").lstrip("±").lower() == norm][:12]
            else:
                ids = [{"Id": str(fv["ValueId"])} for fv in fvs if norm in str(fv.get("ValueName") or "").replace(" ", "").replace("µ", "u").replace("μ", "u").lower()][:12]
        if not ids:
            raise ValueError(f"param {pf['ParameterName']}={v!r} matched none of {[fv.get('ValueName') for fv in fvs[:10]]}")
        out.append({"ParameterId": int(pf["ParameterId"]), "FilterValues": ids})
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
    if pfs:
        with _TOKEN_LOCK:
            _CAT_CACHE[cat_id] = pfs
            _CACHE_FILE.write_text(json.dumps(_CAT_CACHE), encoding="utf-8")
    return pfs


def dk_search(keywords: str, *, cat: str | None = None, params: dict[str, str] | None = None, min_stock: int = 10, sort: str = "stock", limit: int = 5) -> list[dict]:
    ck = json.dumps(["digikey", keywords, cat, params, min_stock, sort, limit], sort_keys=True)
    if (cached := _search_cache_get(ck)) is not None:
        return cached
    cat_id = CATS.get(cat, cat) if cat else None
    if cat and not str(cat_id).isdigit():
        raise ValueError(f"unknown category {cat!r}; valid: {sorted(CATS)}")
    fo: dict = {"MarketPlaceFilter": "ExcludeMarketPlace", "MinimumQuantityAvailable": min_stock, "StatusFilter": [{"Id": "0"}]}
    if params and cat_id:
        fo["ParameterFilterRequest"] = {"CategoryFilter": {"Id": str(cat_id)}, "ParameterFilters": match_parametric_filters(_get_cat_filters(str(cat_id)), params)}
    elif cat_id:
        fo["CategoryFilter"] = [{"Id": str(cat_id)}]
    sort_opt = {"Field": "Price", "SortOrder": "Ascending"} if sort == "price" else {"Field": "QuantityAvailable", "SortOrder": "Descending"}
    res = _http_json(DK_URL, data=json.dumps({"Keywords": keywords, "Limit": limit, "FilterOptionsRequest": fo, "SortOptions": sort_opt}).encode(), headers=_dk_headers())
    rows = [r for p in (res.get("Products") or []) if (r := parse_digikey_product(p))["stock"] >= min_stock][:limit]
    _search_cache_put(ck, rows)
    return rows


def _unwrap_pdf_url(url: str) -> str:
    url = f"https:{url}" if url.startswith("//") else url
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        for k in ("gotoUrl", "gotourl", "url"):
            vals = qs.get(k)
            if vals and vals[0].startswith(("http://", "https://")):
                return vals[0]
    except Exception:
        pass
    return url


def try_download_pdf(url: str, dest_dir: pathlib.Path, mpn: str) -> str | None:
    safe = kicad_lib.safe_name(mpn)
    fname = f"{safe}.pdf"
    use_cache = os.environ.get("PARTS_NO_CACHE") != "1"
    cached = _PDF_CACHE_DIR / fname
    if use_cache and cached.is_file():
        try:
            raw = cached.read_bytes()
            if raw.startswith(b"%PDF-"):
                dest_dir.mkdir(parents=True, exist_ok=True)
                (dest_dir / fname).write_bytes(raw)
                return fname
        except OSError:
            pass
    if not url:
        return None
    target_url = _unwrap_pdf_url(url)
    try:
        with urllib.request.urlopen(urllib.request.Request(target_url, headers=UA), timeout=4) as r:
            ctype = str(r.headers.get("Content-Type") or "").lower() if r.headers else ""
            if "text/html" in ctype:
                return None
            data = r.read()
        if data.startswith(b"%PDF-"):
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / fname).write_bytes(data)
            if use_cache:
                try:
                    _PDF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    cached.write_bytes(data)
                except OSError:
                    pass
            return fname
    except Exception:
        pass
    return None


def _norm_r(val: str) -> str:
    s = str(val).strip().replace("Ω", "").replace("Ohms", "").replace("Ohm", "").replace(" ", "")
    if m := re.match(r"^(\d+)([rRkKmM])(\d+)$", s):
        n = float(f"{m.group(1)}.{m.group(3)}") * _R_UNIT_SCALE[m.group(2)]
    elif m := re.match(r"^([0-9.]+)([rRkKmM]?)$", s):
        n = float(m.group(1)) * _R_UNIT_SCALE.get(m.group(2), 1.0)
    else:
        return str(val)
    if n >= 1e6:
        return f"{n / 1e6:g} MOhms"
    if n >= 1e3:
        return f"{n / 1e3:g} kOhms"
    if 0 < n < 1.0:
        return f"{n * 1e3:g} mOhms"
    return f"{n:g} Ohms"


def _norm_c(val: str) -> str:
    m = re.match(r"^\s*([0-9.]+)\s*([pPnNuUµμ]?)[fF]?$", str(val).strip())
    if not m:
        return str(val)
    n, u = float(m.group(1)), m.group(2).lower()
    if u == "n":
        return f"{n * 1000:g}pF" if n < 10 else f"{n / 1000:g}uF"
    return f"{n:g}{'u' if u in ('µ', 'μ') else u}F"


_R_UNIT_SCALE = {"m": 1e-3, "r": 1.0, "R": 1.0, "k": 1e3, "K": 1e3, "M": 1e6}


def _extract_r_vals(desc: str, mpn: str = "", *, is_pot: bool = False) -> list[float]:
    vals: list[float] = []
    for m in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:,\d+)*(?:\.\d+)?)\s*([rRkKmM])?\s*(?:[Oo][Hh][Mm][Ss]?|\u03a9)\b", desc):
        vals.append(float(m.group(1).replace(",", "")) * _R_UNIT_SCALE.get(m.group(2) or "", 1.0))
    for m in re.finditer(r"(?<![A-Za-z0-9.])(\d+)([rRkKmM])(\d+)(?![A-Za-z0-9.])", desc):
        vals.append(float(f"{m.group(1)}.{m.group(3)}") * _R_UNIT_SCALE.get(m.group(2), 1.0))
    for m in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(R|r|K|k|M)(?![A-Za-z0-9./])", desc):
        vals.append(float(m.group(1)) * _R_UNIT_SCALE[m.group(2)])
    if is_pot and mpn:
        for m in re.finditer(r"-[ABC](\d{3})(?:[^0-9]|$)", mpn.upper()):
            d = m.group(1)
            if int(d[2]) <= 7:
                vals.append(float(int(d[:2]) * (10 ** int(d[2]))))
        for m in re.finditer(r"(?:-[ABC]|[ABC]R)(\d+(?:\.\d+)?)(K|M)(?![A-Za-z0-9])", mpn.upper()):
            vals.append(float(m.group(1)) * _R_UNIT_SCALE[m.group(2)])
    return vals


def _extract_c_vals(desc: str) -> list[float]:
    vals: list[float] = []
    for m in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:,\d+)*(?:\.\d+)?)\s*(p|n|u|\u00b5|\u03bc)\s*F\b", desc, re.I):
        if (nv := _num_val(f"{m.group(1)}{m.group(2)}")) is not None:
            vals.append(nv)
    return vals


def _extract_v_vals(desc: str) -> list[float]:
    return [float(m.group(1)) for m in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*V(?:DC|OLTS?)?\b", desc, re.I)]


def _extract_pot_taper(mpn: str, desc: str) -> str | None:
    if m := re.search(r"(?:-(A|B|C)|([ABC])R)(?:\d{3}|\d+(?:\.\d+)?[KM])(?![A-Za-z0-9])", mpn.upper()):
        return m.group(1) or m.group(2)
    dl = desc.lower()
    if any(w in dl for w in ("reverse audio", "anti-log", "antilog")):
        return "C"
    if any(w in dl for w in ("audio", "log")):
        return "A"
    if "linear" in dl:
        return "B"
    return None


def _norm_mount(val: object, default: str = "tht") -> str:
    s = str(val or "").strip().lower()
    if not s:
        return default
    if s in ("smd", "smt", "surface mount", "surface-mount"):
        return "smt"
    if s in ("tht", "th", "through hole", "through-hole", "through_hole"):
        return "tht"
    return s


def _row_v_vals(row: dict) -> list[float]:
    params = row.get("parameters") or {}
    for k in ("Voltage - Rated", "Voltage Rating - DC", "Voltage - Rated (DC)"):
        if pv := params.get(k):
            vs = _extract_v_vals(str(pv))
            if vs:
                return vs
    return _extract_v_vals(str(row.get("description") or ""))


def _row_tol_pct(row: dict) -> float | None:
    params = row.get("parameters") or {}
    for src in (params.get("Tolerance"), row.get("description")):
        if not src:
            continue
        for m in re.finditer(r"±?\s*(\d+(?:\.\d+)?)\s*%", str(src)):
            val = float(m.group(1))
            if 0.0 < val <= 25.0:
                return val
    return None


def _candidate_error(row: dict, cspec: dict | None, spec: dict | None = None) -> str | None:
    """Single supplier-agnostic electrical & mechanical eligibility validator."""
    spec = spec or {}
    params = row.get("parameters") or {}
    desc = str(row.get("description") or "")
    pkg = str(row.get("package") or "")
    mpn = str(row.get("mpn") or "")
    mpn_u = mpn.upper()
    t = str((cspec or {}).get("type") or "").lower()
    desc_l = f"{row.get('mounting', '')} {desc}".lower()

    asm = str(row.get("assembly") or "").lower()
    if asm and not kicad_lib.is_virtual_part(row) and asm not in ("smt", "tht"):
        return f"non-board assembly {asm!r}"

    if spec.get("single_led") or t == "led":
        color = str(params.get("Color") or "")
        txt = f"{params.get('Configuration', '')} {pkg} {desc}".lower()
        if "," in color or any(k in txt for k in ("3 lead", "4 lead", "tri-lead", "bi-color", "bicolor", "rgb", "common cathode", "common anode", "independent")):
            return "multi-color/multi-die LED"

    if t == "resistor" and any(k in desc_l for k in ("thermistor", "ntc", "ptc", "varistor", "array", "network", "potentiometer", "trimmer")):
        return "not a standard fixed resistor"

    if t == "pot":
        if any(k in desc_l for k in ("dual gang", "dual-gang", "double", "stereo", "slide", "trimmer", "trimpot", "multiturn", "multi-turn", "solder lug", "3600 degree", "precision")):
            return "unsupported pot style"
        if re.match(r"^(?:P09[2-6]|PTD90[2-8])", mpn_u):
            return "multi-gang pot MPN"
        want_horiz = str((cspec or {}).get("orientation") or "").lower() == "horizontal" or "horizontal" in str((cspec or {}).get("mount") or "").lower()
        if not want_horiz and (re.match(r"^(?:PTV09A-[2378]|P091[NSMBPCT])", mpn_u) or mpn_u.startswith(("RV09AF-20", "RD901F-20")) or any(w in desc_l for w in ("right angle", "horizontal"))):
            return "horizontal/right-angle pot for vertical spec"
        if cspec and cspec.get("taper"):
            tl = str(cspec["taper"]).lower()
            want_t = "C" if any(w in tl for w in ("reverse", "anti")) else ("A" if any(w in tl for w in ("log", "audio")) else "B")
            got_t = _extract_pot_taper(mpn, f"{params.get('Taper', '')} {desc}")
            if got_t and got_t != want_t:
                return f"pot taper {got_t} != {want_t}"

    if cspec and cspec.get("pkg"):
        raw_want_pkg = str(cspec["pkg"])
        want_std = _extract_pkg(raw_want_pkg)
        want_pkg = want_std or raw_want_pkg.upper()
        got_pkg = _extract_pkg(pkg) or _extract_pkg(str(params.get("Package / Case") or ""))
        if got_pkg and want_pkg and got_pkg != want_pkg:
            return f"package {got_pkg} != {want_pkg}"
        if want_std and got_pkg != want_std:
            return f"missing/unrecognized package for {want_std}"

    if cspec and cspec.get("mount") and asm in ("smt", "tht"):
        want_m = _norm_mount(cspec["mount"], "")
        if want_m in ("smt", "tht") and asm != want_m:
            return f"mount {asm} != {want_m}"

    if t == "rj45" and any(k in f"{mpn} {desc}".lower() for k in ("magnetic", "transformer", "poe", "10/100", "1000base", "led")):
        return "RJ45 has magnetics/LED"

    if spec.get("cat") == "header" or t == "header":
        want_rows = str((spec.get("params") or {}).get("Number of Rows") or (cspec or {}).get("rows") or "1").strip()
        want_pos = str((spec.get("params") or {}).get("Number of Positions") or (cspec or {}).get("positions") or "").strip()
        got_rows = str(params.get("Number of Rows") or "").strip()
        got_pos = str(params.get("Number of Positions") or "").strip()
        if want_rows and got_rows and got_rows != want_rows:
            return f"header rows {got_rows} != {want_rows}"
        if want_pos and got_pos and got_pos != want_pos:
            return f"header positions {got_pos} != {want_pos}"
        if want_rows == "1" and (any(w in desc.lower() for w in ("dual row", "double row", "2x")) or re.search(r"\bdr\b", desc, re.I)):
            return "dual-row header for 1-row spec"
        if want_pos and not got_pos:
            pm = re.search(r"(?<![A-Za-z0-9])(\d+)\s*(?:pos(?:ition)?s?|pins?|p\b|way)", desc, re.I)
            if pm and pm.group(1) != want_pos:
                return f"header positions {pm.group(1)} != {want_pos}"

    if cspec:
        if t == "cap_elec":
            mnt = _norm_mount(cspec.get("mount"), "tht")
            if mnt != "axial" and "axial" in desc_l:
                return "axial electrolytic for radial/SMT spec"
            if mnt != "smt" and any(w in desc_l for w in ("mlcc", "ceramic", "tantalum", "film", "smd", "surface mount")):
                return "non-electrolytic/SMD cap for THT cap_elec"
        if t == "cap_film" and "film" not in desc_l:
            return "non-film cap for cap_film"
        if t == "cap_cer" and cspec.get("dielectric"):
            wd = str(cspec["dielectric"]).upper().replace("0", "0")
            dtxt = f"{params.get('Temperature Coefficient', '')} {desc}".upper()
            if wd in ("C0G", "COG", "NP0", "NPO"):
                if not any(k in dtxt for k in ("C0G", "COG", "NP0", "NPO")):
                    return f"dielectric mismatch (need C0G/NP0)"
            elif wd == "X7R":
                if "X7R" not in dtxt:
                    return "dielectric mismatch (need X7R)"
            elif wd == "X5R":
                if not any(k in dtxt for k in ("X5R", "X7R")):
                    return "dielectric mismatch (need X5R/X7R)"
        if t in ("cap_cer", "cap_elec", "cap_film") and cspec.get("v"):
            vs = _row_v_vals(row)
            want_v = float(cspec["v"])
            if not vs or max(vs) < want_v:
                return f"voltage rating {vs} < {want_v:g}V"
            if t == "cap_elec" and want_v <= 50.0 and min(vs) > max(want_v * 4.0, 63.0):
                return f"oversized electrolytic voltage {min(vs):g}V for {want_v:g}V spec"
        if t in ("resistor", "pot", "cap_cer", "cap_elec", "cap_film") and cspec.get("value"):
            want_v = _num_val(_norm_r(cspec["value"]) if t in ("resistor", "pot") else _norm_c(cspec["value"]))
            if want_v is not None:
                if t in ("resistor", "pot"):
                    pv = params.get("Resistance")
                    found = [_num_val(str(pv))] if (pv and _num_val(str(pv)) is not None) else []
                    if not found:
                        found = _extract_r_vals(desc, mpn, is_pot=(t == "pot"))
                else:
                    pv = params.get("Capacitance")
                    found = [_num_val(str(pv))] if (pv and _num_val(str(pv)) is not None) else []
                    if not found:
                        found = _extract_c_vals(desc)
                if want_v == 0.0:
                    if not any(v == 0.0 for v in found):
                        return f"value mismatch (need 0R, got {found})"
                elif want_v > 0:
                    if not found or not any(abs(v - want_v) / want_v <= 0.02 for v in found):
                        return f"value mismatch (need {cspec['value']}, got {found})"
                if t == "resistor" and want_v > 0.0:
                    tm = re.search(r"(\d+(?:\.\d+)?)", str(cspec.get("tol") or "1%"))
                    want_tol = float(tm.group(1)) if tm else 1.0
                    got_tol = _row_tol_pct(row)
                    if got_tol is None or got_tol > want_tol + 1e-6:
                        return f"tolerance {got_tol}% exceeds required {want_tol:g}%"
        if t == "ldo" and cspec.get("part"):
            want_ldo = kicad_lib.parse_ldo_spec(str(cspec["part"]))
            if want_ldo is not None:
                wv, wfixed = want_ldo
                oc = str(params.get("Output Configuration") or "").lower()
                if wfixed:
                    if "adjustable" in oc or "ADJ" in f"{mpn} {desc}".upper():
                        return f"adjustable LDO for fixed {wv:g}V spec"
                    p_vout = params.get("Voltage - Output (Min/Fixed)")
                    if p_vout and (gv := _num_val(str(p_vout))) is not None:
                        if abs(abs(gv) - abs(wv)) > 0.15:
                            return f"LDO output {gv:g}V != {wv:g}V"
                    else:
                        got_ldo = kicad_lib.parse_ldo_spec(f"{mpn} {desc}")
                        if got_ldo is not None and got_ldo[1] and abs(got_ldo[0] - wv) > 0.15:
                            return f"LDO output {got_ldo[0]:g}V != {wv:g}V"
    return None


def _ok_candidate(row: dict, spec: dict, cspec: dict | None = None) -> bool:
    return _candidate_error(row, cspec, spec) is None


def resolve_specs(project_dir: pathlib.Path, specs: list[dict], *, supplier: str | None = None, reset_parts: bool = False) -> tuple[list[dict], list[str], float]:
    sup = (supplier or os.environ.get("PARTS_SUPPLIER") or "digikey").lower()
    t0 = time.monotonic()

    pn_cache: dict[str, list[dict]] = {}
    if sup == "mouser":
        prefixes = [str(s["pn_prefix"]) for s in specs if s.get("pn_prefix")]
        if prefixes:
            try:
                pn_cache = mouser_batch_partnumbers(prefixes, min_stock=1)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                pn_cache = {}

    def one(spec: dict) -> dict:
        cspec = spec.get("_cspec")
        if spec.get("module"):
            n = str(spec["module"])
            return {"mpn": n, "manufacturer": n, "supplier": "module", "sku": n, "assembly": "module", "stock": 1, "unit_price_usd": 0.0, "description": str(spec.get("role") or ""), "footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom"}
        if spec.get("pcb_feature") == "API500_Edge_15pin":
            return {"mpn": "API500_Edge_15pin", "manufacturer": "PCB", "supplier": "pcb_feature", "sku": "PCB_EDGE_500", "assembly": "pcb_feature", "stock": 1, "unit_price_usd": 0.0, "description": "API 500-series 15-pin 0.156in card-edge gold fingers", "footprint": "local:API500_Edge_15pin", "model_3d": None, "pin_map": {str(i): str(i) for i in range(1, 16)}, "hydration": "custom_ready"}
        if sup == "mouser":
            rows = []
            if pref := spec.get("pn_prefix"):
                rows = [r for r in pn_cache.get(str(pref), []) if _ok_candidate(r, spec, cspec)]
            if not rows:
                rows = mouser_search(str(spec.get("mpn") or spec.get("q") or ""), part_number=bool(spec.get("mpn")), min_stock=int(spec.get("min_stock", 1)), limit=50)
                rows = [r for r in rows if _ok_candidate(r, spec, cspec)]
        else:
            rows = dk_search(str(spec.get("mpn") or spec.get("q") or ""), cat=spec.get("cat"), params=spec.get("params"), min_stock=int(spec.get("min_stock", 10 if not spec.get("mpn") else 1)), sort=str(spec.get("sort") or "stock"), limit=30)
            rows = [r for r in rows if _ok_candidate(r, spec, cspec)]
        if not rows:
            raise ValueError(f"0 matching in-stock {sup} hits for {spec}")
        scored = [(kicad_lib.hydrate_part(r, cspec), r) for r in rows]
        def _rank(x: tuple[dict, dict]) -> tuple:
            h, r = x
            u = str(r.get("datasheet_url") or "")
            non_mouser_url = bool(u) and "www.mouser.com/" not in u.lower()
            v_pref = 0.0
            if cspec and cspec.get("v") and str(cspec.get("type") or "").lower() in ("cap_cer", "cap_elec", "cap_film"):
                wv = float(cspec["v"])
                v_pref = -min((v - wv for v in _row_v_vals(r) if v >= wv), default=0.0)
            return (h["tier"], not bool(h.get("hydration_error")), v_pref, non_mouser_url, bool(u), r["stock"], -r["unit_price_usd"])
        scored.sort(key=_rank, reverse=True)
        hyd, pick = scored[0]
        t = str((cspec or {}).get("type") or "").lower()
        is_active = bool(kicad_lib.PART_TYPES.get(t, {}).get("active_ic"))
        if hyd["tier"] >= 2:
            pick.update({"footprint": hyd["footprint"], "model_3d": hyd["model_3d"], "pin_map": hyd["pin_map"], "hydration": hyd["hydration"]})
            u = str(pick.get("datasheet_url") or "")
            if is_active or (u and "www.mouser.com/" not in u.lower()):
                pick["datasheet"] = try_download_pdf(u, project_dir / "datasheets", pick["mpn"])
            else:
                pick["datasheet"] = None
            return pick
        # tier == 0: prefer surfacing an explicit stock pin_map hydration_error over fake PDF errors
        err_hit = next(((h, r) for h, r in scored if h.get("hydration_error")), None)
        if err_hit:
            eh, er = err_hit
            er.update({"footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "hydration_error": eh["hydration_error"], "datasheet": None})
            return er
        # Otherwise try downloading a real local %PDF- (or cached PDF) across top tier=0 candidates
        for ch, cr in scored[:5]:
            if dl := try_download_pdf(str(cr.get("datasheet_url") or ""), project_dir / "datasheets", cr["mpn"]):
                cr.update({"footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "datasheet": dl})
                return cr
        pick.update({"footprint": None, "model_3d": None, "pin_map": None, "hydration": "custom", "datasheet": None})
        return pick

    added, errors = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2 if sup == "mouser" else 3) as pool:
        futs = [(spec, pool.submit(one, spec)) for spec in specs]
        for spec, fut in futs:
            try:
                added.append(fut.result())
            except Exception as exc:
                errors.append(f"{spec}: {exc}")
    dt = round(time.monotonic() - t0, 2)
    pj = project_dir / "parts.json"
    data = {"parts": {}} if reset_parts or not pj.is_file() else json.loads(pj.read_text(encoding="utf-8"))
    for item in added:
        data["parts"][item["mpn"]] = item
    data["unresolved"] = errors
    data["det_sec"] = dt if reset_parts else round(float(data.get("det_sec") or 0.0) + dt, 2)
    pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return added, errors, dt


def spec_to_digikey(spec: dict) -> dict:
    """Translate a supplier-agnostic engineering part spec into an exact DigiKey v4 query."""
    t = str(spec.get("type") or "").lower()
    if t == "module":
        return {"module": str(spec.get("part") or spec.get("name") or "Module"), "role": str(spec.get("role") or "")}
    if t == "card_edge_500":
        return {"pcb_feature": "API500_Edge_15pin"}
    pkg, mnt = str(spec.get("pkg") or "0805"), _norm_mount(spec.get("mount"), "tht")
    mnt_dk = "Surface Mount" if mnt == "smt" else "Through Hole"
    if t == "resistor":
        r_str = _norm_r(spec["value"])
        pm = {"Resistance": r_str}
        if (_num_val(r_str) or 0.0) > 0.0:
            pm["Tolerance"] = str(spec.get("tol") or "1%")
        return {"cat": "resistor", "q": pkg, "params": pm}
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
        tl = str(spec.get("taper") or "").lower()
        taper = "Logarithmic" if any(w in tl for w in ("log", "audio")) else "Linear"
        return {"cat": "pot", "q": f"{spec.get('size', '9mm')} {spec['value']}", "params": {"Taper": taper, "Mounting Type": "Through Hole"}}
    if t in ("opamp", "ldo", "dac", "opto", "diode", "ic"):
        part = str(spec.get("part") or "")
        raw_pkg = str(spec.get("pkg") or "").strip()
        dk_pkg = (_extract_pkg(raw_pkg) or raw_pkg) if raw_pkg else ""
        return {"cat": t if t in CATS else None, "q": f"{part} {dk_pkg}".strip(), "min_stock": 1}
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
    if t == "rj45":
        return {"q": f"RJ45 8P8C modular jack {'SMT' if mnt == 'smt' else 'through hole'}"}
    if t == "toggle":
        return {"cat": "toggle", "q": str(spec.get("poles") or "SPDT"), "params": {"Mounting Type": "Through Hole"}}
    if t == "tactile":
        return {"cat": "tactile", "q": "tactile", "params": {"Mounting Type": mnt_dk}}
    if t == "footswitch":
        return {"cat": "pushbutton", "q": "3PDT", "params": {"Mounting Type": "Through Hole"}}
    if t == "encoder":
        return {"cat": "encoder", "q": str(spec.get("part") or "EC11"), "params": {"Mounting Type": "Through Hole"}}
    if t == "header":
        pos, rows = int(spec.get("positions", 10)), int(spec.get("rows", 1))
        return {"cat": "header", "q": f"{pos} pos 2.54mm", "params": {"Mounting Type": mnt_dk, "Number of Positions": str(pos), "Number of Rows": str(rows)}}
    raise ValueError(f"unknown part type {t!r}")


def spec_to_mouser(spec: dict) -> dict:
    """Translate a supplier-agnostic engineering part spec into a Mouser API v1 query."""
    t = str(spec.get("type") or "").lower()
    if t == "module":
        return {"module": str(spec.get("part") or spec.get("name") or "Module"), "role": str(spec.get("role") or "")}
    if t == "card_edge_500":
        return {"pcb_feature": "API500_Edge_15pin"}
    pkg, mnt = str(spec.get("pkg") or "0805"), _norm_mount(spec.get("mount"), "tht")
    if t == "resistor":
        return {"q": f"{_norm_r(spec['value'])} {spec.get('tol', '1%')} {pkg} thick film resistor"}
    if t == "cap_cer":
        return {"q": f"{_norm_c(spec['value'])} {spec.get('v', 25)}V {spec.get('dielectric', 'X7R')} {pkg} MLCC"}
    if t == "cap_elec":
        q_v = max(int(float(spec.get("v", 25))), 25)
        return {"q": f"{_norm_c(spec['value'])} {q_v}V radial electrolytic capacitor"}
    if t == "cap_film":
        return {"q": f"{_norm_c(spec['value'])} {spec.get('v', 50)}V 5mm film capacitor"}
    if t == "pot":
        is_log = any(w in str(spec.get("taper") or "").lower() for w in ("log", "audio"))
        return {"q": f"{spec.get('size', '9mm')} {spec['value']} {'audio' if is_log else 'linear'} potentiometer"}
    if t in ("opamp", "ldo", "dac", "opto", "diode", "ic"):
        part = str(spec.get("part") or "").strip()
        q = {"q": f"{part} {spec.get('pkg', '')}".strip()}
        if part:
            q["pn_prefix"] = part
        return q
    if t == "led":
        return {"q": f"Standard LEDs Through Hole {spec.get('color', 'red')} {spec.get('pkg', '3mm')}" if mnt != "smt" else f"{spec.get('color', 'red')} {pkg} SMD LED", "single_led": True}
    if t == "ferrite":
        return {"q": f"{spec.get('value', '600')} ohm {pkg} ferrite bead"}
    if t == "jack_1_4":
        pref = "NMJ4" if str(spec.get("poles", "mono")).lower() == "mono" else "NMJ6"
        return {"q": pref, "pn_prefix": pref}
    if t == "jack_3_5":
        return {"q": "SJ1-3523N", "pn_prefix": "SJ1-3523N"}
    if t == "dc_jack":
        return {"q": "PJ-102AH", "pn_prefix": "PJ-102AH"}
    if t == "xlr":
        pref = "NC3FAH" if str(spec.get("gender", "female")).lower() == "female" else "NC3MAH"
        return {"q": f"Neutrik {pref}", "pn_prefix": pref}
    if t == "midi_din":
        return {"q": "5 pin DIN PCB jack"}
    if t == "rj45":
        return {"q": "RJ45 8P8C right angle SMT unshielded" if mnt == "smt" else "RJ45 8P8C PCB jack"}
    if t == "toggle":
        return {"q": f"{spec.get('poles', 'SPDT')} PCB toggle switch"}
    if t == "tactile":
        return {"q": "6mm tactile switch through hole" if mnt != "smt" else "tactile switch SMD"}
    if t == "footswitch":
        return {"q": "3PDT pushbutton switch PCB"}
    if t == "encoder":
        part = str(spec.get("part") or "").strip()
        if part and part.upper() != "EC11":
            return {"q": f"{part} encoder", "pn_prefix": part}
        return {"q": "Bourns PEC11R switch", "pn_prefix": "PEC11R"}
    if t == "header":
        pos, rows = int(spec.get("positions", 10)), int(spec.get("rows", 1))
        if mnt == "smt":
            return {"cat": "header", "q": f"{pos} position {rows} row 2.54mm SMD vertical male pin header", "params": {"Number of Positions": str(pos), "Number of Rows": str(rows)}}
        return {"cat": "header", "q": f"{pos} position {rows} row 2.54mm header socket", "params": {"Number of Positions": str(pos), "Number of Rows": str(rows)}}
    raise ValueError(f"unknown part type {t!r}")


def resolve_circuit(project_dir: pathlib.Path, *, supplier: str | None = None) -> tuple[list[dict], list[str], float]:
    sup = (supplier or os.environ.get("PARTS_SUPPLIER") or "digikey").lower()
    cj = project_dir / "circuit.json"
    circuit = json.loads(cj.read_text(encoding="utf-8"))
    pj = project_dir / "parts.json"
    prior_custom: dict[str, dict] = {}
    if pj.is_file():
        try:
            for p_mpn, p_info in (json.loads(pj.read_text(encoding="utf-8")).get("parts") or {}).items():
                if p_info.get("hydration") == "custom_ready" and p_info.get("footprint") and p_info.get("pin_map"):
                    prior_custom[p_mpn] = p_info
        except Exception:
            pass

    groups: dict[str, tuple[dict, dict, list[str]]] = {}
    for ref, spec in (circuit.get("parts") or {}).items():
        q = spec_to_mouser(spec) if sup == "mouser" else spec_to_digikey(spec)
        canon = {k: v for k, v in spec.items() if k != "pins"}
        key = json.dumps(canon, sort_keys=True)
        if key not in groups:
            groups[key] = (q, {**spec, "pins": dict(spec.get("pins") or {})}, [ref])
        else:
            groups[key][1]["pins"].update(spec.get("pins") or {})
            groups[key][2].append(ref)
    group_list = list(groups.values())
    unique = [{**q, "_cspec": cspec} for q, cspec, _ in group_list]
    added, errors, dt = resolve_specs(project_dir, unique, supplier=sup, reset_parts=True)
    data = json.loads(pj.read_text(encoding="utf-8"))
    data["circuit_sha256"] = kicad_lib.file_sha256(cj)
    if added:
        merged: dict[str, dict] = {}
        pair_iter = zip(added, group_list) if len(added) == len(group_list) else ((it, (None, None, [])) for it in added)
        for item, (_, cspec_g, refs) in pair_iter:
            mpn = item["mpn"]
            if mpn in prior_custom and not item.get("footprint"):
                prev = prior_custom[mpn]
                fp_ref = str(prev.get("footprint") or "")
                if fp_ref.startswith("local:") and (project_dir / "board" / "local.pretty" / f"{fp_ref.split(':', 1)[1]}.kicad_mod").is_file():
                    need_pins = list((cspec_g or {}).get("pins") or {})
                    if all(p in (prev.get("pin_map") or {}) for p in need_pins):
                        for k in ("footprint", "model_3d", "pin_map", "datasheet", "hydration"):
                            if prev.get(k) is not None:
                                item[k] = prev[k]
                        item.pop("hydration_error", None)
            if mpn in merged:
                merged[mpn]["refs"] = sorted(set(merged[mpn]["refs"]) | set(refs))
                merged[mpn]["qty"] = len(merged[mpn]["refs"])
                if item.get("pin_map") and merged[mpn].get("pin_map"):
                    merged[mpn]["pin_map"].update(item["pin_map"])
            else:
                merged[mpn] = {**item, "refs": sorted(refs), "qty": len(refs)}
        data["parts"] = merged
    pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return added, errors, dt


def check_project(project_dir: pathlib.Path) -> tuple[bool, str]:
    pj = project_dir / "parts.json"
    if not pj.is_file():
        return False, "missing parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    if unres := data.get("unresolved") or []:
        return False, f"{len(unres)} unresolved spec(s): {unres[0]}"
    parts = data.get("parts", {})
    if not parts:
        return False, "parts.json has no parts"
    cj = project_dir / "circuit.json"
    cparts = (json.loads(cj.read_text(encoding="utf-8")).get("parts") or {}) if cj.is_file() else {}
    errors: list[str] = []
    if cj.is_file():
        want_sha = kicad_lib.file_sha256(cj)
        if data.get("circuit_sha256") != want_sha:
            errors.append("parts.json circuit_sha256 does not match circuit.json (stale parts selection)")
    covered: set[str] = set()
    for mpn, p in parts.items():
        for k in ("manufacturer", "supplier", "sku", "assembly"):
            if p.get(k) in (None, ""):
                errors.append(f"{mpn}: missing {k}")
        if p.get("assembly") not in ("smt", "tht", "module", "pcb_feature"):
            errors.append(f"{mpn}: invalid assembly {p.get('assembly')!r} (need smt, tht, module, or pcb_feature)")
        if p.get("footprint") and not p.get("pin_map"):
            errors.append(f"{mpn}: has footprint {p['footprint']} but missing pin_map")
        if p.get("pin_map"):
            pm = p["pin_map"]
            if isinstance(pm, dict):
                targets = [str(v) for v in pm.values()]
                if len(targets) != len(set(targets)):
                    errors.append(f"{mpn}: pin_map maps multiple pins to the same pad: {pm}")
        refs = p.get("refs") or []
        dup_refs = sorted(set(refs) & covered)
        if dup_refs:
            errors.append(f"{mpn}: duplicate ref ownership {dup_refs}")
        if not kicad_lib.is_virtual_part(p):
            if int(p.get("stock") or 0) <= 0:
                errors.append(f"{mpn}: stock <= 0")
            ptype = str((cparts.get(refs[0]) or {}).get("type") or "").lower() if refs else None
            ok_b, msg_b = kicad_lib.is_buildable(p, project_dir, part_type=ptype)
            if not ok_b:
                errors.append(f"{mpn}: {msg_b}")
            for ref in refs:
                if ref in cparts:
                    if cerr := _candidate_error(p, cparts[ref]):
                        errors.append(f"{mpn} ({ref}): {cerr}")
        covered.update(refs)
    if cj.is_file():
        missing_refs = sorted(set(cparts.keys()) - covered)
        if missing_refs:
            errors.append(f"refs missing from parts.json: {missing_refs}")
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
