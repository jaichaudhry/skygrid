"""--record: each window of the fleet into its own movie, filmed by the one window helper."""

import asyncio
import json

from freefall.conductor.recorder import Recorder
from freefall.conductor.surfaces.native import NativeError


class Films:
    """The window helper's film requests, without a screen."""

    def __init__(self, broken=(), hangs=False):
        self.broken, self.hangs, self.calls, self.users = set(broken), hangs, [], 0

    async def start(self):
        self.users += 1

    async def close(self):
        self.users -= 1

    async def call(self, timeout=25, **o):
        self.calls.append(o)
        if o["op"] == "film":
            if o["name"] in self.broken:
                raise NativeError("no window at that place")
            return {"ok": True, "name": o["name"]}
        if self.hangs:
            raise NativeError("the window helper took over 45 s to film_stop")
        good = [c["name"] for c in self.calls if c["op"] == "film" and c["name"] not in self.broken]
        return {
            "ok": True,
            "stopped": [{"name": n, "ok": True, "frames": 9, "began": 5.0, "seconds": 1.5, "error": ""} for n in good],
        }


def win(name, one=False):
    return {"name": name, "pid": 7, "rect": (0, 33, 560, 430), "one": one, "view": [0, 120, 560, 343]}


def film(tmp_path, helper, *windows):
    async def go():
        r = Recorder(tmp_path, helper=helper)
        return r, await r.start(list(windows)), await r.stop()

    return asyncio.run(go())


def test_every_window_gets_its_own_movie_and_its_times_are_kept(tmp_path):
    h = Films()
    r, bad, said = film(tmp_path, h, win("notes"), win("web", one=True))
    assert bad == [] and said == f"filmed 2 windows in {r.folder}"
    assert [(c["name"], c["one"]) for c in h.calls if c["op"] == "film"] == [("notes", False), ("web", True)]
    kept = json.loads((r.folder / "windows.json").read_text())
    assert (
        kept["web"]["file"] == "web.mov" and kept["web"]["began"] == 5.0 and kept["web"]["view"] == [0, 120, 560, 343]
    )
    assert h.users == 0  # the helper is let go: the last user closes it


def test_a_window_that_cannot_be_filmed_is_said_and_the_rest_go_on(tmp_path):
    r, bad, said = film(tmp_path, Films(broken={"notes"}), win("notes"), win("web"))
    assert bad == ["notes is not filmed: no window at that place"]
    assert list(r.windows) == ["web"] and "filmed 1 windows" in said


def test_a_helper_that_does_not_close_the_movies_is_not_called_a_success(tmp_path):
    h = Films(hangs=True)
    _, _, said = film(tmp_path, h, win("notes"))
    assert "filmed 0 windows" in said and "notes (not closed)" in said and h.users == 0


def test_no_helper_means_no_film_and_the_run_goes_on(tmp_path):
    class Missing(Films):
        async def start(self):
            raise NativeError("the Freefall client is not built")

    r, bad, said = film(tmp_path, Missing(), win("notes"))
    assert bad == ["nothing is filmed: the Freefall client is not built"] and said == "" and not r.folder.exists()
