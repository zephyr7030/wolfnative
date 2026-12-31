"""Summarize the frame timeline printed by X2_FRAME_TRACE=<present> (graphics/x2_metal.m).

For each frame: Present entered, drawable acquired, drawable on screen, and the
GPU start/end of its command buffers.  Prints the medians that explain a frame
rate: how long the GPU works, how long a finished frame takes to reach the
screen, how long a drawable stays taken, and the rate three drawables allow.

Usage: py tools/frame_trace.py <run directory or x2_stderr.txt>...
"""
import re
import statistics as st
import sys
from pathlib import Path

LINE = re.compile(r"^x2 frame: (\d+) enter (\S+) got (\S+) shown (\S+)(.*)$")


def frames(path):
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LINE.match(line)
        if m:
            bufs = [tuple(map(float, b.split())) for b in m[5].split("|") if b.strip()]
            out.append((float(m[2]), float(m[3]), float(m[4]), bufs))
    return out


def report(path):
    fs = [f for f in frames(path) if f[2] > 0 and f[1] > 0 and all(b[2] > 0 for b in f[3]) and f[3]]
    if len(fs) < 3:
        print(f"{path}: no timeline")
        return
    enter = [f[0] for f in fs]
    shown = [f[2] for f in fs]
    gap = [b - a for a, b in zip(shown, shown[1:])]
    start = [min(b[1] for b in f[3]) for f in fs]
    end = [max(b[2] for b in f[3]) for f in fs]
    held = [shown[i + 1] - fs[i][1] for i in range(len(fs) - 1)]
    print(f"{path}: {len(fs)} frames, shown at {1000 * (len(fs) - 1) / (shown[-1] - shown[0]):.1f} fps")
    print("  ms between frames shown:", " ".join(f"{k}×{n}" for k, n in sorted(
        {g: sum(round(x / 16.67) == g for x in gap) for g in {round(x / 16.67) for x in gap}}.items())), "(in steps of 16.7 ms)")
    row = lambda name, v: print(f"  {name:<28} median {st.median(v):6.1f}  p90 {sorted(v)[int(len(v) * .9)]:6.1f}")
    row("enter Present -> shown", [s - e for s, e in zip(shown, enter)])
    row("GPU start -> end", [b - a for a, b in zip(start, end)])
    row("GPU end -> shown", [s - e for s, e in zip(shown, end)])
    row("drawable held (to next shown)", held)
    print(f"  frame rate limit with 3 drawables: about {3000 / st.mean(held):.1f} fps")


for arg in sys.argv[1:]:
    p = Path(arg)
    report(p / "x2_stderr.txt" if p.is_dir() else p)
