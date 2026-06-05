#!/usr/bin/env python3
"""Generate synthetic Claude Code transcripts and build demo/demo.html.

The data here is entirely invented: fake project paths, fake prompts, made-up token
counts. It exercises every tokboard view (several projects, sub-agent delegation across
Opus/Sonnet/Haiku, healthy vs thrashing cache reuse) without reading or embedding any
real transcript. Re-run any time to regenerate demo/demo.html:

    python3 demo/gen_sample.py

It writes synthetic transcripts under demo/sample-projects/ in the same layout Claude
Code uses (~/.claude/projects/<slug>/<id>.jsonl plus <id>/subagents/*.jsonl), then runs
`app.py build --projects-dir demo/sample-projects` to bake them into the static page.
"""

import json
import os
import random
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(HERE, "sample-projects")
APP = os.path.join(os.path.dirname(HERE), "app.py")
OUT = os.path.join(HERE, "demo.html")

OPUS = "claude-opus-4-8"
SONNET = "claude-sonnet-4-6"
HAIKU = "claude-haiku-4-5-20251001"

# Fixed clock so regeneration is byte-stable. Each session starts a few hours after
# the previous one; steps within a session advance by a couple of minutes.
BASE = datetime(2026, 5, 28, 9, 0, tzinfo=timezone.utc)

# Deterministic, realistic-looking session ids (only the first 8 chars are shown).
_idr = random.Random(7)


def fake_id():
    return "%08x-%04x-%04x-%04x-%012x" % (
        _idr.getrandbits(32), _idr.getrandbits(16), _idr.getrandbits(16),
        _idr.getrandbits(16), _idr.getrandbits(48))


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def usage(fresh, w5, w1h, read, out):
    return {
        "input_tokens": fresh,
        "cache_creation_input_tokens": w5 + w1h,
        "cache_read_input_tokens": read,
        "output_tokens": out,
        "cache_creation": {
            "ephemeral_5m_input_tokens": w5,
            "ephemeral_1h_input_tokens": w1h,
        },
    }


def assistant(dt, model, u, cwd, branch, sidechain):
    return {
        "type": "assistant",
        "timestamp": iso(dt),
        "cwd": cwd,
        "gitBranch": branch,
        "isSidechain": sidechain,
        "message": {"model": model, "usage": u},
    }


def gen_usage(rng, i, profile, scale):
    """One step's token counts. `profile` shapes cache reuse; `scale` sizes the work.

    healthy: a big prefix written once early, then reused -- reads climb, writes stay low.
    thrash:  the prefix keeps getting rebuilt -- writes stay high, reads barely lead.
    """
    fresh = rng.randint(40, 320)
    out = rng.randint(200, 1700)
    if profile == "healthy":
        w5 = rng.randint(9000, 16000) if i == 0 else rng.randint(0, 1100)
        read = int((i + 1) * rng.randint(9000, 14000) * scale)
    else:  # thrash
        w5 = int(rng.randint(7000, 13000) * scale)
        read = int((i + 1) * rng.randint(3000, 5200) * scale)
    return usage(fresh, w5, 0, read, out)


def write_jsonl(path, records):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


# Each session: title, branch, step count, cache profile, optional sub-agents.
PROJECTS = [
    {
        "slug": "-Users-dev-acme-webshop",
        "path": "/Users/dev/acme-webshop",
        "sessions": [
            {"title": "Add coupon code validation to checkout", "branch": "feat/coupons",
             "steps": 7, "profile": "healthy", "scale": 1.0,
             "subagents": [(SONNET, 5)]},
            {"title": "Track down flaky cart-total test", "branch": "main",
             "steps": 9, "profile": "thrash", "scale": 1.0, "subagents": []},
            {"title": "Wire order-confirmation email template", "branch": "feat/emails",
             "steps": 5, "profile": "healthy", "scale": 0.8,
             "subagents": [(HAIKU, 4)]},
        ],
    },
    {
        "slug": "-Users-dev-infra-cli",
        "path": "/Users/dev/infra-cli",
        "sessions": [
            {"title": "Port the deploy script from bash to Python", "branch": "main",
             "steps": 8, "profile": "healthy", "scale": 1.1,
             "subagents": [(SONNET, 6)]},
            {"title": "Add a --dry-run flag to rollout", "branch": "feat/dry-run",
             "steps": 4, "profile": "healthy", "scale": 0.7, "subagents": []},
        ],
    },
    {
        "slug": "-Users-dev-ml-pipeline",
        "path": "/Users/dev/ml-pipeline",
        "sessions": [
            {"title": "Cache feature embeddings between runs", "branch": "perf/embeddings",
             "steps": 11, "profile": "healthy", "scale": 1.4,
             "subagents": [(SONNET, 7), (HAIKU, 5)]},
            {"title": "Document the training config schema", "branch": "docs",
             "steps": 3, "profile": "thrash", "scale": 0.5, "subagents": []},
        ],
    },
]


def build_sessions():
    clock = BASE
    session_index = 0
    for proj in PROJECTS:
        cwd = proj["path"]
        for spec in proj["sessions"]:
            rng = random.Random(1000 + session_index)
            session_id = fake_id()
            branch = spec["branch"]
            start = clock

            records = [{"type": "ai-title", "aiTitle": spec["title"]}]
            records.append({
                "type": "user", "timestamp": iso(start), "cwd": cwd, "gitBranch": branch,
                "message": {"content": [{"type": "text", "text": spec["title"] + "."}]},
            })

            t = start
            for i in range(spec["steps"]):
                t = t + timedelta(minutes=rng.randint(1, 3))
                u = gen_usage(rng, i, spec["profile"], spec["scale"])
                records.append(assistant(t, OPUS, u, cwd, branch, False))

            main_path = os.path.join(SAMPLE_DIR, proj["slug"], session_id + ".jsonl")
            write_jsonl(main_path, records)

            # Delegated turns live beside the transcript, one file per sub-agent run.
            for sub_n, (model, n_steps) in enumerate(spec["subagents"]):
                sub_records = []
                st = start + timedelta(minutes=2)
                for i in range(n_steps):
                    st = st + timedelta(minutes=rng.randint(1, 2))
                    u = gen_usage(rng, i, "healthy", spec["scale"] * 0.6)
                    sub_records.append(assistant(st, model, u, cwd, branch, True))
                sub_path = os.path.join(
                    SAMPLE_DIR, proj["slug"], session_id, "subagents",
                    "agent-%02d.jsonl" % sub_n)
                write_jsonl(sub_path, sub_records)

            clock = start + timedelta(hours=rng.randint(3, 9))
            session_index += 1
    return session_index


def main():
    if os.path.exists(SAMPLE_DIR):
        shutil.rmtree(SAMPLE_DIR)
    n = build_sessions()
    print("wrote %d synthetic chats under %s" % (n, SAMPLE_DIR))
    subprocess.run(
        [sys.executable, APP, "build", "--projects-dir", SAMPLE_DIR, "--out", OUT],
        check=True)


if __name__ == "__main__":
    main()
