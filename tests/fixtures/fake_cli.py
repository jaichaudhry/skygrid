"""A stand-in for Claude Code / Codex in tests: reads a request, works for a
moment, asks a yes/no permission question, then reports the outcome."""

import sys
import termios
import time
import tty


def key() -> str:
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        return sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


print("fake-cli ready", flush=True)
while True:
    line = sys.stdin.readline()
    if not line:
        break
    req = line.strip()
    if not req:
        continue
    print(f"Working on: {req}", flush=True)
    for i in range(3):
        time.sleep(0.3)
        print(f"  step {i + 1}/3", flush=True)
    print("Do you want to proceed?\n❯ 1. Yes\n  2. No", flush=True)
    k = key()
    print("Wrote result.txt" if k in "\r\n" else "Cancelled by user", flush=True)
    print(f"Finished: {req}", flush=True)
