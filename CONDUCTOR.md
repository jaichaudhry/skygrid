# Conductor: many tasks at once, each in its own window

The Conductor runs a *fleet*: several tasks at the same time, each with its own planner and its own window.
Browser windows, Mac apps, terminals, VS Code, Slack and Spotify can all work side by side, hand results to each
other, and take new instructions while they run, typed or spoken. Your own pointer stays yours almost all the time.

It is the main part of [Skygrid](README.md), and runs through the `freefall` command. It is a work in progress: an
early preview, for macOS only, that runs from source.

## Set up

You need macOS 14 or later on Apple silicon, Google Chrome, Python 3.11 or later, and a key for a model (see
[Use any model](FREEFALL.md#use-any-model)). From the root of this repository:

```bash
make app                                                     # the Python brain in .venv, and Freefall.app
(cd app && swift build -c release --product freefall-client) # the helper that works Mac app windows
.venv/bin/freefall conduct chrome                            # sign in once to the sites your tasks use
```

`conduct chrome` opens a Chrome of the agent's own, with its own profile. Your own Chrome is not used.

For tasks in Mac apps, give Screen Recording and Accessibility to the program you start the Conductor from (your
terminal), under System Settings > Privacy & Security.

Put your key in the environment, or as `KEY=value` lines in a `.env` file here (it is ignored by git).

## Your first fleet

```bash
.venv/bin/freefall conduct run examples/conductor/research.toml --provider openrouter:anthropic/claude-sonnet-5.5
```

It asks ChatGPT and Claude a question each, checks the weather, and looks up something ChatGPT said, all in their own
windows. A fleet is a TOML file:

```toml
[[task]]
id = "ask"
surface = "https://chatgpt.com"
trusted = true
goal = "In the message box, ask: 'What is a fjord, in two sentences?' and send it."
wait = "settle"            # wait until the answer has stopped growing
output = "page-text"       # and hand on what appeared

[[task]]
id = "note"
surface = { kind = "app", app = "Notes" }
after = ["ask"]            # starts when "ask" is done
trusted = true
goal = "Make a new note and type this into it: {ask.output}"
```

| Key | What it does |
|---|---|
| `surface` | A web address, or `{ kind = ... }`: `chrome`, `app` (any Mac app, by name), `terminal`, `vscode`, `slack`, `spotify` |
| `after` | Tasks that must be done first. Use `{id.output}` and `{id.files}` in the goal to take their results |
| `in` | A later step in another task's window |
| `trusted` | Your goal already says what to type and click, so do it without asking. Off by default |
| `wait`, `output` | `"settle"` waits for a streaming answer; `"page-text"` hands on the text that appeared |
| `files` | A folder the work ends in. The task is done when its files are there |
| `max_turns`, `max_seconds`, `model` | Limits, and a planner of its own |

More examples are in [examples/conductor](examples/conductor): `native.toml` (two Mac apps at once), `voice.toml`
(talk to the fleet), `capcut-voice.toml` (edit a video by voice) and `demo.toml` (the full eight-window demo; it uses
Google Flow credits).

## Useful options

| Option | What it does |
|---|---|
| `--side-by-side` | Arranges every window on this display. Your other apps are hidden meanwhile, and put back at the end |
| `--keep-open` | Keeps the fleet running for more instructions |
| `--start-on-voice` | Opens the windows, then waits until you say the file's `start_on` sentence |
| `--record FOLDER` | Films each window into its own movie |
| `--strips` | Shows a small status strip on every window. Nothing is drawn on your screen by default |
| `--send-ok-to NAME` | A person whose Slack direct messages need no approval |

While it runs, from another terminal:

```bash
.venv/bin/freefall conduct list                     # tasks, and questions waiting for you
.venv/bin/freefall conduct approve 3                # or: deny 3
.venv/bin/freefall conduct say "in the notes one, add a title"
.venv/bin/freefall conduct stop                     # everything, or: stop TASK
```

## Talk to it

With a fleet running, what you say to Freefall.app goes to the Conductor, which picks the window:

- "Ask ChatGPT what a fjord is."
- "In CapCut, split the clip at four seconds."
- "Tell Robin I'm running late." (Slack)
- "Yes", "send it" or "no", when it has asked you something.
- "Stop", "never mind" or "cancel".

Hold the talk shortcut (⌃Space by default), or use live mode, where the microphone stays open and a model decides
whether each sentence was meant for the Conductor.

## What it may do without asking

- **Everything the safety check flags waits for you**, unless the task is `trusted`. The other tasks keep working.
- **Windows your voice opens get limited trust.** They may type, search and move around. Paying, deleting, sending
  and other flagged clicks still ask, unless your own words asked for that delete or that chat message.
- **Slack is never trusted.** Any click it does not recognise asks. A message goes without asking only when it is
  exactly your own words to the person you named, or to someone in `--send-ok-to`. In live mode every send asks.
- **Live mode needs a clear yes.** "Okay" in the background approves nothing.
- **Stop always stops**, including windows still opening and requests still on their way.

`trusted = true` and `--yes-live` are your choice to be asked less. Page text can try to mislead a model, so do not
trust a task that reads pages you do not know and can also spend money or send things.

## What to know before you run it

- **Slack is restarted.** A fleet with a Slack task quits your Slack and reopens it with a local debugging port, then
  reopens it normally at the end. While that port is open, other programs on your Mac could control Slack.
- **Your screen goes to your model provider.** Each task sends pictures of its own window, Slack included, to the
  planner and the safety model you chose.
- **Mac apps are worked in the background where they allow it.** Some dialogs and drags only take real input: then the
  app comes to the front for a moment and your pointer moves. Keep your hands off until it goes back.
- **Logs stay on your Mac**, in `~/.freefall/conductor-logs`, with pictures of the windows. Typed text is written
  as its length only, but the pictures can show it. Delete them when you like.
- **Models cost money.** A long fleet with several windows can cost a few dollars. Start small.
- **It makes mistakes.** Watch the first run of any new fleet, and use a test project in apps like CapCut.

## How it works

Each task is Freefall's normal planner, wired to one window instead of the whole screen:

| Window | How it is worked |
|---|---|
| Browser, VS Code, Slack | Chrome's DevTools protocol, with a separate connection per window |
| Mac apps | Background input and Accessibility through `freefall-client conductor-window`, the real pointer as a fallback |
| Terminal | Its own Terminal window; permission questions of the CLI inside it come to you |
| Spotify | AppleScript, with no model |

One queue holds every approval. A status page on `127.0.0.1` shows progress and needs a token. The code is in
`src/freefall/conductor/`.

In a 30-minute test with ten windows working back to back, 1,210 of 1,217 small tasks finished. To run it yourself:
`.venv/bin/python bench/conductor_soak.py`. That is a test of simple tasks, not of long video edits.
