"""Summarizes CPU time per thread and frame of several runs (the "x2 threads:" lines in x2_stderr.txt, which graphics/x2_metal.m writes every 600 frames).

  py tools/thread_cpu.py <run directory>... [--from 260] [--to 300] [--top 6]

Uses only lines within [from, to) seconds after the guest's entry, averages by thread name and lists the busiest threads.  Guest threads are named
g<thread number> (the main thread g-main, see os/win64); in the same game and save the numbers are the same on every run.
This is the thread CPU time the kernel records, not slowed by a sampler, and more direct than the frame rate for comparing versions: the frame rate also depends on threads waiting for each other,
the GPU and how power is divided, while the milliseconds a thread saves per frame are how much faster its own code became (at the same thermal state).
"""
import argparse
import collections
import re
from pathlib import Path

LINE = re.compile(r"x2 threads: t=([0-9.]+) ms/frame(.*)")


def load(run, lo, hi):
    acc, n = collections.defaultdict(float), 0
    for line in open(Path(run) / "x2_stderr.txt", encoding="utf-8", errors="replace"):
        m = LINE.search(line)
        if not m or not lo <= float(m.group(1)) < hi:
            continue
        p = m.group(2).split()
        for name, v in zip(p[::2], p[1::2]):
            acc[name] += float(v)
        n += 1
    return {k: v / n for k, v in acc.items()} if n else {}, n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--from", dest="lo", type=float, default=260)
    ap.add_argument("--to", dest="hi", type=float, default=1e9)
    ap.add_argument("--top", type=int, default=6)
    a = ap.parse_args()
    data = [(Path(r).name, *load(r, a.lo, a.hi)) for r in a.runs]
    total = collections.Counter()
    for _, d, _ in data:
        total.update(d)
    names = [k for k, _ in total.most_common(a.top)]
    print(f"{'run':16} {'lines':>5} " + " ".join(f"{k:>10}" for k in names) + f" {'sum':>8}")
    for run, d, n in data:
        print(f"{run:16} {n:5d} " + " ".join(f"{d.get(k, 0):10.2f}" for k in names) + f" {sum(d.values()):8.2f}")


if __name__ == "__main__":
    main()
