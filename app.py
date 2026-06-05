#!/usr/bin/env python3
"""tokboard -- visualize Claude Code token usage per chat (session) and per step.

Reads Claude Code's own session transcripts from ~/.claude/projects/<slug>/*.jsonl.
Each .jsonl file is one chat; each assistant line carries a `usage` block with token
counts. tokboard aggregates those into a single HTML page with a project dropdown,
per-session totals, and a per-step drill-down.

Two modes, same rendering path:
  serve  -- run a local server that re-parses transcripts on every page load (live)
  build  -- write a self-contained tokens.html with the data embedded (static snapshot)

No third-party dependencies. No network access. Reads only; writes nothing except the
file you ask `build` to produce.
"""

import argparse
import glob
import json
import os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

PROJECTS_DIR = os.path.expanduser("~/.claude/projects")

# Token categories tracked per assistant turn, mapped to the `usage` field names.
CATEGORIES = (
    ("input", "input_tokens"),
    ("cache_create", "cache_creation_input_tokens"),
    ("cache_read", "cache_read_input_tokens"),
    ("output", "output_tokens"),
)


def _first_real_prompt(content):
    """First human-authored text block in a user message.

    User content is a list of {type, text} blocks. Harness-injected blocks
    (ide_opened_file, system reminders) start with '<'; the real prompt does not.
    """
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = (block.get("text") or "").strip()
        if text and not text.startswith("<"):
            return text
    return None


def _usage_step(record, sidechain):
    """Build a step dict from an assistant record, or None if it has no usage.

    sidechain=None defers to the record's own isSidechain flag (main transcript);
    sidechain=True forces it (sub-agent transcripts, which omit the flag).
    """
    msg = record.get("message") or {}
    usage = msg.get("usage")
    if not usage:
        return None
    step = {
        "ts": record.get("timestamp"),
        "model": msg.get("model") or "",
        "sidechain": bool(record.get("isSidechain")) if sidechain is None else sidechain,
    }
    for key, field in CATEGORIES:
        step[key] = int(usage.get(field) or 0)
    step["total"] = sum(step[k] for k, _ in CATEGORIES)
    # 5m and 1h cache writes bill at different rates (1.25x vs 2x),
    # so the split is needed for accurate effective-cost weighting.
    cc = usage.get("cache_creation") or {}
    step["cache_create_5m"] = int(cc.get("ephemeral_5m_input_tokens") or 0)
    step["cache_create_1h"] = int(cc.get("ephemeral_1h_input_tokens") or 0)
    return step


def parse_session(path, slug):
    """Parse one transcript file into a session record, or None if it has no usage."""
    title = None
    fallback_prompt = None
    branch = None
    project_path = None
    steps = []

    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue

            if not project_path and d.get("cwd"):
                project_path = d["cwd"]
            if d.get("gitBranch"):
                branch = d["gitBranch"]

            kind = d.get("type")
            if kind == "ai-title" and d.get("aiTitle"):
                title = d["aiTitle"]
            elif kind == "user" and fallback_prompt is None:
                msg = d.get("message") or {}
                fallback_prompt = _first_real_prompt(msg.get("content"))
            elif kind == "assistant":
                step = _usage_step(d, None)
                if step:
                    steps.append(step)

    # Sub-agent (delegated) turns live in <session>/subagents/*.jsonl, separate from the
    # main transcript and usually on cheaper models. Fold them in so totals and the
    # per-model view account for delegation.
    session_dir = os.path.splitext(path)[0]
    for sub in sorted(glob.glob(os.path.join(session_dir, "subagents", "*.jsonl"))):
        with open(sub, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("type") == "assistant":
                    step = _usage_step(d, True)
                    if step:
                        steps.append(step)

    if not steps:
        return None

    steps.sort(key=lambda s: s["ts"] or "")

    totals = {key: sum(s[key] for s in steps) for key, _ in CATEGORIES}
    totals["total"] = sum(totals[k] for k, _ in CATEGORIES)
    for extra in ("cache_create_5m", "cache_create_1h"):
        totals[extra] = sum(s[extra] for s in steps)
    timestamps = [s["ts"] for s in steps if s["ts"]]

    return {
        "project_slug": slug,
        "project_path": project_path or slug,
        "id": os.path.splitext(os.path.basename(path))[0],
        "title": title or fallback_prompt or os.path.basename(path),
        "branch": branch or "",
        "started": min(timestamps) if timestamps else None,
        "ended": max(timestamps) if timestamps else None,
        "step_count": len(steps),
        "sidechain_count": sum(1 for s in steps if s["sidechain"]),
        "steps": steps,
        "totals": totals,
    }


def _pretty_name(slug, project_path):
    """Display name for a project: the cwd basename if known, else a de-slugged guess."""
    base = os.path.basename(project_path.rstrip("/")) if project_path else ""
    if base:
        return base
    return slug.lstrip("-").replace("-", "/")


def collect(projects_dir=PROJECTS_DIR):
    """Scan all project transcript folders into {projects, sessions, generatedAt}."""
    projects = {}
    sessions = []

    for slug_dir in sorted(glob.glob(os.path.join(projects_dir, "*"))):
        if not os.path.isdir(slug_dir):
            continue
        slug = os.path.basename(slug_dir)
        for jf in sorted(glob.glob(os.path.join(slug_dir, "*.jsonl"))):
            sess = parse_session(jf, slug)
            if not sess:
                continue
            sessions.append(sess)
            proj = projects.setdefault(
                slug,
                {"slug": slug, "name": _pretty_name(slug, sess["project_path"]),
                 "path": sess["project_path"], "sessions": 0, "total": 0},
            )
            proj["sessions"] += 1
            proj["total"] += sess["totals"]["total"]

    sessions.sort(key=lambda s: s["started"] or "", reverse=True)
    project_list = sorted(projects.values(), key=lambda p: p["total"], reverse=True)
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "projects": project_list,
        "sessions": sessions,
    }


def resolve_default(data, project_arg, cwd_arg):
    """Pick which project the dropdown defaults to.

    --cwd matches a project by exact transcript cwd; --project matches by slug,
    path, or name substring. Falls back to 'all'.
    """
    if cwd_arg:
        target = os.path.abspath(os.path.expanduser(cwd_arg))
        for p in data["projects"]:
            if p["path"] and os.path.abspath(p["path"]) == target:
                return p["slug"]
    if project_arg:
        needle = project_arg.lower()
        for p in data["projects"]:
            if needle in p["slug"].lower() or needle in (p["path"] or "").lower() \
                    or needle in p["name"].lower():
                return p["slug"]
    return "all"


def _resolve_projects_dir(arg):
    """Transcript root: --projects-dir, else $TOKBOARD_PROJECTS_DIR, else the default."""
    chosen = arg or os.environ.get("TOKBOARD_PROJECTS_DIR") or PROJECTS_DIR
    return os.path.abspath(os.path.expanduser(chosen))


PAGE_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>tokboard</title>
<style>
  :root {
    --bg: #0f1115; --panel: #171a21; --panel2: #1e222b; --line: #2a2f3a;
    --text: #e6e9ef; --muted: #98a2b3; --input: #4c8dff; --cache_create: #b07cff;
    --cache_read: #2dd4bf; --output: #f59e0b;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
    font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif; }
  header { display: flex; align-items: baseline; gap: 16px; flex-wrap: wrap;
    padding: 18px 24px; border-bottom: 1px solid var(--line); }
  h1 { font-size: 18px; margin: 0; letter-spacing: .5px; }
  h1 span { color: var(--input); }
  .gen { color: var(--muted); font-size: 12px; }
  select { background: var(--panel2); color: var(--text); border: 1px solid var(--line);
    border-radius: 8px; padding: 6px 10px; font-size: 14px; }
  main { padding: 24px; max-width: 1100px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px; margin-bottom: 24px; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 12px;
    padding: 14px 16px; }
  .card .k { color: var(--muted); font-size: 12px; text-transform: uppercase;
    letter-spacing: .4px; }
  .card .v { font-size: 22px; font-weight: 600; margin-top: 4px; }
  .card .sub { color: var(--muted); font-size: 12px; margin-top: 2px; }
  .legend { display: flex; gap: 16px; flex-wrap: wrap; color: var(--muted);
    font-size: 12px; margin-bottom: 12px; }
  .legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px;
    margin-right: 6px; vertical-align: middle; }
  table { width: 100%; border-collapse: collapse; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line);
    vertical-align: middle; }
  th { color: var(--muted); font-size: 12px; font-weight: 600; cursor: default; }
  td.num { text-align: right; font-variant-numeric: tabular-nums; }
  tr.session { cursor: pointer; }
  tr.session:hover { background: var(--panel); }
  .title { font-weight: 500; }
  .meta { color: var(--muted); font-size: 12px; }
  .bar { display: flex; height: 14px; border-radius: 4px; overflow: hidden;
    background: var(--panel2); min-width: 60px; }
  .bar span { display: block; height: 100%; }
  .seg-input { background: var(--input); }
  .seg-cache_create { background: var(--cache_create); }
  .seg-cache_read { background: var(--cache_read); }
  .seg-output { background: var(--output); }
  .detail td { background: var(--panel); padding: 0; }
  .steps { padding: 8px 16px 16px 16px; }
  .steps h4 { margin: 8px 0; color: var(--muted); font-size: 12px; font-weight: 600; }
  .step { display: grid; grid-template-columns: 70px 110px 1fr 90px; gap: 10px;
    align-items: center; padding: 3px 0; font-size: 12px; }
  .step .stime { color: var(--muted); font-variant-numeric: tabular-nums; }
  .step .smodel { color: var(--muted); white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; }
  .step .schain { color: var(--cache_create); }
  .empty { color: var(--muted); padding: 40px 0; text-align: center; }
  .card .v.ok { color: var(--cache_read); }
  .card .v.warn { color: var(--output); }
  .controls { display: flex; align-items: center; gap: 10px; margin-bottom: 12px;
    flex-wrap: wrap; }
  .controls .ctl-label { color: var(--muted); font-size: 12px; }
  .seg { display: inline-flex; border: 1px solid var(--line); border-radius: 8px;
    overflow: hidden; }
  .seg button { background: var(--panel2); color: var(--muted); border: 0;
    padding: 6px 12px; font-size: 13px; cursor: pointer; }
  .seg button.on { background: var(--input); color: #fff; }
  .weights { color: var(--muted); font-size: 12px; }
  td .rw { font-variant-numeric: tabular-nums; }
  td .rw.warn { color: var(--output); }
  .bymodel { margin: 0 0 24px; }
  .bm-title { color: var(--muted); font-size: 12px; text-transform: uppercase;
    letter-spacing: .4px; margin-bottom: 8px; }
  .bm-row { display: grid; grid-template-columns: 72px 1fr 40px auto; gap: 10px;
    align-items: center; padding: 3px 0; font-size: 13px; }
  .bm-name { font-weight: 600; text-transform: capitalize; }
  .bm-track { background: var(--panel2); border-radius: 4px; height: 12px; overflow: hidden; }
  .bm-fill { display: block; height: 100%; }
  .bm-pct { text-align: right; font-variant-numeric: tabular-nums; color: var(--muted); }
  .bm-meta { color: var(--muted); font-size: 12px; white-space: nowrap; }
  .bm-opus { color: #4c8dff; } .bm-fill.bm-opus { background: #4c8dff; }
  .bm-sonnet { color: #b07cff; } .bm-fill.bm-sonnet { background: #b07cff; }
  .bm-haiku { color: #2dd4bf; } .bm-fill.bm-haiku { background: #2dd4bf; }
  .bm-other, .bm-unknown { color: #98a2b3; }
  .bm-fill.bm-other, .bm-fill.bm-unknown { background: #98a2b3; }
</style>
</head>
<body>
<header>
  <h1>tok<span>board</span></h1>
  <label>Project <select id="project"></select></label>
  <span class="gen" id="gen"></span>
</header>
<main>
  <div class="cards" id="cards"></div>
  <div class="bymodel" id="bymodel"></div>
  <div class="controls">
    <span class="ctl-label">View</span>
    <span class="seg">
      <button data-mode="raw" class="on">Raw tokens</button>
      <button data-mode="eff">Effective cost</button>
    </span>
    <span class="weights" id="weights"></span>
  </div>
  <div class="legend">
    <span><i class="seg-input"></i>Input (fresh)</span>
    <span><i class="seg-cache_create"></i>Cache write</span>
    <span><i class="seg-cache_read"></i>Cache read</span>
    <span><i class="seg-output"></i>Output</span>
  </div>
  <table id="table">
    <thead><tr>
      <th>Chat</th><th>Branch</th><th class="num">Steps</th>
      <th class="num">R:W</th><th class="num" id="totalHead">Total</th>
      <th style="width:180px">Mix</th>
    </tr></thead>
    <tbody id="rows"></tbody>
  </table>
  <div class="empty" id="empty" style="display:none">No chats found for this project.</div>
</main>
<script>
const DATA = __DATA__;
const DEFAULT_PROJECT = __DEFAULT__;
const CATS = ["input", "cache_create", "cache_read", "output"];
// Effective-cost weights relative to fresh input (=1), per Anthropic prompt-cache
// pricing: cache read 0.1x, 5m cache write 1.25x, 1h cache write 2x, output ~5x.
const W = { input: 1, read: 0.1, write5m: 1.25, write1h: 2.0, writeDefault: 1.25, output: 5 };
// Cross-model price factor: a model's input price relative to Opus input
// (Opus 1.0, Sonnet ~0.2, Haiku ~0.067). Lets effective cost sum across models in
// Opus-input-equivalent units. Unknown models are counted at the Opus rate.
const PRICE = { opus: 1.0, sonnet: 0.2, haiku: 0.0667 };
const STATE = { slug: "all", mode: "raw" };

function modelFamily(m) {
  m = m || "";
  if (m.includes("opus")) return "opus";
  if (m.includes("sonnet")) return "sonnet";
  if (m.includes("haiku")) return "haiku";
  return m ? "other" : "unknown";
}
function priceFactor(m) {
  const f = PRICE[modelFamily(m)];
  return f != null ? f : 1.0;
}

function fmt(n) {
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(Math.round(n));
}
function fmtFull(n) { return Math.round(n).toLocaleString("en-US"); }
function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit" });
}
function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric" }) + " " + fmtTime(iso);
}
function shortModel(m) { return m.replace(/^claude-/, "").replace(/-\d{8}$/, ""); }

function rawCats(o) {
  return { input: o.input || 0, cache_create: o.cache_create || 0,
    cache_read: o.cache_read || 0, output: o.output || 0 };
}
function zeroCats() { return { input: 0, cache_create: 0, cache_read: 0, output: 0 }; }
function addCats(a, b) { for (const k of CATS) a[k] += b[k]; return a; }
function sumCats(c) { return c.input + c.cache_create + c.cache_read + c.output; }

// Effective (Opus-input-equivalent) categories for ONE step, scaled by its model price.
function effCatsStep(st) {
  const known = (st.cache_create_5m || 0) + (st.cache_create_1h || 0);
  const unknown = Math.max(0, (st.cache_create || 0) - known);
  const f = priceFactor(st.model);
  return {
    input: f * (st.input || 0) * W.input,
    cache_create: f * ((st.cache_create_5m || 0) * W.write5m
      + (st.cache_create_1h || 0) * W.write1h + unknown * W.writeDefault),
    cache_read: f * (st.cache_read || 0) * W.read,
    output: f * (st.output || 0) * W.output,
  };
}
function effCatsOf(steps) {
  const acc = zeroCats();
  for (const st of steps) addCats(acc, effCatsStep(st));
  return acc;
}
// Category object for a session in the chosen mode (eff summed per-step for pricing).
function sessionCats(s, mode) {
  return mode === "eff" ? effCatsOf(s.steps) : rawCats(s.totals);
}

function bar(cats, scale) {
  const tot = sumCats(cats);
  const width = scale > 0 ? Math.max(2, (tot / scale) * 100) : 0;
  let inner = "";
  for (const k of CATS) {
    const pct = tot > 0 ? (cats[k] / tot) * 100 : 0;
    inner += `<span class="seg-${k}" style="width:${pct}%"></span>`;
  }
  return `<div class="bar" style="width:${width}%">${inner}</div>`;
}

function sessionsFor(slug) {
  return slug === "all" ? DATA.sessions : DATA.sessions.filter(s => s.project_slug === slug);
}

function render() {
  const { slug, mode } = STATE;
  const sessions = sessionsFor(slug);

  const sum = zeroCats();
  let rawTotal = 0;
  const allSteps = [];
  for (const s of sessions) {
    addCats(sum, rawCats(s.totals));
    rawTotal += s.totals.total || 0;
    for (const st of s.steps) allSteps.push(st);
  }
  const ratio = sum.cache_create > 0 ? sum.cache_read / sum.cache_create : 0;
  const ratioOk = ratio >= 3;
  const hasWrites = sum.cache_create > 0;
  const effSum = sumCats(effCatsOf(allSteps));

  const cards = [
    ["Chats", String(sessions.length), "", ""],
    ["Total tokens", fmt(rawTotal), fmtFull(rawTotal), ""],
    ["Effective cost", fmt(effSum), "opus-input-equiv", ""],
    ["Read : write", hasWrites ? ratio.toFixed(1) + ":1" : "n/a",
      hasWrites ? (ratioOk ? "healthy reuse" : "thrash risk (<3:1)") : "",
      hasWrites ? (ratioOk ? "ok" : "warn") : ""],
    ["Cache read", fmt(sum.cache_read), "", ""],
    ["Cache write", fmt(sum.cache_create), "", ""],
    ["Output", fmt(sum.output), "", ""],
    ["Input (fresh)", fmt(sum.input), "", ""],
  ];
  document.getElementById("cards").innerHTML = cards.map(
    ([k, v, sub, cls]) => `<div class="card"><div class="k">${k}</div>` +
      `<div class="v${cls ? " " + cls : ""}">${v}</div>` +
      (sub ? `<div class="sub">${sub}</div>` : "") + `</div>`).join("");

  renderByModel(allSteps);

  document.getElementById("totalHead").textContent = mode === "eff" ? "Eff. cost" : "Total";
  document.getElementById("weights").textContent = mode === "eff"
    ? "effective = Opus-input-equivalents: cache read 0.1x, write 1.25-2x, output 5x; Sonnet x0.2, Haiku x0.07"
    : "";

  const measureSess = s => sumCats(sessionCats(s, mode));
  const sorted = sessions.slice().sort((a, b) => measureSess(b) - measureSess(a));
  const scale = sorted.reduce((m, s) => Math.max(m, measureSess(s)), 0);
  const rows = document.getElementById("rows");
  rows.innerHTML = "";
  document.getElementById("empty").style.display = sessions.length ? "none" : "block";

  for (const s of sorted) {
    const tr = document.createElement("tr");
    tr.className = "session";
    const r = s.totals.cache_create > 0 ? s.totals.cache_read / s.totals.cache_create : 0;
    const rwTxt = s.totals.cache_create > 0 ? r.toFixed(1) : "n/a";
    const rwCls = (s.totals.cache_create > 0 && r < 3) ? " warn" : "";
    const chain = s.sidechain_count ? ` <span class="meta">(${s.sidechain_count} sub-agent)</span>` : "";
    const cats = sessionCats(s, mode);
    tr.innerHTML =
      `<td><div class="title">${escapeHtml(s.title)}</div>` +
      `<div class="meta">${fmtDate(s.started)} &middot; ${s.id.slice(0, 8)}${chain}</div></td>` +
      `<td class="meta">${escapeHtml(s.branch)}</td>` +
      `<td class="num">${s.step_count}</td>` +
      `<td class="num"><span class="rw${rwCls}">${rwTxt}</span></td>` +
      `<td class="num">${fmt(sumCats(cats))}</td>` +
      `<td>${bar(cats, scale)}</td>`;
    const detail = document.createElement("tr");
    detail.className = "detail";
    detail.style.display = "none";
    detail.innerHTML = `<td colspan="6"><div class="steps"></div></td>`;
    tr.addEventListener("click", () => {
      const open = detail.style.display !== "none";
      detail.style.display = open ? "none" : "table-row";
      if (!open) buildSteps(detail.querySelector(".steps"), s, mode);
    });
    rows.appendChild(tr);
    rows.appendChild(detail);
  }
}

function renderByModel(steps) {
  const by = {};
  for (const st of steps) {
    const fam = modelFamily(st.model);
    const b = by[fam] || (by[fam] = { steps: 0, raw: 0, eff: 0 });
    b.steps += 1;
    b.raw += st.total || 0;
    b.eff += sumCats(effCatsStep(st));
  }
  const fams = Object.keys(by).sort((a, b) => by[b].eff - by[a].eff);
  const el = document.getElementById("bymodel");
  if (!fams.length) { el.innerHTML = ""; return; }
  const totalEff = fams.reduce((t, f) => t + by[f].eff, 0) || 1;
  let html = `<div class="bm-title">By model (effective cost share)</div>`;
  for (const f of fams) {
    const b = by[f];
    const pct = (b.eff / totalEff) * 100;
    html +=
      `<div class="bm-row">` +
      `<span class="bm-name bm-${f}">${f}</span>` +
      `<span class="bm-track"><span class="bm-fill bm-${f}" style="width:${pct}%"></span></span>` +
      `<span class="bm-pct">${pct.toFixed(0)}%</span>` +
      `<span class="bm-meta">${fmt(b.raw)} raw &middot; ${fmt(b.eff)} eff &middot; ${b.steps} steps</span>` +
      `</div>`;
  }
  el.innerHTML = html;
}

function buildSteps(container, s, mode) {
  const cats = s.steps.map(st => mode === "eff" ? effCatsStep(st) : rawCats(st));
  const scale = cats.reduce((m, c) => Math.max(m, sumCats(c)), 0);
  let html = `<h4>${s.step_count} steps</h4>`;
  s.steps.forEach((st, i) => {
    const c = cats[i];
    html +=
      `<div class="step">` +
      `<span class="stime">${fmtTime(st.ts)}</span>` +
      `<span class="smodel">${escapeHtml(shortModel(st.model))}${st.sidechain ? ' <span class="schain">&#x21b3;</span>' : ""}</span>` +
      bar(c, scale) +
      `<span class="num" style="color:var(--muted)">${fmtFull(sumCats(c))}</span>` +
      `</div>`;
  });
  container.innerHTML = html;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function init() {
  const sel = document.getElementById("project");
  const opts = [`<option value="all">All projects</option>`];
  for (const p of DATA.projects) {
    opts.push(`<option value="${p.slug}">${escapeHtml(p.name)} (${fmt(p.total)})</option>`);
  }
  sel.innerHTML = opts.join("");
  sel.value = DEFAULT_PROJECT;
  if (sel.value !== DEFAULT_PROJECT) sel.value = "all";
  STATE.slug = sel.value;
  sel.addEventListener("change", () => { STATE.slug = sel.value; render(); });
  for (const btn of document.querySelectorAll(".seg button")) {
    btn.addEventListener("click", () => {
      STATE.mode = btn.dataset.mode;
      for (const b of document.querySelectorAll(".seg button")) b.classList.toggle("on", b === btn);
      render();
    });
  }
  document.getElementById("gen").textContent =
    "generated " + new Date(DATA.generatedAt).toLocaleString("en-US");
  render();
}
init();
</script>
</body>
</html>
"""


def render_html(data, default_project):
    return (PAGE_TEMPLATE
            .replace("__DATA__", json.dumps(data, ensure_ascii=False))
            .replace("__DEFAULT__", json.dumps(default_project)))


class _Handler(BaseHTTPRequestHandler):
    cli_project = None
    cli_cwd = None
    projects_dir = PROJECTS_DIR

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        data = collect(self.projects_dir)
        qs = parse_qs(parsed.query)
        project = qs.get("project", [None])[0]
        default = resolve_default(data, project or self.cli_project, self.cli_cwd) \
            if (project or self.cli_project or self.cli_cwd) else "all"
        body = render_html(data, default).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def cmd_serve(args):
    _Handler.cli_project = args.project
    _Handler.cli_cwd = args.cwd
    _Handler.projects_dir = _resolve_projects_dir(args.projects_dir)
    server = HTTPServer((args.host, args.port), _Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"tokboard serving at {url}  (Ctrl-C to stop)")
    print("Refresh the page to re-read transcripts.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


def cmd_build(args):
    data = collect(_resolve_projects_dir(args.projects_dir))
    default = resolve_default(data, args.project, args.cwd)
    out = os.path.abspath(os.path.expanduser(args.out))
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(render_html(data, default))
    print(f"wrote {out}")
    print(f"{len(data['sessions'])} chats across {len(data['projects'])} projects")


def main():
    parser = argparse.ArgumentParser(description="Visualize Claude Code token usage.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("serve", help="run a live local server")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8787)
    sp.add_argument("--project", help="default-select project by slug/path/name substring")
    sp.add_argument("--cwd", help="default-select project by exact working directory")
    sp.add_argument("--projects-dir",
                    help="transcript root (default ~/.claude/projects or $TOKBOARD_PROJECTS_DIR)")
    sp.set_defaults(func=cmd_serve)

    bp = sub.add_parser("build", help="write a static tokens.html snapshot")
    bp.add_argument("--out", default="tokens.html")
    bp.add_argument("--project", help="default-select project by slug/path/name substring")
    bp.add_argument("--cwd", help="default-select project by exact working directory")
    bp.add_argument("--projects-dir",
                    help="transcript root (default ~/.claude/projects or $TOKBOARD_PROJECTS_DIR)")
    bp.set_defaults(func=cmd_build)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
