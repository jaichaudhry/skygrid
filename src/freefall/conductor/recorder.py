"""Films a fleet's windows, each into its own movie (--record): what lies over a window is not in its
picture, nor is anything of yours. The window helper films them, as two
processes capturing the screen at once hang; `windows.json` beside the
movies says where each window was and when its first frame came, to line them up with the run's log.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .surfaces.native import NativeError, WindowHelper


class Recorder:
    def __init__(self, folder: str | Path, helper: WindowHelper | None = None):
        self.folder = Path(folder).expanduser() / time.strftime("%Y%m%d-%H%M%S")
        self.helper = helper or WindowHelper.shared()
        self.on = False
        self.windows: dict[str, dict] = {}

    async def start(self, windows: list[dict]) -> list[str]:
        """windows: {"name", "pid", "rect", "one", "view"}. Gives back what could not be filmed, in words."""
        try:
            await self.helper.start()  # one more user of it: it stays until we stop
        except NativeError as exc:
            return [f"nothing is filmed: {exc}"]
        self.on = True
        self.folder.mkdir(parents=True, exist_ok=True)
        bad = []
        for w in windows:
            path = self.folder / f"{w['name']}.mov"
            r = await self._ask(
                {
                    "op": "film",
                    "name": w["name"],
                    "path": str(path),
                    "pid": w["pid"],
                    "rect": [float(v) for v in w["rect"]],
                    "one": bool(w.get("one")),
                },
                25,
            )
            if r.get("ok"):
                self.windows[w["name"]] = {**w, "file": path.name}
            else:
                bad.append(f"{w['name']} is not filmed: {r.get('error', 'no answer')}")
        self._save()
        return bad

    async def _ask(self, obj: dict, timeout: float) -> dict:
        try:
            return await self.helper.call(timeout=timeout, **obj)
        except (NativeError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def _save(self) -> None:
        (self.folder / "windows.json").write_text(json.dumps(self.windows, indent=1))

    async def stop(self) -> str:
        """Closes the movies; one line on how it went."""
        if not self.on:
            return ""
        r = await self._ask({"op": "film_stop"}, 45)
        done = r.get("stopped") or []
        for m in done:
            if m.get("name") in self.windows:
                self.windows[m["name"]].update(
                    {k: m[k] for k in ("ok", "frames", "began", "seconds", "error") if k in m}
                )
        self._save()
        self.on = False
        await self.helper.close()
        good = [m["name"] for m in done if m.get("ok")]
        lost = [f"{n} ({self.windows[n].get('error') or 'not closed'})" for n in self.windows if n not in good]
        return f"filmed {len(good)} windows in {self.folder}" + (f"; trouble with {', '.join(lost)}" if lost else "")
