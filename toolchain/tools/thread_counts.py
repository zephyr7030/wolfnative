"""Joins x2_threads.csv (X2_THREAD_COUNTS=1, host/ios/x2_thread_counts.m) with x2_perf.csv by time.

  py tools/thread_counts.py <run directory> [--step 10] [--top 3] [--from seconds] [--to seconds]

Time counts from the first frame in x2_perf.csv.  For each period it prints frame time, draws, gpu_ms, instructions and cycles per frame of the whole process,
CPU power, and for the busiest threads:
  Mi/frame  instructions per frame (millions): the work, independent of frequency; compare versions by this
  ms/frame  CPU time per frame
  GHz       cycles / CPU time = real frequency (performance / other cores, - where it never ran)
  IPC       instructions per cycle
  P%        share of time on performance cores (level 0)
Lower frequency with the same P% is throttling; lower P% means threads moved to efficiency cores; both unchanged with more Mi/frame means the work changed.
"""
import argparse
import bisect
import collections
import csv
import statistics
import sys
from pathlib import Path

FIELDS = ("instructions", "cycles", "user_ns", "system_ns", "energy_nj")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("--step", type=float, default=10)
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--from", dest="lo", type=float, default=0)
    ap.add_argument("--to", dest="hi", type=float, default=1e9)
    a = ap.parse_args()
    run = Path(a.run)
    with open(run / "x2_perf.csv", newline="") as f:
        frames = [r for r in csv.DictReader(f) if r["thermal"] is not None]     # the last row may be incomplete
    if not frames:
        raise SystemExit("x2_perf.csv has no frames (needs X2_PERF_CAPTURE=1)")
    t0 = int(frames[0]["present_ns"])
    at = [(int(r["present_ns"]) - t0) / 1e9 for r in frames]
    # Each sample's rows cover about the 2 seconds before it; assign them to periods by the time of the sample.
    data = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0] * len(FIELDS)))
    span, flags, seen = collections.defaultdict(list), {}, []
    with open(run / "x2_threads.csv", newline="") as f:
        for r in csv.DictReader(f):
            if r["low_power"] is None:
                continue
            t = (int(r["ns"]) - t0) / 1e9
            if not seen or seen[-1] != t:
                seen.append(t)
            if not a.lo <= t < a.hi:
                continue
            k = int(t // a.step)
            acc = data[k][(r["thread"], int(r["level"]))]
            for i, name in enumerate(FIELDS):
                acc[i] += int(r[name])
            if not span[k] or span[k][-1] != t:
                span[k].append(t)
            flags[k] = (r["thermal"], r["low_power"])
    for k in sorted(data):
        first, last = span[k][0], span[k][-1]
        i = seen.index(first)
        start = seen[i - 1] if i else first - 2
        fr = frames[bisect.bisect_right(at, start):bisect.bisect_right(at, last)]
        if len(fr) < 10:
            continue
        n, secs = len(fr), last - start

        def avg(name):
            return statistics.fmean(float(r[name]) for r in fr)

        rows = data[k]
        p, e = rows.get(("process", 0), [0] * 5), rows.get(("process", 1), [0] * 5)
        print(f"{start:6.0f}s frame {avg('frame_ms'):5.1f} ms  draw {avg('draws'):5.0f}  gpu {avg('gpu_ms'):5.1f} ms | "
              f"process {(p[0] + e[0]) / n / 1e6:6.1f} Mi/frame {(p[1] + e[1]) / n / 1e6:6.1f} Mcyc/frame "
              f"{(p[4] + e[4]) / secs / 1e9:5.2f} W  thermal {flags[k][0]} low power {flags[k][1]}")
        threads = collections.defaultdict(dict)
        for (name, level), v in rows.items():
            if name != "process":
                threads[name][level] = v
        busy = sorted(threads, key=lambda t: -sum(v[2] + v[3] for v in threads[t].values()))[:a.top]
        for t in busy:
            lv = threads[t]
            total = [sum(v[i] for v in lv.values()) for i in range(5)]
            ns = total[2] + total[3]
            top = lv.get(0, [0] * 5)
            rest = [x - y for x, y in zip(total, top)]

            def ghz(v):
                return f"{v[1] / (v[2] + v[3]):4.2f}" if v[2] + v[3] > 0.01 * ns else "   -"

            print(f"          {t:18s} {total[0] / n / 1e6:6.1f} Mi/frame {ns / n / 1e6:5.1f} ms/frame  "
                  f"GHz {ghz(top)} / {ghz(rest)}  IPC {total[0] / max(1, total[1]):4.2f}  "
                  f"P {100 * (top[2] + top[3]) / max(1, ns):3.0f}%")


if __name__ == "__main__":
    main()
