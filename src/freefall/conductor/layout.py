"""Tile the fleet's windows into a grid over the main display."""

from __future__ import annotations

import math
import random

MENU_BAR = 33


def display_size() -> tuple[int, int]:
    try:
        from AppKit import NSScreen  # type: ignore

        f = NSScreen.mainScreen().frame()
        return int(f.size.width), int(f.size.height)
    except Exception:
        return 1728, 1117


def grid(n: int, size: tuple[int, int] | None = None, top: int = MENU_BAR) -> list[tuple[int, int, int, int]]:
    """n tiles (left, top, width, height), filled row by row, as square-ish
    as the display allows: 4 -> 2x2, 6 -> 3x2, 10 -> 4x3."""
    if n <= 0:
        return []
    w, h = size or display_size()
    cols = max(1, math.ceil(math.sqrt(n * w / max(1, h - top))))
    cols = min(cols, n)
    rows = math.ceil(n / cols)
    tw, th = w // cols, (h - top) // rows
    return [((i % cols) * tw, top + (i // cols) * th, tw, th) for i in range(n)]


Rect = tuple[int, int, int, int]  # left, top, width, height
CHROME_MIN = (560, 430)  # smaller than this, web pages stop being usable
TOGETHER = 20  # how much worse it is to cover a window at work than one that is done (or not begun)


def overlap(a: Rect, b: Rect) -> int:
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def side_by_side(
    sizes: dict[str, tuple[int, int]],
    turns: set[frozenset[str]] = frozenset(),
    work: dict[str, int] | None = None,
    size: tuple[int, int] | None = None,
    top: int = MENU_BAR,
) -> dict[str, Rect]:
    """A place for every window, from the smallest size each one takes (CapCut stops at 1268x650,
    so equal tiles can't work). `turns` holds the pairs that never work at the same time: when
    there is no room for everything, those share a place, and windows at work stay uncovered as
    far as the display allows, the longest-working ones first (`work`, in steps). What room is
    left goes to the windows next to it."""
    w, h = size or display_size()
    need = {k: (min(int(a), w), min(int(b), h - top)) for k, (a, b) in sizes.items()}
    by_area = sorted(need, key=lambda k: -need[k][0] * need[k][1])
    best: tuple[float, dict[str, Rect]] | None = None
    # The largest first, then each other window taken early in turn, then a fixed set of shuffles
    # (the same fleet always lands the same way). A few seconds; every order would take minutes.
    orders = [by_area]
    for i in range(1, len(by_area)):
        for j in range(i):
            order = list(by_area)
            order.insert(j, order.pop(i))
            orders.append(order)
    rng = random.Random(1)
    orders += [rng.sample(by_area, len(by_area)) for _ in range(4000)]
    for order in orders:
        placed: dict[str, Rect] = {}
        total = 0.0
        for k in order:
            cost, _, _, rect = min(_options(k, need[k], placed, turns, work or {}, w, h, top))
            placed[k] = rect
            total += cost
            if best is not None and total >= best[0]:
                break
        else:
            best = (total, placed)
        if best is not None and best[0] == 0:
            break
    return _grown(best[1], turns, w, h, top) if best else {}


def _options(
    k: str, need: tuple[int, int], placed: dict[str, Rect], turns, work: dict[str, int], w: int, h: int, top: int
):
    kw, kh = need
    xs, ys = {0, w - kw}, {top, h - kh}
    for x, y, pw, ph in placed.values():
        xs |= {x, x + pw, x - kw, x + pw - kw}
        ys |= {y, y + ph, y - kh, y + ph - kh}
    for x in xs:
        for y in ys:
            if x < 0 or y < top or x + kw > w or y + kh > h:
                continue
            r = (x, y, kw, kh)
            cost = sum(
                overlap(r, q) * (1 if frozenset((k, o)) in turns else TOGETHER * min(work.get(k, 1), work.get(o, 1)))
                for o, q in placed.items()
            )
            yield cost, y, x, r


def _grown(placed: dict[str, Rect], turns, w: int, h: int, top: int) -> dict[str, Rect]:
    """Each window out to the next window or the display's edge, never covering more of another,
    except one whose place it already shares."""
    out = dict(placed)
    for k in sorted(out, key=lambda k: out[k][2] * out[k][3]):  # the smallest gain the most
        own = out[k][2] * out[k][3]
        others = [
            q for o, q in out.items() if o != k and not (frozenset((k, o)) in turns and overlap(out[k], q) * 2 > own)
        ]
        covers = [overlap(out[k], q) for q in others]

        def fits(r: Rect, others: list = others, covers: list = covers) -> bool:
            return all(overlap(r, q) <= c for q, c in zip(others, covers))

        x, y, kw, kh = out[k]
        rights = sorted({w, *(q[0] for q in others)}, reverse=True)
        kw = next((r - x for r in rights if r > x + kw and fits((x, y, r - x, kh))), kw)
        lefts = sorted({0, *(q[0] + q[2] for q in others)})
        x, kw = next(((n, x + kw - n) for n in lefts if n < x and fits((n, y, x + kw - n, kh))), (x, kw))
        downs = sorted({h, *(q[1] for q in others)}, reverse=True)
        kh = next((b - y for b in downs if b > y + kh and fits((x, y, kw, b - y))), kh)
        ups = sorted({top, *(q[1] + q[3] for q in others)})
        y, kh = next(((n, y + kh - n) for n in ups if n < y and fits((x, n, kw, y + kh - n))), (y, kh))
        out[k] = (x, y, kw, kh)
    return out
