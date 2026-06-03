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
                msg = d.get("message") or {}
                usage = msg.get("usage")
                if usage:
                    step = {
                        "ts": d.get("timestamp"),
                        "model": msg.get("model") or "",
                        "sidechain": bool(d.get("isSidechain")),
                    }
                    for key, field in CATEGORIES:
                        step[key] = int(usage.get(field) or 0)
                    step["total"] = sum(step[k] for k, _ in CATEGORIES)
                    # 5m and 1h cache writes bill at different rates (1.25x vs 2x),
                    # so the split is needed for accurate effective-cost weighting.
                    cc = usage.get("cache_creation") or {}
                    step["cache_create_5m"] = int(cc.get("ephemeral_5m_input_tokens") or 0)
                    step["cache_create_1h"] = int(cc.get("ephemeral_1h_input_tokens") or 0)
                    steps.append(step)

    if not steps:
        return None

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


def collect():
    """Scan all project transcript folders into {projects, sessions, generatedAt}."""
    projects = {}
    sessions = []

    for slug_dir in sorted(glob.glob(os.path.join(PROJECTS_DIR, "*"))):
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
const STATE = { slug: "all", mode: "raw" };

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

// Per-category values for a totals/step object: raw counts, or effective-cost-weighted.
function catValues(o, mode) {
  if (mode === "eff") {
    const known = (o.cache_create_5m || 0) + (o.cache_create_1h || 0);
    const unknown = Math.max(0, (o.cache_create || 0) - known);
    return {
      input: (o.input || 0) * W.input,
      cache_create: (o.cache_create_5m || 0) * W.write5m
        + (o.cache_create_1h || 0) * W.write1h + unknown * W.writeDefault,
      cache_read: (o.cache_read || 0) * W.read,
      output: (o.output || 0) * W.output,
    };
  }
  return { input: o.input, cache_create: o.cache_create, cache_read: o.cache_read, output: o.output };
}
function measure(o, mode) {
  const c = catValues(o, mode);
  return c.input + c.cache_create + c.cache_read + c.output;
}

function bar(o, scale, mode) {
  const c = catValues(o, mode);
  const tot = c.input + c.cache_create + c.cache_read + c.output;
  const width = scale > 0 ? Math.max(2, (tot / scale) * 100) : 0;
  let inner = "";
  for (const k of CATS) {
    const pct = tot > 0 ? (c[k] / tot) * 100 : 0;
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
  const sum = { input: 0, cache_create: 0, cache_read: 0, output: 0, total: 0,
    cache_create_5m: 0, cache_create_1h: 0 };
  for (const s of sessions) for (const k of Object.keys(sum)) sum[k] += (s.totals[k] || 0);

  const ratio = sum.cache_create > 0 ? sum.cache_read / sum.cache_create : 0;
  const ratioOk = ratio >= 3;
  const hasWrites = sum.cache_create > 0;

  const cards = [
    ["Chats", String(sessions.length), "", ""],
    ["Total tokens", fmt(sum.total), fmtFull(sum.total), ""],
    ["Effective cost", fmt(measure(sum, "eff")), "input-token-equiv", ""],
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

  document.getElementById("totalHead").textContent = mode === "eff" ? "Eff. cost" : "Total";
  document.getElementById("weights").textContent = mode === "eff"
    ? "weighted: input 1x, cache read 0.1x, cache write 1.25-2x, output 5x"
    : "";

  const sorted = sessions.slice().sort((a, b) => measure(b.totals, mode) - measure(a.totals, mode));
  const scale = sorted.reduce((m, s) => Math.max(m, measure(s.totals, mode)), 0);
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
    tr.innerHTML =
      `<td><div class="title">${escapeHtml(s.title)}</div>` +
      `<div class="meta">${fmtDate(s.started)} &middot; ${s.id.slice(0, 8)}${chain}</div></td>` +
      `<td class="meta">${escapeHtml(s.branch)}</td>` +
      `<td class="num">${s.step_count}</td>` +
      `<td class="num"><span class="rw${rwCls}">${rwTxt}</span></td>` +
      `<td class="num">${fmt(measure(s.totals, mode))}</td>` +
      `<td>${bar(s.totals, scale, mode)}</td>`;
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

function buildSteps(container, s, mode) {
  const scale = s.steps.reduce((m, st) => Math.max(m, measure(st, mode)), 0);
  let html = `<h4>${s.step_count} steps</h4>`;
  for (const st of s.steps) {
    html +=
      `<div class="step">` +
      `<span class="stime">${fmtTime(st.ts)}</span>` +
      `<span class="smodel">${escapeHtml(shortModel(st.model))}${st.sidechain ? ' <span class="schain">&#x21b3;</span>' : ""}</span>` +
      bar(st, scale, mode) +
      `<span class="num" style="color:var(--muted)">${fmtFull(measure(st, mode))}</span>` +
      `</div>`;
  }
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

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        data = collect()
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
    server = HTTPServer((args.host, args.port), _Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"tokboard serving at {url}  (Ctrl-C to stop)")
    print("Refresh the page to re-read transcripts.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


def cmd_build(args):
    data = collect()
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
    sp.set_defaults(func=cmd_serve)

    bp = sub.add_parser("build", help="write a static tokens.html snapshot")
    bp.add_argument("--out", default="tokens.html")
    bp.add_argument("--project", help="default-select project by slug/path/name substring")
    bp.add_argument("--cwd", help="default-select project by exact working directory")
    bp.set_defaults(func=cmd_build)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
