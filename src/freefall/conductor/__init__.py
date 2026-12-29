"""Conductor: many tasks at once, each on its own surface (a browser tab or
window, a native app window, a terminal), with one approvals queue.

Each task runs Freefall's normal planner (brain/loop.py) wired to its own
surface instead of the whole screen, so tasks never share the real cursor.
See CONDUCTOR.md for how to use it and which channel each kind of window uses.
"""
