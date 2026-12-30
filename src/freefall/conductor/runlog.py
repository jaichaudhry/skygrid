"""One folder per Conductor run, with everything needed to find out afterwards why a window
failed, without running it again (a full demo costs about $5 of model calls and Flow credits).

    ~/.freefall/conductor-logs/20261221-140502/
        summary.json          every task: status, turns, time, error, planner cost; credits used
        <task>.log            the task's notes (what the status page shows)
        <task>.jsonl          Freefall's event log: each turn's context, the planner's whole reply,
                              tokens and cost, timings, done checks
        frames/<task>/NNN.jpg the screenshot each planner turn was made from, and the last one
        helper.log            native window helper calls that were slow or failed
    ~/.freefall/conductor-logs/latest -> that folder

Logs hold typed text and screenshots of your windows: the folder is yours only (0700).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from . import task as T

SLOW_HELPER_S = 3.0  # a helper call slower than this is written to helper.log

LONG_RUN = 200  # with more tasks than this the summary is written at most once a second

CURRENT: "RunLog | None" = None


class RunLog:
    def __init__(self, root: Path | None = None) -> None:
        root = Path(root or T.LOG_DIR)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        d, n = root / stamp, 1
        while d.exists():
            n += 1
            d = root / f"{stamp}-{n}"
        d.mkdir(mode=0o700)
        self.dir = d
        self.started = time.time()
        self.credits_start: float | None = None
        self._summary_at = 0.0
        latest = root / "latest"
        try:
            if latest.is_symlink() or latest.exists():
                latest.unlink()
            latest.symlink_to(d.name)
        except OSError:
            pass

    def task_log(self, task_id: str) -> Path:
        return self.dir / f"{task_id}.log"

    def frame(self, task_id: str, turn: int | str, jpeg: bytes) -> None:
        try:
            f = self.dir / "frames" / task_id
            f.mkdir(mode=0o700, parents=True, exist_ok=True)
            name = f"{turn:03d}.jpg" if isinstance(turn, int) else f"{turn}.jpg"
            (f / name).write_bytes(jpeg)
        except OSError:
            pass

    def helper(self, line: str) -> None:
        try:
            with open(self.dir / "helper.log", "a") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {line}\n")
        except OSError:
            pass

    def task_cost(self, task_id: str) -> tuple[float, int, int]:
        """The planner's cost ($), input and output tokens, summed from the task's event log."""
        cost, tin, tout = 0.0, 0, 0
        p = self.dir / f"{task_id}.jsonl"
        if not p.exists():
            return cost, tin, tout
        for line in p.read_text(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "turn_done":
                cost += float(ev.get("cost") or 0)
                tin += int(ev.get("input_tokens") or 0)
                tout += int(ev.get("output_tokens") or 0)
        return cost, tin, tout

    def write_summary(self, tasks: dict[str, Any], final: bool = False, credits_end: float | None = None) -> None:
        if not final and len(tasks) > LONG_RUN and time.monotonic() - self._summary_at < 1:
            return
        self._summary_at = time.monotonic()
        rows = {}
        total = 0.0
        for i, t in tasks.items():
            row: dict[str, Any] = {
                "status": t.status,
                "turns": t.model_turns,
                "error": (t.error or "")[:300],
                "summary": (t.summary or "")[:300],
                "started": t.started,
                "ended": t.ended,
                "seconds": round(t.ended - t.started) if t.started and t.ended else None,
            }
            if final:
                cost, tin, tout = self.task_cost(i)
                row.update(planner_cost=round(cost, 4), input_tokens=tin, output_tokens=tout)
                total += cost
            rows[i] = row
        out: dict[str, Any] = {"started": self.started, "final": final, "tasks": rows}
        if final:
            out["planner_cost"] = round(total, 4)
            if self.credits_start is not None and credits_end is not None:
                # Every model call of the run (planners, done checks, the gate), from OpenRouter's balance.
                out["openrouter_spent"] = round(self.credits_start - credits_end, 4)
        try:
            tmp = self.dir / "summary.json.tmp"
            # Rewritten at every status change: only the last one is laid out for reading (indent is slow).
            tmp.write_text(json.dumps(out, indent=1 if final else None, default=str))
            os.replace(tmp, self.dir / "summary.json")
        except OSError:
            pass


def openrouter_credits() -> float | None:
    """OpenRouter's balance left, or None (no key, offline)."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        return None
    try:
        import httpx

        r = httpx.get("https://openrouter.ai/api/v1/credits", headers={"Authorization": f"Bearer {key}"}, timeout=10)
        d = r.json().get("data") or {}
        return float(d["total_credits"]) - float(d["total_usage"])
    except Exception:
        return None
