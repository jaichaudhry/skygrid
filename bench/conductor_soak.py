"""The Conductor's 10-screen soak test.

Ten tasks at once for an hour (default): ChatGPT and Claude research, three
web tasks, the agent VS Code, two Claude Code terminals (Codex stands in when
its account works), Slack (watch only: counts, no sends) and Spotify
(status only). Every round each window gets a new small task as a follow-up
in that same window. Recorded to bench/results/conductor-soak-<time>.json:
every task's result and time, approvals, and memory/CPU every 30 s.

    .venv/bin/python bench/conductor_soak.py --minutes 60            # back-to-back, every window at once

Scratch work (files the CLIs and VS Code write) goes to ~/.freefall/soak/.
Nothing is ever sent to people: Slack is watched only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import time
from pathlib import Path

from freefall.conductor.cli import OPENROUTER_DECIDER, load_env_keys
from freefall.conductor.dashboard import Dashboard
from freefall.conductor.scheduler import Conductor, ConductorConfig
from freefall.conductor.task import TaskSpec
from freefall.config import load_config
from freefall.decide import get_decider
from freefall.providers import get_provider

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = Path.home() / ".freefall" / "soak"
TOPICS = [
    "tide pools",
    "the Krebs cycle",
    "TCP slow start",
    "sourdough starters",
    "the Doppler effect",
    "B-trees",
    "photosynthesis",
    "the Rosetta Stone",
    "CRDTs",
    "volcanic glass",
    "bloom filters",
    "the Fibonacci heap",
]
SEARCHES = [
    "weather in Seattle tomorrow",
    "population of Iceland",
    "height of Mount Rainier",
    "boiling point of water at altitude",
    "who wrote Middlemarch",
    "speed of sound in air",
    "distance from Earth to the Moon",
    "largest lake in Africa",
    "melting point of tin",
    "capital of Mongolia",
    "length of the Nile",
    "year the Eiffel Tower opened",
]


def fleet(cli2: str) -> list[TaskSpec]:
    for d in ("cc1", "cc2", "vscode"):
        (SCRATCH / d).mkdir(parents=True, exist_ok=True)
    notes = SCRATCH / "vscode" / "notes.md"
    if not notes.exists():
        notes.write_text("# Soak notes\n")
    t = []
    t.append(
        TaskSpec(
            id="chatgpt",
            goal="In the message box, ask: 'In one sentence, what is a tide pool?' and send it.",
            surface={"kind": "chrome", "url": "https://chatgpt.com"},
            wait="settle",
            output="page-text",
            trusted=True,
        )
    )
    t.append(
        TaskSpec(
            id="claude",
            goal="In the message box, ask: 'In one sentence, what is a CRDT?' and send it.",
            surface={"kind": "chrome", "url": "https://claude.ai/new"},
            wait="settle",
            output="page-text",
            trusted=True,
        )
    )
    for i in (1, 2, 3):
        t.append(
            TaskSpec(
                id=f"web{i}",
                goal=f"Search for '{SEARCHES[i]}' and finish with done and a one-line answer.",
                surface={"kind": "chrome", "url": "https://duckduckgo.com"},
                trusted=True,
            )
        )
    t.append(
        TaskSpec(
            id="vscode",
            goal="Open notes.md (cmd+p, notes.md, return), go to the end (cmd+down), add a "
            "new line 'round 0', save with cmd+s. Finish when saved.",
            surface={"kind": "vscode", "folder": str(SCRATCH / "vscode")},
            trusted=True,
            max_turns=12,
        )
    )
    t.append(
        TaskSpec(
            id="cc1",
            goal="Create sq.py with a function sq(n) returning n*n, run python3 -c 'from sq import "
            "sq; print(sq(7))' and tell me the output in one line.",
            surface={
                "kind": "terminal",
                "command": str(Path.home() / ".local/bin/claude"),
                "cwd": str(SCRATCH / "cc1"),
            },
            settle_s=12,
        )
    )
    t.append(
        TaskSpec(
            id="cc2",
            goal="Create cube.py with a function cube(n) returning n**3, run python3 -c 'from cube "
            "import cube; print(cube(3))' and tell me the output in one line.",
            surface={"kind": "terminal", "command": cli2, "cwd": str(SCRATCH / "cc2")},
            settle_s=12,
        )
    )
    t.append(TaskSpec(id="slack", goal="watch", surface={"kind": "slack"}, wait="watch", wait_max_s=24 * 3600))
    t.append(TaskSpec(id="spotify", goal="status", surface={"kind": "spotify"}))
    return t


def round_goal(task_id: str, n: int) -> str | None:
    topic = TOPICS[n % len(TOPICS)]
    if task_id == "chatgpt":
        return f"In the message box, ask: 'In one sentence, what is {topic}?' and send it."
    if task_id == "claude":
        return f"In the message box, ask: 'In one sentence, why does {topic} matter?' and send it."
    if task_id.startswith("web"):
        return f"Search for '{SEARCHES[(n * 3 + int(task_id[-1])) % len(SEARCHES)]}' and finish with done and a one-line answer."
    if task_id == "vscode":
        return f"In notes.md, go to the end (cmd+down), add a new line 'round {n}', save with cmd+s. Finish when saved."
    if task_id in {"cc1", "cc2"}:
        return f"Add a function f{n}(x) returning x + {n} to round.py (create it if needed), run it once with python3 -c, and tell me the output in one line."
    if task_id == "spotify":
        return "status"
    return None  # slack: watched for the whole run


def rss_mb(pattern: str) -> float:
    out = subprocess.run(["ps", "-axo", "rss=,command="], capture_output=True, text=True).stdout
    return round(sum(int(l.split(None, 1)[0]) for l in out.splitlines() if pattern in l) / 1024, 1)


def cpu_pct(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "%cpu=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return float(out or 0)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--no-overlay", action="store_true", help="no status strips or drawings on screen")
    ap.add_argument("--round-minutes", type=float, default=0, help="0: back-to-back")
    ap.add_argument("--gap-s", type=float, default=5, help="back-to-back: pause between a window's tasks")
    ap.add_argument("--cli2", default=str(Path.home() / ".local/bin/claude"), help="second CLI (codex when it works)")
    args = ap.parse_args()

    load_env_keys(ROOT / ".env")
    cfg = load_config(None, {})
    decider = get_decider(OPENROUTER_DECIDER if cfg.api_key("openrouter") else "local", cfg)
    c = Conductor(
        ConductorConfig(
            provider=lambda t: get_provider(cfg.provider, cfg),
            decider=decider,
            overlay=not args.no_overlay,
            keep_open=True,
            max_turns=12,
            max_seconds=600,
        )
    )
    for s in fleet(args.cli2):
        c.add(s)
    dash = await Dashboard(c).start()
    print(f"status page: {dash.url}", flush=True)
    t0 = time.time()
    samples: list[dict] = []
    approvals_seen: dict[int, dict] = {}
    import os

    async def sampler():
        while True:
            samples.append(
                {
                    "t": round(time.time() - t0),
                    "agent_chrome_mb": rss_mb("agent-chrome"),
                    "agent_vscode_mb": rss_mb("agent-vscode"),
                    "conductor_mb": round(
                        int(
                            subprocess.run(
                                ["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True
                            ).stdout.strip()
                            or 0
                        )
                        / 1024,
                        1,
                    ),
                    "conductor_cpu": cpu_pct(os.getpid()),
                    "tasks": {
                        s: sum(1 for t in c.tasks.values() if t.status == s)
                        for s in ("running", "waiting", "needs-approval", "done", "failed")
                    },
                }
            )
            await asyncio.sleep(30)

    async def approver():
        # Claude Code's folder-trust question for the soak's own scratch folders is the only
        # thing answered here; anything else waits (and is counted as stuck).
        while True:
            for a in c.approvals.pending():
                approvals_seen.setdefault(a.id, a.public())
                t = c.tasks.get(a.task_id)
                cwd = (t.spec.surface.get("cwd") or "") if t else ""
                if "trust" in a.line.lower() and cwd.startswith(str(SCRATCH)):
                    c.approvals.answer(a.id, True)
                    approvals_seen[a.id]["auto"] = "scratch folder trust"
            await asyncio.sleep(1)

    WINDOWS = ("chatgpt", "claude", "web1", "web2", "web3", "vscode", "cc1", "cc2", "spotify")
    ACTIVE = {"running", "waiting", "needs-approval", "starting", "pending"}

    async def feed(base: str):
        """Back-to-back (--gap-s, default 5 s): this window's next task starts as soon as its
        last one ends. Rounds (--round-minutes N): one new task per window every N minutes."""
        n = 0
        fails = 0
        while time.time() - t0 < args.minutes * 60:
            if args.round_minutes:
                await asyncio.sleep(args.round_minutes * 60)
            last = [t for t in c.tasks.values() if t.id == base or t.id.startswith(base + "-r")][-1]
            while last.status in ACTIVE:
                await asyncio.sleep(1)
            fails = fails + 1 if last.status == "failed" else 0
            if fails >= 5:  # five in a row (an account limit, a dead window): stop feeding it
                print(f"{base}: 5 failures in a row, last: {last.error}; no more tasks for it", flush=True)
                return
            if not args.round_minutes:
                await asyncio.sleep(args.gap_s)
            if time.time() - t0 >= args.minutes * 60:
                break
            n += 1
            spec = TaskSpec(
                id=f"{base}-r{n}",
                goal=round_goal(base, n),
                surface={},
                trusted=base != "spotify",
                wait="settle" if base in {"chatgpt", "claude"} else None,
                output="page-text" if base in {"chatgpt", "claude"} else "summary",
                settle_s=12 if base.startswith("cc") else 8,
            )
            try:
                await c.add_live(spec, on=last.id)
            except Exception as exc:
                print(f"{base} #{n}: {exc}", flush=True)
                return

    async def rounds():
        await asyncio.gather(*(feed(b) for b in WINDOWS))
        for _ in range(600):  # let the last tasks finish (10 min at most)
            if not any(t.status in ACTIVE for t in c.tasks.values() if t.id != "slack"):
                break
            await asyncio.sleep(1)
        c.stop()

    bg = [asyncio.create_task(sampler()), asyncio.create_task(approver()), asyncio.create_task(rounds())]
    try:
        await c.run()
    finally:
        for b in bg:
            b.cancel()
        await dash.stop()
    tasks = [
        {
            "id": t.id,
            "status": t.status,
            "secs": round((t.ended or time.time()) - (t.started or t0), 1) if t.started else None,
            "turns": t.model_turns,
            "error": t.error,
            "log": t.log[-60:] if t.status == "failed" else None,
            "summary": None if t.spec.surface.get("kind") == "slack" else t.summary[:160],
        }
        for t in list(c.tasks.values())
    ]
    ran = [t for t in tasks if t["id"] != "slack" and t["status"] in {"done", "failed", "blocked", "stopped"}]
    ok = [t for t in ran if t["status"] == "done"]
    result = {
        "minutes": args.minutes,
        "round_minutes": args.round_minutes,
        "gap_s": args.gap_s,
        "cli2": args.cli2,
        "tasks_ran": len(ran),
        "tasks_done": len(ok),
        "success": round(len(ok) / max(1, len(ran)), 3),
        "tasks": tasks,
        "approvals": list(approvals_seen.values()),
        "samples": samples,
    }
    out = ROOT / "bench" / "results" / f"conductor-soak-{time.strftime('%Y%m%d-%H%M')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1))
    print(f"{len(ok)}/{len(ran)} tasks done ({result['success']:.0%}); results {out}", flush=True)
    return 0 if result["success"] >= 0.9 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
