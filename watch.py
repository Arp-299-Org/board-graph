#!/usr/bin/env python3
"""Minimal, zero-stale observability dashboard: OS process truth + hash/lineage-verified circuit truth."""
from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import http.server
import json
import mimetypes
import os
import pathlib
import re
import sys
import time
import urllib.parse
import zipfile

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _mtime(p: pathlib.Path | None) -> float:
    return p.stat().st_mtime if p and p.is_file() else 0.0


def _read_json(p: pathlib.Path) -> dict | None:
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _read_csv_rows(p: pathlib.Path) -> tuple[list[str], list[list[str]]]:
    if not p.is_file():
        return [], []
    with p.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    return (rows[0], rows[1:]) if rows else ([], [])


def _drc_summary(p: pathlib.Path) -> dict | None:
    data = _read_json(p)
    return kicad_lib.eval_drc_dict(data, allow_unconnected=False) if data else None


_LOG_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\]\s*(.*)$")
_DONE_DUR_RE = re.compile(r"\bsaved in (\d+(?:\.\d+)?)s\b")
_LLM_TOT_RE = re.compile(r"\bllm_total=(\d+(?:\.\d+)?)s\b")
_DET_TOT_RE = re.compile(r"\bdet_total=(\d+(?:\.\d+)?)s\b")


def _parse_log_ts(line: str) -> tuple[float | None, str]:
    m = _LOG_TS_RE.match(line)
    if not m:
        return None, line
    ts = datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    return ts, m.group(2)


def _parse_run_timing(lines_chrono: list[str], proc_state: str, started_at: float) -> dict:
    start_idx: int | None = None
    for i in range(len(lines_chrono) - 1, -1, -1):
        _, msg = _parse_log_ts(lines_chrono[i])
        if msg == "START" or msg.startswith("START "):
            start_idx = i
            break
    run_lines = lines_chrono[start_idx:] if start_idx is not None else []
    log_start_ts = _parse_log_ts(run_lines[0])[0] if run_lines else None

    if proc_state == "running":
        start_ts = round(started_at, 3) if started_at > 0 else log_start_ts
        return {"start_ts": start_ts, "end_ts": None, "duration_sec": None, "llm_sec": None, "det_sec": None, "outcome": "running"}

    if not run_lines:
        return {"start_ts": None, "end_ts": None, "duration_sec": None, "llm_sec": None, "det_sec": None, "outcome": "none"}

    end_ts: float | None = None
    duration_sec: float | None = None
    llm_sec: float | None = None
    det_sec: float | None = None
    outcome = "crashed"

    for ln in reversed(run_lines):
        ts, msg = _parse_log_ts(ln)
        if msg == "DONE" or msg.startswith("DONE "):
            outcome = "done"
            end_ts = ts
            md = _DONE_DUR_RE.search(msg)
            if md:
                duration_sec = float(md.group(1))
            elif end_ts is not None and log_start_ts is not None:
                duration_sec = round(max(0.0, end_ts - log_start_ts), 1)
            ml = _LLM_TOT_RE.search(msg)
            if ml:
                llm_sec = float(ml.group(1))
            mt = _DET_TOT_RE.search(msg)
            if mt:
                det_sec = float(mt.group(1))
            break
        if msg == "STOP" or msg.startswith("STOP "):
            outcome = "stop"
            end_ts = ts
            if end_ts is not None and log_start_ts is not None:
                duration_sec = round(max(0.0, end_ts - log_start_ts), 1)
            break

    if outcome == "crashed":
        for ln in reversed(run_lines):
            ts, _ = _parse_log_ts(ln)
            if ts is not None:
                end_ts = ts
                break
        if end_ts is not None and log_start_ts is not None:
            duration_sec = round(max(0.0, end_ts - log_start_ts), 1)

    return {"start_ts": log_start_ts, "end_ts": end_ts, "duration_sec": duration_sec, "llm_sec": llm_sec, "det_sec": det_sec, "outcome": outcome}


def inspect_board(project_dir: pathlib.Path) -> dict:
    project_dir = project_dir.resolve()
    # 1. OS Process Truth (never a proxy)
    pid_file = project_dir / "pipeline.pid"
    pid, proc_state, started_at = None, "idle", 0.0
    if pid_file.is_file():
        try:
            cand = int(pid_file.read_text(encoding="utf-8").strip())
            if _pid_alive(cand):
                pid, proc_state, started_at = cand, "running", _mtime(pid_file)
        except Exception:
            pass

    draft_dir = project_dir / "_draft"
    has_draft = draft_dir.is_dir()
    root = draft_dir if has_draft else project_dir
    scope = "DRAFT" if has_draft else "SAVED"
    rel_prefix = "_draft/" if has_draft else ""

    log_file = project_dir / "pipeline.log"
    lines: list[str] = []
    logs: list[str] = []
    if log_file.is_file():
        lines = [ln for ln in log_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        logs = list(reversed(lines[-200:]))  # newest-first!
    timing = _parse_run_timing(lines, proc_state, started_at)

    # 2. Circuit Truth Chain (mathematically freshness-checked from real file mtimes + SHA-256)
    cj_p = root / "circuit.json"
    pj_p = root / "parts.json"
    sr_p = root / "sim_report.json"
    board_dir = root / "board"
    try:
        pcb_p: pathlib.Path | None = kicad_lib.select_pcb(root)
    except Exception:
        pcb_p = None
    drc_pre_p = board_dir / "renders" / "drc.json"
    drc_rt_p = board_dir / "renders" / "drc_routed.json"
    fab_dir = board_dir / "fab"
    sums_p = fab_dir / "SHA256SUMS.txt"

    mt_cj, mt_pj, mt_sr, mt_pcb = _mtime(cj_p), _mtime(pj_p), _mtime(sr_p), _mtime(pcb_p)
    cj_sha = kicad_lib.file_sha256(cj_p) if cj_p.is_file() else None
    pj_sha = kicad_lib.file_sha256(pj_p) if pj_p.is_file() else None
    cj = _read_json(cj_p)
    pj = _read_json(pj_p)
    sr = _read_json(sr_p)
    pl = _read_json(root / "placement.json")

    # Circuit node
    if not cj_p.is_file():
        st_circuit = {"state": "missing", "detail": "no circuit.json"}
    elif not cj or not cj.get("parts"):
        st_circuit = {"state": "fail", "detail": "invalid/empty circuit.json"}
    else:
        st_circuit = {"state": "verified", "detail": f"{len(cj['parts'])} parts"}

    # Parts node (prefer circuit_sha256 match, fallback to mtime for legacy files)
    pj_stale = (bool(cj_sha and pj and pj.get("circuit_sha256")) and pj.get("circuit_sha256") != cj_sha) or (not (pj or {}).get("circuit_sha256") and mt_pj + 0.05 < mt_cj)
    if not pj_p.is_file() or not pj:
        st_parts = {"state": "missing", "detail": "no parts.json"}
    elif pj_stale:
        st_parts = {"state": "stale", "detail": "older than circuit.json"}
    else:
        unres = pj.get("unresolved") or []
        pmap = pj.get("parts") or {}
        unhyd = [m for m, i in pmap.items() if str(i.get("supplier") or "").lower() not in ("module", "pcb_feature") and (not i.get("footprint") or not i.get("pin_map"))]
        if unres or unhyd:
            st_parts = {"state": "fail", "detail": f"{len(unres)} unresolved, {len(unhyd)} unhydrated"}
        else:
            st_parts = {"state": "verified", "detail": f"{len(pmap)} MPNs hydrated"}

    # Sim node (prefer circuit_sha256 match, fallback to mtime for legacy files)
    sr_stale = (bool(cj_sha and sr and sr.get("circuit_sha256")) and sr.get("circuit_sha256") != cj_sha) or (not (sr or {}).get("circuit_sha256") and mt_sr + 0.05 < mt_cj)
    if not sr_p.is_file() or not sr:
        st_sim = {"state": "missing", "detail": "no sim_report.json"}
    elif sr_stale:
        st_sim = {"state": "stale", "detail": "older than circuit.json"}
    elif sr.get("skipped"):
        st_sim = {"state": "skipped", "detail": "skipped"}
    elif sr.get("ok"):
        st_sim = {"state": "verified", "detail": f"ok ({sr.get('det_sim_sec', 0)}s)"}
    else:
        st_sim = {"state": "fail", "detail": "; ".join(sr.get("fails") or ["failed"])[:80]}

    # PCB & Route nodes (prefer SHA-256 lineage match against .kicad_pcb, fallback to mtime)
    drc_pre = _drc_summary(drc_pre_p)
    drc_rt = _drc_summary(drc_rt_p)
    pcb_sha = kicad_lib.file_sha256(pcb_p) if pcb_p and pcb_p.is_file() else None
    rt_raw = _read_json(drc_rt_p)
    rt_fresh = bool(drc_rt and ((pcb_sha and rt_raw and rt_raw.get("pcb_sha256") == pcb_sha) or (not (rt_raw or {}).get("pcb_sha256") and _mtime(drc_rt_p) + 0.05 >= mt_pcb)))
    pre_raw = _read_json(drc_pre_p)
    pre_fresh = bool(drc_pre and ((pcb_sha and pre_raw and pre_raw.get("pcb_sha256") == pcb_sha) or (not (pre_raw or {}).get("pcb_sha256") and _mtime(drc_pre_p) + 0.05 >= mt_pcb)))
    pcb_inputs_stale = (
        (bool(pl and pl.get("circuit_sha256") and cj_sha) and pl.get("circuit_sha256") != cj_sha)
        or (bool(pl and pl.get("parts_sha256") and pj_sha) and pl.get("parts_sha256") != pj_sha)
        or (not (pl or {}).get("circuit_sha256") and mt_pcb + 0.05 < max(mt_cj, mt_pj))
    )
    if not pcb_p:
        st_pcb = {"state": "missing", "detail": "no .kicad_pcb"}
    elif pcb_inputs_stale:
        st_pcb = {"state": "stale", "detail": "older than circuit/parts"}
    elif rt_fresh and not drc_rt["errors"]:
        st_pcb = {"state": "verified", "detail": f"0 err ({drc_rt['warnings']} warn)"}
    elif not drc_pre:
        st_pcb = {"state": "pending", "detail": pcb_p.name}
    elif not pre_fresh:
        st_pcb = {"state": "stale", "detail": "drc.json older than .kicad_pcb"}
    elif drc_pre["errors"]:
        st_pcb = {"state": "fail", "detail": f"{len(drc_pre['errors'])} DRC errors"}
    else:
        st_pcb = {"state": "verified", "detail": f"0 err ({drc_pre['warnings']} warn)"}

    if not drc_rt:
        st_route = {"state": "missing", "detail": "not routed"}
    elif not rt_fresh:
        st_route = {"state": "stale", "detail": "older than .kicad_pcb"}
    elif drc_rt["unconnected"] > 0 or drc_rt["errors"]:
        st_route = {"state": "fail", "detail": f"unconn={drc_rt['unconnected']} err={len(drc_rt['errors'])}"}
    else:
        st_route = {"state": "verified", "detail": "0 unconn, 0 err"}

    # Fab / Order Truth node (cryptographically verified against live disk bytes!)
    bom_hdr, bom_rows, cpl_hdr, cpl_rows, zip_members, sha_lines = [], [], [], [], [], []
    fab_source = "NONE"
    if not sums_p.is_file():
        st_fab = {"state": "missing", "detail": "not packaged"}
    else:
        mt_fab = _mtime(sums_p)
        hash_errs = []
        for ln in sums_p.read_text(encoding="utf-8", errors="replace").splitlines():
            parts_ln = ln.strip().split(None, 1)
            if len(parts_ln) != 2:
                continue
            want_sha, fname = parts_ln[0], parts_ln[1].strip()
            fpath = fab_dir / fname
            if not fpath.is_file():
                hash_errs.append(f"missing {fname}")
            else:
                got_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
                if got_sha != want_sha:
                    hash_errs.append(f"sha mismatch {fname}")
                sha_lines.append({"file": fname, "sha256": want_sha[:12], "ok": got_sha == want_sha})
        boms = sorted(fab_dir.glob("*_BOM.csv"))
        cpls = sorted(fab_dir.glob("*_CPL.csv"))
        zips = sorted(fab_dir.glob("*_gerbers.zip"))
        if boms:
            bom_hdr, bom_rows = _read_csv_rows(boms[0])
            fab_source = f"{rel_prefix}board/fab/{boms[0].name}"
        if cpls:
            cpl_hdr, cpl_rows = _read_csv_rows(cpls[0])
        if zips:
            try:
                with zipfile.ZipFile(zips[0], "r") as zf:
                    zip_members = sorted(zf.namelist())
            except Exception:
                hash_errs.append("corrupt gerbers.zip")
        if hash_errs:
            st_fab = {"state": "fail", "detail": "; ".join(hash_errs)[:80]}
        elif mt_fab + 0.05 < max(mt_cj, mt_pj, mt_pcb):
            st_fab = {"state": "stale", "detail": "older than pcb/parts/circuit"}
        else:
            st_fab = {"state": "verified", "detail": f"BOM={len(bom_rows)} CPL={len(cpl_rows)} SHA256 OK"}

    # Pre-fab fallback view (explicitly labeled PRE-FAB, never disguised as Order Truth)
    if not bom_rows and pj and (pj.get("parts") or {}):
        fab_source = f"PRE-FAB ({rel_prefix}parts.json)"
        bom_hdr = ["MPN", "Refs", "Supplier", "SKU", "Assembly", "Footprint"]
        for mpn, info in (pj.get("parts") or {}).items():
            bom_rows.append([mpn, ", ".join(info.get("refs") or []), info.get("supplier", ""), info.get("sku", ""), info.get("assembly", ""), info.get("footprint") or "custom"])

    # Renders (with mtime_ns so browser only reloads changed images)
    renders = []
    rdir = board_dir / "renders"
    if rdir.is_dir():
        order = ("3d_top.png", "3d_bottom.png", "3d_iso.png", "2d_top.svg")
        for fn in order:
            fp = rdir / fn
            if fp.is_file() and fp.stat().st_size > 0:
                renders.append({"name": fn, "rel": f"{rel_prefix}board/renders/{fn}", "v": fp.stat().st_mtime_ns, "stale": fp.stat().st_mtime + 0.05 < mt_pcb})

    # LLM transcripts (newest turn first; include draft chats when active)
    chats = []
    chat_paths: dict[str, pathlib.Path] = {cp.name: cp for cp in sorted(project_dir.glob("chat_*.txt"))}
    if has_draft:
        for cp in sorted(draft_dir.glob("chat_*.txt")):
            chat_paths.setdefault(cp.name, cp)
    for cname in sorted(chat_paths):
        cp = chat_paths[cname]
        txt = cp.read_text(encoding="utf-8", errors="replace").strip()
        if not txt:
            continue
        turns = [t.strip() for t in txt.split("\n=== [") if t.strip()]
        turns = [("=== [" + t if not t.startswith("=== [") else t) for t in reversed(turns)]
        chats.append({"file": cp.name, "turns": turns[:12]})

    return {
        "id": project_dir.name,
        "path": str(project_dir),
        "proc": {"state": proc_state, "pid": pid, "started_at": started_at, "scope": scope},
        "timing": timing,
        "chain": {"circuit": st_circuit, "parts": st_parts, "sim": st_sim, "pcb": st_pcb, "route": st_route, "fab": st_fab},
        "logs": logs,
        "order": {"source": fab_source, "bom_hdr": bom_hdr, "bom_rows": bom_rows, "cpl_hdr": cpl_hdr, "cpl_rows": cpl_rows, "gerbers": zip_members, "sha": sha_lines},
        "renders": renders,
        "sim_report": sr,
        "drc": {"pre": drc_pre, "routed": drc_rt},
        "chats": chats,
    }


def discover_boards(paths: list[pathlib.Path]) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    seen: set[pathlib.Path] = set()
    for raw in paths:
        p = raw.resolve()
        if not p.is_dir():
            continue
        if any((p / f).exists() for f in ("circuit.json", "pipeline.log", "docs/PRODUCT_TRUTH.md", "parts.json")):
            if p not in seen:
                found.append(p)
                seen.add(p)
        else:
            for child in sorted(p.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and any((child / f).exists() for f in ("circuit.json", "pipeline.log", "docs/PRODUCT_TRUTH.md", "parts.json")):
                    if child not in seen:
                        found.append(child)
                        seen.add(child)
    return found


_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>board-graph live truth</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--bdr:#262b36;--txt:#e6e9ef;--mut:#8b93a7;--ok:#2ecc71;--warn:#f1c40f;--err:#e74c3c;--run:#3498db;--stale:#e67e22}
*{box-sizing:border-box}html,body{height:100%}body{margin:0;background:var(--bg);color:var(--txt);font:12.5px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;display:flex;flex-direction:column;overflow:hidden}
header{display:flex;align-items:center;justify-content:space-between;padding:6px 12px;border-bottom:1px solid var(--bdr);background:#12151b;flex-shrink:0}
header h1{margin:0;font-size:13px;font-weight:600;letter-spacing:.3px}
.meta{color:var(--mut);font-size:11.5px;display:flex;gap:10px;align-items:center}
.strip{display:grid;grid-template-columns:repeat(auto-fill,minmax(430px,1fr));gap:4px 8px;padding:6px 12px;border-bottom:1px solid var(--bdr);flex-shrink:0}
.card{background:var(--card);border:1px solid var(--bdr);border-radius:4px;padding:3px 8px;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:8px;white-space:nowrap}
.card:hover,.card.sel{border-color:var(--run);background:#1b202a}
.cname{font-weight:600;font-size:12px;overflow:hidden;text-overflow:ellipsis;min-width:110px}
.card-r{display:inline-flex;align-items:center;gap:5px;flex-shrink:0}
.dur{font-size:11px;font-variant-numeric:tabular-nums;color:var(--mut);min-width:46px;text-align:right;display:inline-block}
.dur.running{color:var(--run);font-weight:600}.dur.done{color:var(--ok)}.dur.stop,.dur.crashed{color:var(--err)}
.badge{font-size:10px;padding:0 5px;border-radius:8px;text-transform:uppercase;border:1px solid var(--bdr)}
.b-running{color:var(--run);border-color:var(--run)}.b-idle{color:var(--mut)}.b-draft{color:var(--warn);border-color:var(--warn)}.b-verified{color:var(--ok);border-color:var(--ok)}.b-stale{color:var(--stale);border-color:var(--stale)}.b-fail{color:var(--err);border-color:var(--err)}
.dots{display:flex;gap:3px;align-items:center}
.dot{font-size:10px;padding:1px 4px;border-radius:3px;background:#1f2430;color:var(--mut)}
.dot.verified{background:#143022;color:var(--ok)}.dot.fail{background:#34181b;color:var(--err)}.dot.stale{background:#332312;color:var(--stale)}.dot.skipped,.dot.pending{background:#232834;color:var(--warn)}
.main{display:grid;grid-template-columns:1fr 1.35fr;gap:8px;padding:8px 12px;flex:1;min-height:0}
.pane{background:var(--card);border:1px solid var(--bdr);border-radius:5px;display:flex;flex-direction:column;overflow:hidden;min-height:0}
.pane-hdr{display:flex;justify-content:space-between;align-items:center;padding:5px 10px;border-bottom:1px solid var(--bdr);background:#14171e;flex-shrink:0}
.tabs{display:flex;gap:5px}
button{background:#1f2430;color:var(--txt);border:1px solid var(--bdr);border-radius:4px;padding:2px 8px;font:inherit;font-size:11.5px;cursor:pointer}
button.act{border-color:var(--run);color:var(--run)}
.body{padding:8px 10px;overflow:auto;flex:1}
.log-line{padding:2px 0;border-bottom:1px solid #1e222c;font-size:11.5px;white-space:pre-wrap;word-break:break-word}
.log-ts{color:var(--mut);margin-right:6px}
.log-PASS,.log-DONE{color:var(--ok)}.log-FAIL,.log-STOP,.log-ERR{color:var(--err)}
table{width:100%;border-collapse:collapse;font-size:11.5px;margin-bottom:10px}
th,td{text-align:left;padding:3px 6px;border-bottom:1px solid #222733}th{color:var(--mut);position:sticky;top:0;background:var(--card)}
.rgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px}
.rcard{border:1px solid var(--bdr);border-radius:5px;padding:6px;background:#101319;cursor:pointer}
.rcard img{width:100%;height:170px;object-fit:contain;background:#090b0f;display:block;border-radius:3px}
.rcap{display:flex;justify-content:space-between;font-size:11px;margin-top:4px;color:var(--mut)}
#lb{position:fixed;inset:0;background:rgba(0,0,0,.88);display:none;align-items:center;justify-content:center;flex-direction:column;z-index:99;padding:24px}
#lb.open{display:flex}#lb img{max-width:92vw;max-height:84vh;object-fit:contain;border:1px solid var(--bdr)}
#lb .cap{margin-top:10px;color:var(--txt);font-size:13px}
pre{margin:0 0 8px;padding:8px;background:#101319;border:1px solid var(--bdr);border-radius:4px;white-space:pre-wrap;font-size:11.5px}
</style></head><body>
<header><h1>board-graph // live truth</h1><div class="meta"><span id="poll-st">connecting...</span><button id="pause-btn" onclick="togglePause()">Pause feed</button></div></header>
<div class="strip" id="strip"></div>
<div class="main">
  <div class="pane"><div class="pane-hdr"><strong id="log-title">Process Log (newest first)</strong><span class="meta" id="proc-meta"></span></div><div class="body" id="log-body"></div></div>
  <div class="pane"><div class="pane-hdr"><div class="tabs"><button id="t-order" class="act" onclick="setTab('order')">Order Truth</button><button id="t-renders" onclick="setTab('renders')">Renders</button><button id="t-drc" onclick="setTab('drc')">DRC &amp; Sim</button><button id="t-chat" onclick="setTab('chat')">LLM Chat</button></div><span class="meta" id="truth-meta"></span></div><div class="body" id="detail-body"></div></div>
</div>
<div id="lb" onclick="this.classList.remove('open')"><img id="lb-img"><div class="cap" id="lb-cap"></div></div>
<script>
let state=[], selId=null, tab='order', paused=false, lastHash='', clockOffset=0;
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function fmtDT(d){
  if(isNaN(d.getTime()))return '';
  const m=d.getMonth()+1, day=d.getDate(), yr=String(d.getFullYear()).slice(-2);
  let h=d.getHours(); const ap=h>=12?'p':'a'; h=h%12||12;
  return `${m}-${day}-${yr} ${h}:${String(d.getMinutes()).padStart(2,'0')}${ap}`;
}
function fmtDur(sec,floorMode){
  if(sec==null||isNaN(sec))return '';
  const s=Math.max(0,floorMode?Math.floor(sec):Math.round(sec));
  const h=Math.floor(s/3600), m=Math.floor((s%3600)/60), r=s%60;
  if(h>0)return `${h}h ${String(m).padStart(2,'0')}m ${String(r).padStart(2,'0')}s`;
  if(m>0)return `${m}m ${String(r).padStart(2,'0')}s`;
  return `${r}s`;
}
function durSpan(t){
  if(!t)return '';
  if(t.outcome==='running'&&t.start_ts!=null){
    return `<span class="dur running" data-start="${t.start_ts}" title="running (live timer)"></span>`;
  }
  if(t.duration_sec!=null){
    const split=(t.llm_sec!=null&&t.det_sec!=null)?` (llm ${t.llm_sec}s, det ${t.det_sec}s)`:'';
    const tip=`${t.outcome}: ${t.duration_sec}s${split}`;
    return `<span class="dur ${esc(t.outcome)}" title="${esc(tip)}">${fmtDur(t.duration_sec,false)}</span>`;
  }
  return '';
}
function tickTimers(){
  const nowSrv=(Date.now()/1000)-clockOffset;
  document.querySelectorAll('[data-start]').forEach(el=>{
    const st=parseFloat(el.dataset.start);
    if(!isNaN(st))el.textContent=fmtDur(Math.max(0,nowSrv-st),true);
  });
}
function fmtLogLine(l){
  const m=l.match(/^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\]\s*(.*)$/);
  if(!m) return esc(l);
  return `<span class="log-ts">${fmtDT(new Date(m[1]))}</span>${esc(m[2])}`;
}
function togglePause(){paused=!paused;document.getElementById('pause-btn').textContent=paused?'Resume feed':'Pause feed';document.getElementById('pause-btn').classList.toggle('act',paused);}
function setTab(t){tab=t;['order','renders','drc','chat'].forEach(k=>document.getElementById('t-'+k).classList.toggle('act',k===t));renderDetail(true);}
function selBoard(id){selId=id;renderStrip();renderDetail(true);}
function openLb(src,cap){document.getElementById('lb-img').src=src;document.getElementById('lb-cap').textContent=cap;document.getElementById('lb').classList.add('open');}
function renderStrip(){
  const el=document.getElementById('strip');
  el.innerHTML=state.map(b=>{
    const dots=['circuit','parts','sim','pcb','route','fab'].map(k=>`<span class="dot ${b.chain[k].state}" title="${k}: ${esc(b.chain[k].detail)}">${k}</span>`).join('');
    const pcls=b.proc.state==='running'?'b-running':'b-idle';
    const sc=b.proc.scope==='DRAFT'?'<span class="badge b-draft">DRAFT</span>':'';
    return `<div class="card ${b.id===selId?'sel':''}" onclick="selBoard('${esc(b.id)}')">
      <span class="cname">${esc(b.id)}</span>
      <span class="dots">${dots}</span>
      <span class="card-r">${sc}${durSpan(b.timing)}<span class="badge ${pcls}">${b.proc.state}</span></span>
    </div>`;
  }).join('');
  tickTimers();
}
function renderDetail(force){
  const b=state.find(x=>x.id===selId)||state[0]; if(!b)return;
  document.getElementById('log-title').textContent=`${b.id} // Process Log (newest first)`;
  const t=b.timing||{};
  const dHtml=durSpan(t);
  const split=(t.outcome!=='running'&&t.llm_sec!=null&&t.det_sec!=null)?` (llm ${fmtDur(t.llm_sec,false)} · det ${fmtDur(t.det_sec,false)})`:'';
  const parts=[esc(b.proc.scope)];
  if(b.proc.pid)parts.push(`pid ${esc(b.proc.pid)}`);
  if(dHtml)parts.push(`${dHtml}${split}`);
  parts.push(`${b.logs.length} lines`);
  document.getElementById('proc-meta').innerHTML=parts.join(' · ');
  tickTimers();
  if(!paused || force){
    document.getElementById('log-body').innerHTML=b.logs.length?b.logs.map(l=>{
      const cls=l.includes('PASS')||l.includes('DONE')?'log-PASS':(l.includes('FAIL')||l.includes('STOP')||l.includes('ERR')?'log-FAIL':'');
      return `<div class="log-line ${cls}">${fmtLogLine(l)}</div>`;
    }).join(''):'<div class="meta">No pipeline.log entries yet.</div>';
  }
  const fabSt=b.chain.fab.state;
  document.getElementById('truth-meta').innerHTML=`<span class="badge b-${fabSt}">FAB: ${fabSt}</span>`;
  const box=document.getElementById('detail-body');
  if(tab==='order'){
    const o=b.order;
    let h=`<div class="meta" style="margin-bottom:8px">Source: <strong>${esc(o.source)}</strong> &middot; ${esc(b.chain.fab.detail)}</div>`;
    if(o.sha.length){h+='<div style="margin-bottom:8px">'+o.sha.map(s=>`<span class="badge ${s.ok?'b-verified':'b-fail'}" style="margin-right:4px">${esc(s.file)} (${s.sha256})</span>`).join('')+'</div>';}
    if(o.bom_rows.length){
      h+=`<h4>BOM (${o.bom_rows.length} lines)</h4><table><thead><tr>${o.bom_hdr.map(x=>`<th>${esc(x)}</th>`).join('')}</tr></thead><tbody>${o.bom_rows.map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    }else{h+='<div class="meta">No BOM yet.</div>';}
    if(o.cpl_rows.length){
      h+=`<h4>SMT CPL (${o.cpl_rows.length} placements)</h4><table><thead><tr>${o.cpl_hdr.map(x=>`<th>${esc(x)}</th>`).join('')}</tr></thead><tbody>${o.cpl_rows.map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    }
    if(o.gerbers.length){h+=`<h4>Gerbers ZIP (${o.gerbers.length} files)</h4><pre>${esc(o.gerbers.join('\n'))}</pre>`;}
    box.innerHTML=h;
  }else if(tab==='renders'){
    if(!b.renders.length){box.innerHTML='<div class="meta">No renders generated yet.</div>';return;}
    box.innerHTML='<div class="rgrid">'+b.renders.map(r=>{
      const url=`/file/${encodeURIComponent(b.id)}/${r.rel}?v=${r.v}`;
      const st=r.stale?'<span class="badge b-stale">STALE</span>':'<span class="badge b-verified">FRESH</span>';
      return `<div class="rcard" onclick="openLb('${url}','${esc(b.id)} / ${esc(r.name)}')"><img src="${url}" loading="lazy"><div class="rcap"><span>${esc(r.name)}</span>${st}</div></div>`;
    }).join('')+'</div>';
  }else if(tab==='drc'){
    let h=`<h4>Simulation (${esc(b.chain.sim.state)})</h4><pre>${esc(JSON.stringify(b.sim_report||{status:'none'},null,2))}</pre>`;
    h+=`<h4>Routed DRC (${esc(b.chain.route.state)})</h4><pre>${esc(JSON.stringify(b.drc.routed||{status:'not routed'},null,2))}</pre>`;
    h+=`<h4>Pre-Route PCB DRC (${esc(b.chain.pcb.state)})</h4><pre>${esc(JSON.stringify(b.drc.pre||{status:'none'},null,2))}</pre>`;
    box.innerHTML=h;
  }else if(tab==='chat'){
    if(!b.chats.length){box.innerHTML='<div class="meta">No LLM chat transcripts yet.</div>';return;}
    box.innerHTML=b.chats.map(c=>`<h4>${esc(c.file)} (newest turn first)</h4>`+c.turns.map(t=>`<pre>${esc(t)}</pre>`).join('')).join('');
  }
}
async function poll(){
  try{
    const r=await fetch('/api/state',{cache:'no-store'});
    const srvNow=parseFloat(r.headers.get('X-Server-Time'));
    if(!isNaN(srvNow)) clockOffset=(Date.now()/1000)-srvNow;
    const txt=await r.text();
    document.getElementById('poll-st').textContent='live · '+fmtDT(new Date());
    if(txt===lastHash)return;
    lastHash=txt;
    state=JSON.parse(txt);
    if(!selId && state.length) selId=state[0].id;
    renderStrip();
    if(!paused) renderDetail(false);
  }catch(e){document.getElementById('poll-st').textContent='disconnected';}
}
poll(); setInterval(poll,2500); setInterval(tickTimers,1000);
</script></body></html>
"""


def serve(paths: list[pathlib.Path], *, host: str = "127.0.0.1", port: int = 8001) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, body: bytes, ctype: str, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            u = urllib.parse.urlsplit(self.path)
            if u.path in ("/", "/index.html"):
                self._send(200, _HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if u.path == "/api/state":
                data = [inspect_board(b) for b in discover_boards(paths)]
                self._send(200, json.dumps(data).encode("utf-8"), "application/json", {"X-Server-Time": f"{time.time():.3f}"})
                return
            if u.path.startswith("/file/"):
                parts = u.path[6:].split("/", 1)
                if len(parts) == 2:
                    bid, rel = urllib.parse.unquote(parts[0]), urllib.parse.unquote(parts[1])
                    by_id = {b.name: b for b in discover_boards(paths)}
                    if bid in by_id:
                        base = by_id[bid].resolve()
                        target = (base / rel).resolve()
                        if target.is_file() and str(target).startswith(str(base) + os.sep):
                            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                            self._send(200, target.read_bytes(), ctype)
                            return
                self._send(404, b"not found", "text/plain")
                return
            self._send(404, b"not found", "text/plain")

    srv = http.server.ThreadingHTTPServer((host, port), Handler)
    print(f"WATCH http://{host}:{port} boards={[b.name for b in discover_boards(paths)]}", flush=True)
    srv.serve_forever()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paths", nargs="+", type=pathlib.Path, help="Board directories or parent folders")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8001)
    args = ap.parse_args(argv)
    serve(args.paths, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
