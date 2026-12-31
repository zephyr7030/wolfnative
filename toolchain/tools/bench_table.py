"""Compares fixed time windows of several benchmark runs side by side: work per frame (instructions), energy, frame time.

  py tools/bench_table.py <run directory>... [--window 110:166] [--window 178:238]

Time counts from the first frame in x2_perf.csv (input scripts also count from startup, so runs line up).  Needs X2_PERF_CAPTURE=1 and
X2_THREAD_COUNTS=1.  First check that draws agree (same picture), then compare Mi/frame and mJ/frame; frame time and GHz
also depend on how hot the device is.  low1s = frames in the slowest second; p95/p99 = percentiles of the time between Presents (ms).
record = guest threads 3 to 9 by instructions, summed; sys = threads spending more than half their time in the system, summed.
"""
import argparse
import collections
import csv
import statistics
import sys
from pathlib import Path


def load(run):
    with open(run / "x2_perf.csv", newline="") as f:
        frames = [r for r in csv.DictReader(f) if r["thermal"]]
    with open(run / "x2_threads.csv", newline="") as f:
        rows = [r for r in csv.DictReader(f) if r["low_power"]]
    return frames, rows


def window(frames, rows, lo, hi):
    t0 = int(frames[0]["present_ns"])
    ticks = sorted({int(r["ns"]) for r in rows})
    inside = [t for t in ticks if lo <= (t - t0) / 1e9 < hi]
    if len(inside) < 3:
        return None
    start, end = inside[0], inside[-1]          # each row covers the time from the previous sample to this one
    fr = [r for r in frames if start < int(r["present_ns"]) <= end]
    n, secs = len(fr), (end - start) / 1e9
    th = collections.defaultdict(lambda: [0] * 5)
    for r in rows:
        if start < int(r["ns"]) <= end:
            v = th[r["thread"]]
            user, system = int(r["user_ns"]), int(r["system_ns"])
            for i, x in enumerate((int(r["instructions"]), int(r["cycles"]), user + system, system, int(r["energy_nj"]))):
                v[i] += x
    p = th.pop("process")
    order = sorted(th.values(), key=lambda v: -v[0])
    mi = lambda v: v[0] / n / 1e6
    avg = lambda k: statistics.fmean(float(r[k]) for r in fr)
    main_t, rest = th.get("g-main", [0] * 5), [v for k, v in th.items() if k != "g-main"]
    render = max(rest, key=lambda v: v[0])
    guests = [v for v in order if v is not main_t and v is not render and v[3] < v[2] / 2]
    ms = sorted((int(b["present_ns"]) - int(a["present_ns"])) / 1e6 for a, b in zip(fr, fr[1:]))
    second = collections.Counter((int(r["present_ns"]) - start) // 10**9 for r in fr)
    second.pop(max(second), None)               # the last second is incomplete
    return {"fps": n / secs, "low1s": min(second.values()), "p95": ms[int(len(ms) * .95)], "p99": ms[int(len(ms) * .99)],
            "frame": secs * 1e3 / n, "gpu": avg("gpu_ms"), "replay": avg("replay_ms"), "draws": avg("draws"),
            "Mi": mi(p), "main": mi(main_t), "render": mi(render), "record": sum(map(mi, guests[:7])),
            "other": sum(map(mi, guests[7:])), "sys": sum(mi(v) for v in order if v[3] >= v[2] / 2),
            "W": p[4] / secs / 1e9, "mJ": p[4] / n / 1e6, "GHz": main_t[1] / max(1, main_t[2])}


def by_draws(frames, lo, hi, step=500):
    """{draw count bin: (frames, mean ms between presents)}: compares runs whose views differ."""
    t0 = int(frames[0]["present_ns"])
    bins = collections.defaultdict(list)
    for a, b in zip(frames, frames[1:]):
        if lo <= (int(b["present_ns"]) - t0) / 1e9 < hi:
            ms = (int(b["present_ns"]) - int(a["present_ns"])) / 1e6
            if ms < 100:
                bins[int(float(b["draws"])) // step * step].append(ms)
    return {k: (len(v), statistics.fmean(v)) for k, v in bins.items()}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--window", action="append", help="from:to in seconds, may be given several times")
    ap.add_argument("--by-draws", metavar="FROM:TO", help="compare frame times grouped by draws per frame (while moving the pictures differ between runs, so this is the only way)")
    a = ap.parse_args()
    data = [(Path(r).name, load(Path(r))) for r in a.runs]
    if a.by_draws:
        lo, hi = map(float, a.by_draws.split(":"))
        rows = [(name, by_draws(d[0], lo, hi)) for name, d in data]
        keys = sorted({k for _, b in rows for k in b})
        print("ms per frame (frames), grouped by draws\n" + " " * 20 + "".join(f"{k:>7d}+    " for k in keys))
        for name, b in rows:
            print(f"{name:20s}" + "".join(f"{b[k][1]:6.1f}({b[k][0]:3d})" if k in b else " " * 11 for k in keys))
        return
    for w in a.window or ["110:166", "178:238"]:
        lo, hi = map(float, w.split(":"))
        print(f"-- {lo:g} to {hi:g} s")
        head = None
        for name, d in data:
            m = window(*d, lo, hi)
            if not m:
                print(f"{name:20s} no data")
                continue
            if head is None:
                head = list(m)
                print(f"{'':20s}" + "".join(f"{k:>8s}" for k in head))
            print(f"{name:20s}" + "".join(f"{m[k]:8.2f}" if m[k] < 100 else f"{m[k]:8.1f}" for k in head))


if __name__ == "__main__":
    main()
