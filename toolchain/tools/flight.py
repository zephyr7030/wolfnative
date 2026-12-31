"""Follow the wake-ups of a flight recording (X2_FLIGHT=<present>:<frames>, os/win64/flight.c).

  py tools/flight.py <run directory or x2_stderr.txt> [--frames] [--calls]

Walks back from the end of each Present: while the thread was running it goes back in time, and at "just woken from a wait" it jumps to the thread that woke it.
The chain it finds is why the frame took so long; shortening work outside the chain does not raise the frame rate.
Each piece is written as thread:running, or thread:waiting for GPU/lock/sleep.  --calls splits them by the guest return address where the wait or wakeup was made.
"""
import argparse
import bisect
import collections
import re
import sys
from pathlib import Path

LINE = re.compile(r"^x2 flight: (-?[\d.]+) (\d+) (\w) ([0-9a-f]+)((?: [0-9a-f]+)*)$")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("--frames", action="store_true", help="print the chain of every frame")
    ap.add_argument("--calls", action="store_true", help="split running pieces by the guest call sites at both ends")
    a = ap.parse_args()
    p = Path(a.run)
    p = p / "x2_stderr.txt" if p.is_dir() else p
    ev = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LINE.match(line)
        if m:
            ev.append((float(m[1]), int(m[2]), m[3], int(m[4], 16), m[5].split()))
    if not ev:
        raise SystemExit("nothing recorded")
    ev.sort(key=lambda e: e[0])
    own = collections.defaultdict(list)             # thread -> events
    sig = collections.defaultdict(list)             # handle -> signals
    for e in ev:
        if e[1]:
            own[e[1]].append(e)
        if e[2] in "SR":
            sig[e[3]].append(e)
    gpu = {(e[2], e[3]): e[0] for e in ev if e[2] in "Gg"}
    present = [e for e in ev if e[2] == "p"]
    print(f"{len(ev)} events, {len(own)} threads, {len(present)} frames; ms between frames:",
          " ".join(f"{y[0] - x[0]:.1f}" for x, y in zip(present, present[1:])))
    span = ev[-1][0] - ev[0][0]
    # share of the recording each thread was not waiting
    print("share of time threads run: ", end="")
    busy = {}
    for t, es in own.items():
        w = sum(y[0] - x[0] for x, y in zip(es, es[1:]) if x[2] in "WZL" and y[2] in "wzl")
        busy[t] = 1 - w / span
    print(" ".join(f"{t} {100 * b:.0f}%" for t, b in sorted(busy.items(), key=lambda x: -x[1])[:14]))
    g = sorted((v, gpu[("g", k[1])]) for k, v in gpu.items() if k[0] == "G" and ("g", k[1]) in gpu)
    print(f"GPU busy {100 * sum(y - x for x, y in g) / span:.0f}%")
    starts = {t: [e[0] for e in es] for t, es in own.items()}
    total = collections.Counter()
    for first, last in zip(present, present[1:]):
        t, now, chain = last[1], last[0], []
        while now > first[0] and len(chain) < 400:
            es = own[t]
            k = bisect.bisect_left(starts[t], now) - 1
            # back to the end of the last wait that really blocked
            while k > 0 and not (es[k][2] in "wzl" and es[k - 1][2] in "WZL" and es[k][0] - es[k - 1][0] > 0.02):
                k -= 1
            if k <= 0 or es[k][0] <= first[0]:
                chain.append((t, "running", first[0], now, es[max(k, 0)][4], ()))
                break
            woke, began = es[k], es[k - 1]
            chain.append((t, "running", woke[0], now, began[4], ()))
            now = woke[0]
            if began[2] == "W":
                s = [x for x in sig[began[3]] if began[0] - 0.05 <= x[0] <= woke[0] and x[1] != t]
                if s:
                    s = s[-1]
                    if woke[0] - s[0] > 0.05:
                        chain.append((t, "woken, not yet running", s[0], woke[0], (), ()))
                    t, now = s[1], s[0]
                    continue
            kind = {"W": "waiting (waker unknown)", "Z": "sleep", "L": "waiting for lock"}[began[2]]
            chain.append((t, kind, max(began[0], first[0]), now, began[4], ()))
            now = began[0]
        if a.frames:
            print(f"-- frame {last[3]}: {last[0] - first[0]:.1f} ms")
            for t, kind, lo, hi, calls, _ in reversed(chain):
                if hi - lo > 0.1:
                    print(f"   {lo - first[0]:6.2f} to {hi - first[0]:6.2f}  thread {t} {kind} {hi - lo:5.2f}  {' '.join(calls[:6])}")
        for t, kind, lo, hi, calls, _ in chain:
            total[(t, kind, " ".join(calls[:4]) if a.calls else "")] += hi - max(lo, first[0])
    n = max(1, len(present) - 1)
    print("critical chain, average ms per frame:")
    for (t, kind, calls), v in total.most_common(30):
        if v / n > 0.1:
            print(f"  thread {t:4d} {kind:10s} {v / n:6.2f}  {calls}")


main()
