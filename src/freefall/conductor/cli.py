"""`freefall conduct`: run a fleet of tasks and steer it while it runs.

    freefall conduct chrome              open the agent Chrome to sign in once
    freefall conduct run fleet.toml      run every task in the file
    freefall conduct list                tasks and pending approvals
    freefall conduct approve 3 | deny 3  answer approval 3
    freefall conduct stop [TASK]         stop one task, or all

A fleet file:

    [[task]]
    id = "research"
    surface = "https://chatgpt.com"
    goal = "Ask: what changed in the EU AI Act this month? Send it."
    wait = "settle"          # then wait, with no model calls, for the answer
    output = "page-text"     # hand the answer to tasks that come after

    [[task]]
    id = "notes"
    surface = "https://docs.new"
    after = ["research"]
    goal = "Write a five-bullet summary of: {research.output}"
"""

from __future__ import annotations

import asyncio
import json
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from .dashboard import DEFAULT_PORT, STATE_FILE
from .task import TaskSpec


# The safety check when the configured decider has no key but OpenRouter does.
OPENROUTER_DECIDER = "structured:openrouter:anthropic/claude-haiku-5.5"

# Key names `conduct run` takes from a .env file; nothing else is read.
ENV_KEYS = ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")


def _model_of(t) -> str:
    """A task's own planner; a follow-up uses its window's (the task it follows)."""
    m = getattr(t.spec, "model", "")
    return m


def load_env_keys(path: Path) -> list[str]:
    """Put API keys from a KEY=value file into the environment (a variable
    already set wins). Returns the names loaded, never the values."""
    import os

    if not path.is_file():
        return []
    loaded = []
    for line in path.read_text(encoding="utf-8").splitlines():
        name, eq, value = line.strip().removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip().strip("'\"")
        if eq and name in ENV_KEYS and value and not os.environ.get(name):
            os.environ[name] = value
            loaded.append(name)
    return loaded


def load_fleet(path: str | Path) -> list[TaskSpec]:
    data = tomllib.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    tasks = data.get("task") or []
    if not tasks:
        raise ValueError(f"{path}: no [[task]] entries")
    return [TaskSpec.from_dict(t) for t in tasks]


def start_sentence(path: str | Path) -> str:
    """The fleet file's `start_on`: what you say to start it with --start-on-voice."""
    return str(tomllib.loads(Path(path).expanduser().read_text(encoding="utf-8")).get("start_on") or "").strip()


def add_parser(sub) -> None:
    p = sub.add_parser("conduct", help="run many tasks at once, each in its own window (Conductor)")
    cs = p.add_subparsers(dest="conduct_cmd", required=True)
    r = cs.add_parser("run", help="run every task in a fleet file")
    r.add_argument("fleet", help="fleet TOML file")
    r.add_argument("--config", help="TOML config path")
    r.add_argument("--provider", help="planner vendor:model (default: the config's)")
    r.add_argument("--decider", help="safety decider (default: the config's; local when its key is missing)")
    r.add_argument(
        "--port", type=int, help=f"status page port on 127.0.0.1 (default {DEFAULT_PORT}, or any free one; 0 = any)"
    )
    r.add_argument("--concurrency", type=int, default=10, help="planners running at the same time")
    r.add_argument("--max-turns", type=int, default=30)
    r.add_argument("--no-tile", action="store_true", help="leave windows where Chrome puts them")
    r.add_argument(
        "--side-by-side",
        action="store_true",
        help="arrange every window on this display, your own apps' too (put back at the end)",
    )
    r.add_argument("--keep-open", action="store_true", help="keep running for `conduct say` until stopped")
    r.add_argument(
        "--send-ok-to",
        action="append",
        default=[],
        metavar="NAME",
        help="a Slack DM whose sends need no approval (also: ~/.freefall/send_ok_to.txt)",
    )
    r.add_argument(
        "--no-overlay",
        action="store_true",
        help="no drawings on screen at all (the Mac app's overlay, when it is built)",
    )
    r.add_argument(
        "--strips",
        action="store_true",
        help="show a status strip on every window (off by default; drawings show only when a task asks)",
    )
    r.add_argument(
        "--record",
        metavar="FOLDER",
        default="",
        help="film each window into its own movie there (side by side is on with it)",
    )
    r.add_argument(
        "--start-on-voice",
        action="store_true",
        help="open the windows, then wait until you say the fleet file's start_on sentence",
    )
    r.add_argument("--yes-live", action="store_true", help="skip the start confirmation")
    r.add_argument(
        "--env-file",
        default=str(Path(__file__).resolve().parents[3] / ".env"),
        help="read API keys (KEY=value lines) from this file (default: the repo's .env)",
    )
    ch = cs.add_parser("chrome", help="open the agent Chrome profile to sign in to sites once")
    ch.add_argument("sites", nargs="*", help="pages to open (default: ChatGPT and Claude)")
    cs.add_parser("list", help="tasks and pending approvals of the running fleet")
    for verb in ("approve", "deny"):
        a = cs.add_parser(verb, help=f"{verb} a pending approval")
        a.add_argument("id", type=int)
        if verb == "approve":
            a.add_argument("--option", type=int, help="for a menu question: the number of the option to choose")
    say = cs.add_parser("say", help='tell the running fleet something: "in the slack one, ..." or a new window')
    say.add_argument("text")
    say.add_argument("--on", help="the task whose window it is for (default: worked out from the text)")
    say.add_argument(
        "--new",
        choices=["chrome", "terminal", "vscode", "slack", "spotify"],
        help="open a new window of this kind for it instead",
    )
    say.add_argument("--url", help="with --new chrome: the page to open")
    say.add_argument("--command", help="with --new terminal: the CLI to run (default claude)")
    say.add_argument("--cwd", help="with --new terminal: its folder")
    say.add_argument("--trusted", action="store_true", help="typing and Return go through without asking")
    s = cs.add_parser("stop", help="stop one task, or every task")
    s.add_argument("task", nargs="?")
    p.set_defaults(func=cmd_conduct)


def _running() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        raise SystemExit("no Conductor is running (start one with: freefall conduct run fleet.toml)") from None


def _call(path: str, post: bool = False, body: dict | None = None, timeout: float = 5) -> dict:
    st = _running()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        st["url"].rstrip("/") + path,
        method="POST" if post else "GET",
        data=data,
        headers={"X-Conductor-Token": st["token"]},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code}


def cmd_conduct(args) -> int:
    c = args.conduct_cmd
    if c == "run":
        return asyncio.run(_run(args))
    if c == "chrome":
        from .chrome import AgentChrome

        ch = AgentChrome()
        ch.launch()
        asyncio.run(_sign_in_window(ch, args.sites or ["https://chatgpt.com/", "https://claude.ai/login"]))
        print(
            f"Agent Chrome is in front with sign-in tabs (profile {ch.profile}).\n"
            "Sign in, then leave it open or quit it (Cmd+Q)."
        )
        return 0
    if c == "list":
        s = _call("/state")
        for t in s["tasks"]:
            extra = t["summary"] or t["error"] or (t["log"][-1] if t["log"] else "")
            print(f"{t['id']:<16} {t['status']:<15} {t['turns']:>3} turns  {extra[:90]}")
        for a in s["approvals"]:
            print(f"  approval {a['id']}: [{a['task']}] {a['line']}  ({a['reason']})")
            for n, o in enumerate(a.get("options") or [], 1):
                print(f"      --option {n}: {o}")
        return 0
    if c in {"approve", "deny"}:
        opt = getattr(args, "option", None)
        ok = _call(f"/{c}/{args.id}" + (f"?option={opt}" if opt else ""), post=True).get("ok")
        print(
            f"{'approved' if c == 'approve' else 'denied'} {args.id}" + (f" (option {opt})" if opt else "")
            if ok
            else f"not answered: no pending approval {args.id}, or it is a menu (choose with --option N)"
        )
        return 0 if ok else 1
    if c == "say":
        body: dict = {"text": args.text, "trusted": args.trusted}
        if args.on:
            body["on"] = args.on
        if args.new:
            new = {"kind": args.new}
            for k in ("url", "command", "cwd"):
                if getattr(args, k):
                    new[k] = getattr(args, k)
            body["new"] = new
        r = _call("/say", post=True, body=body, timeout=90)
        if r.get("ok"):
            where = f"in {r['on']}'s window" if r.get("on") else "in a new window"
            # No task: the sentence a waiting fleet starts on.
            print(f"task {r['task']} started {where}" if r.get("task") else r.get("reply") or "ok")
            return 0
        if r.get("which"):
            print(f"which one? {', '.join(r['which'])}  (say it again with --on TASK)")
        else:
            print(f"not routed: {r.get('reason')} (name the task with --on, or open one with --new)")
        return 1
    if c == "stop":
        ok = _call(f"/stop/{args.task or ''}", post=True).get("ok")
        print("stopped" if ok else f"no task {args.task}")
        return 0 if ok else 1
    return 2


async def _sign_in_window(ch, sites: list[str]) -> None:
    """One new window with a tab per site, brought to the front."""
    from .cdp import CdpSession, http_json

    first = await ch.new_window(sites[0], (80, 60, 1300, 900))
    browser = await CdpSession(http_json(ch.port, "/json/version")["webSocketDebuggerUrl"]).open()
    try:
        for url in sites[1:]:
            await browser.call("Target.createTarget", url=url)
    finally:
        await browser.close()
    page = await CdpSession(first["webSocketDebuggerUrl"]).open()
    try:
        await page.call("Page.bringToFront")
    finally:
        await page.close()
    import subprocess

    out = subprocess.run(["pgrep", "-f", f"--user-data-dir={ch.profile}"], capture_output=True, text=True).stdout
    pid = min((int(p) for p in out.split()), default=None)  # the browser process starts first
    if pid:  # raise the agent Chrome above your other windows
        subprocess.run(
            [
                "osascript",
                "-e",
                f'tell application "System Events" to set frontmost of (first process whose unix id is {pid}) to true',
            ],
            capture_output=True,
            timeout=10,
        )


async def _dashboard(conductor, port: int | None):
    """The status page on `port`; with none chosen, the usual one or, when taken, any free one
    (the app and the CLI read the address from the state file)."""
    from .dashboard import Dashboard

    try:
        return await Dashboard(conductor, port=DEFAULT_PORT if port is None else port).start()
    except OSError as exc:
        if port is not None:
            raise SystemExit(f"port {port} is taken ({exc.strerror}): leave --port out to use a free one") from None
        return await Dashboard(conductor, port=0).start()


def where_it_acts(specs) -> str:
    """What the fleet will touch, said before you agree to start it."""
    kinds = {s.surface.get("kind", "chrome") for s in specs if not s.within}
    apps = sorted({s.surface["app"] for s in specs if s.surface.get("app")})
    out = []
    if "chrome" in kinds:
        out.append("Web tasks act in the agent's own Chrome, not yours.")
    if apps:
        out.append(f"They also work in your own apps: {', '.join(apps)}.")
    if "slack" in kinds:
        out.append("Your Slack is quit and reopened with a local debugging port, and put back at the end.")
    return " ".join(out)


async def _run(args) -> int:
    from ..config import load_config
    from ..decide import get_decider
    from ..providers import get_provider
    from .scheduler import Conductor, ConductorConfig

    specs = load_fleet(args.fleet)
    start_on = start_sentence(args.fleet) if args.start_on_voice else ""
    if args.start_on_voice and not start_on:
        raise ValueError(f'{args.fleet}: --start-on-voice needs a start_on = "..." line above the tasks')
    for name in load_env_keys(Path(args.env_file).expanduser()):
        print(f"key {name} read from {args.env_file}")
    overrides = {k: v for k, v in {"provider": args.provider, "decider": args.decider}.items() if v}
    cfg = load_config(args.config, overrides)
    from ..cli import _vendor_has_key

    spec = cfg.decider
    if not _vendor_has_key(cfg, spec):
        # The offline decider cannot tell a chat box from a payment form and
        # asks about almost every line; a model judges each line in context.
        fallback = OPENROUTER_DECIDER if cfg.api_key("openrouter") else "local"
        print(f"safety decider {spec}: no key, using {fallback}")
        spec = fallback
    decider = get_decider(spec, cfg)
    get_provider(cfg.provider, cfg)  # fail now, not inside ten tasks, when the planner is not set up

    print(f"{len(specs)} tasks, planner {cfg.provider}. {where_it_acts(specs)}")
    if not args.yes_live:
        if input("Start? Type yes: ").strip().lower() != "yes":
            return 1
    conductor = Conductor(
        ConductorConfig(
            provider=lambda t: get_provider(_model_of(t) or cfg.provider, cfg),
            decider=decider,
            max_turns=args.max_turns,
            concurrency=args.concurrency,
            tile=not args.no_tile,
            side_by_side=args.side_by_side or bool(args.record),
            record=args.record,
            keep_open=args.keep_open,
            overlay=not args.no_overlay,
            strips=args.strips,
            send_ok_to=args.send_ok_to,
            start_on=start_on,
        )
    )
    conductor.freefall_cfg = cfg  # live mode asks Claude with these keys
    for s in specs:
        conductor.add(s)
    conductor.validate()
    dash = await _dashboard(conductor, args.port)
    print(f"status page: {dash.link}")
    try:
        await conductor.run()
    except KeyboardInterrupt:
        conductor.stop()
    finally:
        await dash.stop()
    for t in conductor.tasks.values():
        print(f"{t.id:<16} {t.status:<10} {t.summary or t.error or ''}")
    return 0 if all(t.status == "done" for t in conductor.tasks.values()) else 1
