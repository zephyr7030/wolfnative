"""Order file for the linker from an instrumented run: hot lifted functions
together, so that a frame's code spans few pages and cache lines.

  python tools/function_order.py <run.profdata> profiles/<game>/functions.order [--min 1000]

Input: the .profdata of `build.py ios --pgo generate` (docs/reference/cpu.md).
Functions are grouped into bands by the count of their most executed block,
hottest band first; within a band they keep the address order of the guest
program, whose neighbours tend to call each other.  Names carry the guest
address, so the list belongs to one build of the game.
"""
import argparse
import re
from pathlib import Path

import devenv


def counts(profdata):
    script = f"$X2_ENV/llvm22/usr/lib/llvm-22/bin/llvm-profdata show --all-functions --counts '{devenv.win_to_wsl(profdata)}'"
    r = devenv.run_wsl(None, script=script, capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise SystemExit(r.stderr[-2000:])
    out, name = {}, None
    for line in r.stdout.splitlines():
        if re.match(r"  \S.*:$", line):
            name = line.strip()[:-1]
        elif "Block counts: [" in line and name:
            values = [int(v) for v in re.findall(r"\d+", line.split("[", 1)[1])]
            out[name] = max(values, default=0)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("profdata")
    ap.add_argument("target")
    ap.add_argument("--min", type=int, default=1000, help="leave out functions whose hottest block ran fewer times")
    a = ap.parse_args()
    bands = [b for b in (1_000_000, 100_000, 20_000, 5_000, 1_000, 100, 1) if b > a.min] + [a.min]
    hot = {n: c for n, c in counts(Path(a.profdata).resolve()).items() if c >= a.min and re.match(r"L_[0-9A-F]+$", n)}
    order = sorted(hot, key=lambda n: (next(i for i, b in enumerate(bands) if hot[n] >= b), n))
    Path(a.target).write_text("".join(f"_{n}\n" for n in order), encoding="ascii", newline="\n")
    print(f"{a.target}: {len(order)} functions")


if __name__ == "__main__":
    main()
