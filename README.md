<h1 align="center">Skygrid</h1>

<p align="center"><b>One request. Many windows, all working at once.</b></p>

https://github.com/user-attachments/assets/08cc42b5-f6d4-4f5c-b333-02a177469196

<p align="center"><sub>Real screen recordings, sped up and cut from more than one run. The voice is AI.</sub></p>

> **🚧 Work in progress.** Skygrid is an early preview. It runs from source on macOS only, things will break and change,
> and it makes mistakes. Model calls cost money, so start with something small and watch the first run.

Skygrid is an open-source agent for your Mac that works in many windows at the same time: browser tabs and real Mac
apps, side by side. Ask by typing or talking. Each window gets its own planner, and the windows hand their results to
each other.

It is built on [Freefall](https://github.com/walidboulanouar/freefall), with [thanks](#thank-you-freefall).

In our demo, eight windows share one job: ChatGPT and Claude write, a browser does research, Google Flow films a short
story, CapCut edits it, and Notes and Reminders keep the results.

## What it does

- **Many windows at once.** Browser windows, Mac apps, terminals, VS Code, Slack and Spotify.
- **Any Mac app, by name.** There is no code for a particular app behind Notes, Reminders or CapCut: the agent looks at
  the window and works it.
- **Your pointer stays yours, almost always.** Mac apps are worked in the background. Some dialogs and drags only take
  real input; then the app comes to the front for a moment.
- **Windows work together.** A step can wait for another one and use its answer or its files.
- **Talk while it runs.** "In CapCut, split the clip at four seconds." "Stop."
- **It asks first.** What the safety check flags waits for your yes, unless you marked that task as trusted.
- **Any model.** OpenAI, Anthropic, Google Gemini, OpenRouter, or one running on your own machine.

## Try it

You need macOS 14 or later on Apple silicon, the Command Line Tools (`xcode-select --install`), Google Chrome,
Python 3.11 or later, and a key for a model.

```bash
git clone https://github.com/jaichaudhry/skygrid && cd skygrid
make app                                                     # the Python brain and the Mac app
(cd app && swift build -c release --product freefall-client) # the helper that works Mac app windows
echo "OPENROUTER_API_KEY=your-key" > .env                    # stays on your Mac, ignored by git
.venv/bin/freefall conduct chrome                            # sign in once to the sites your tasks use
```

Then run four windows at once:

```bash
.venv/bin/freefall conduct run examples/conductor/research.toml --provider openrouter:anthropic/claude-sonnet-5.5
```

For tasks in Mac apps, first give your terminal Screen Recording and Accessibility under System Settings > Privacy &
Security.

The command is still called `freefall`, and so is the Mac app, because Skygrid is built on Freefall. The part that runs
many windows is called the Conductor.

**[Read the guide](CONDUCTOR.md)** before a bigger run. It covers writing your own tasks, voice, what Skygrid may do
without asking, and what leaves your Mac.

## Thank you, Freefall

Skygrid exists because of [Freefall](https://github.com/walidboulanouar/freefall). Thank you to Walid Boulanouar and
every Freefall contributor for building it, and for sharing it under the MIT license.

Skygrid is a fork. The voice, the screen reading, the planning, the safety checks and the Mac app are all Freefall's
work. Skygrid adds the Conductor on top: many tasks at once, each in its own window. If you like Skygrid, please
[give Freefall a star](https://github.com/walidboulanouar/freefall) too.

Freefall's own README is kept in [FREEFALL.md](FREEFALL.md). The downloads, installers, website and sponsors named
there are Freefall's and do not include Skygrid. If you want one agent for your whole screen, or Windows or Linux, use
Freefall.

Skygrid is an independent project. It is not affiliated with or endorsed by Freefall, OpenAI, Anthropic, Google, or the
makers of the apps it works with. It is also not connected to other companies or products named SkyGrid.

## License

MIT. See [LICENSE](LICENSE).
