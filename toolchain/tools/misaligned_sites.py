"""Guest functions that need the tested memory accessors (runtime/pcrecomp/x2_memory.h,
X2_MEMORY_FAULT): their accesses cross 16-byte blocks or go to address 0, which
the untested accessors only survive by a fault of some microseconds.

  collect:  python tools/misaligned_sites.py collect --binary <app executable of that build>
                --out profiles/<game>/tested_functions.txt [--min N] <X2_MISALIGNED_LOG file or bench dir>...
  apply:    python tools/misaligned_sites.py apply profiles/<game>/tested_functions.txt <gen dir>...

collect adds to the list; a line is "<function> <crossings> <address 0>", counts
of the runs that found it.  apply rewrites the accessors inside the listed
functions of recomp_funcs_*.c (rd64 -> rd64c, rd64n -> rd64nc, ...) and undoes it in all others;
files that do not change keep their time stamp.
"""
import argparse
import bisect
import collections
import hashlib
import re
from pathlib import Path

import devenv

NAME = "x2_misaligned.txt"
DEF = re.compile(r"^\w[^;\n]*?\b(L_[0-9A-F]+)\(CPU [^;]*\)$")
ACCESS = re.compile(r"\b((?:rd|wr)(?:8|16|32|64))(n?)\(")
TESTED = re.compile(r"\b((?:rd|wr)(?:8|16|32|64)n?)c\(")


def symbols(binary):
    script = f"$X2_ENV/llvm22/usr/lib/llvm-22/bin/llvm-nm -n --defined-only '{devenv.win_to_wsl(binary)}'"
    r = devenv.run_wsl(None, script=script, capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise SystemExit(r.stderr[-1000:])
    out = [(int(w[0], 16), w[2][1:]) for w in (line.split() for line in r.stdout.splitlines())
           if len(w) == 3 and w[1] in "tT"]
    base = next((a for a, n in out if n == "_mh_execute_header"), 0x100000000)
    return base, [a for a, _ in out], [n for _, n in out]


def read_list(path):
    rows = (line.split() for line in Path(path).read_text(encoding="utf-8").splitlines() if line and line[0] != "#")
    return {w[0]: [int(w[1]), int(w[2])] for w in rows}


def collect(a):
    base, addr, name = symbols(Path(a.binary).resolve())
    found, other = collections.defaultdict(lambda: [0, 0]), collections.Counter()
    sites = 0
    for src in a.logs:
        p = Path(src) / NAME if Path(src).is_dir() else Path(src)
        for line in p.read_text(encoding="utf-8").splitlines():
            kind, off, n = line.split()
            f = name[bisect.bisect_right(addr, base + int(off, 16) - 4) - 1]
            sites += 1
            if f.startswith("L_"):
                found[f][kind == "n"] += int(n)
            else:
                other[f] += int(n)
    rows = read_list(a.out) if Path(a.out).exists() else {}
    for f, (x, n) in found.items():
        if x + n >= a.min:
            old = rows.get(f, [0, 0])
            rows[f] = [max(old[0], x), max(old[1], n)]
    text = "# tools/misaligned_sites.py collect: function, crossings of 16 bytes, accesses to address 0\n"
    text += "".join(f"{f} {x} {n}\n" for f, (x, n) in sorted(rows.items()))
    Path(a.out).write_text(text, encoding="utf-8", newline="\n")
    print(f"{sites} sites in {len(found)} functions; crossings {sum(v[0] for v in found.values())}, "
          f"address 0 {sum(v[1] for v in found.values())}; list now {len(rows)} functions")
    for f, v in sorted(found.items(), key=lambda kv: -sum(kv[1]))[:12]:
        print(f"  {f} {v[0]} {v[1]}")
    if other:
        print("outside lifted code:", dict(other.most_common(5)))


def rewrite(text, listed):
    out, inside = [], False
    for line in text.split("\n"):
        m = DEF.match(line.rstrip("\r")) if line[:1].isalpha() else None
        if m:
            inside = m[1] in listed
        if inside:
            line = ACCESS.sub(r"\1\2c(", line)
        elif "c(" in line:
            line = TESTED.sub(r"\1(", line)
        out.append(line)
    return "\n".join(out)


def rewrite_units(gens, stamp_name, inputs, change):
    """Applies change(gen, text) to the generated units; skips a directory whose
    units and inputs (text) are the ones of the last time.  -> changed, read"""
    changed = files = 0
    for gen in gens:
        units = sorted(Path(gen).glob("recomp_funcs_*.c"))
        stamp, state = Path(gen) / stamp_name, hashlib.sha256(inputs.encode())

        def key():
            h = state.copy()
            for p in units:
                h.update(f"{p.name}:{p.stat().st_mtime_ns}".encode())
            return h.hexdigest()
        if stamp.exists() and stamp.read_text() == key():
            continue
        for p in units:
            with open(p, encoding="utf-8", newline="") as f:
                old = f.read()
            files += 1
            new = change(Path(gen), old)
            if new != old:
                p.write_text(new, encoding="utf-8", newline="")
                changed += 1
        stamp.write_text(key())
    return changed, files


def apply_list(path, gens):
    """Brings the generated code in line with the list; does nothing if it is already."""
    listed = set(read_list(path)) if Path(path).exists() else set()
    changed, files = rewrite_units(gens, "tested_functions.stamp", " ".join(sorted(listed)),
                                   lambda gen, text: rewrite(text, listed))
    print(f"tested accessors in {len(listed)} functions: {changed} of {files} files changed")


def apply(a):
    apply_list(a.list, a.gen)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    c = sub.add_parser("collect")
    c.add_argument("--binary", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--min", type=int, default=1)
    c.add_argument("logs", nargs="+")
    c.set_defaults(run=collect)
    b = sub.add_parser("apply")
    b.add_argument("list")
    b.add_argument("gen", nargs="+")
    b.set_defaults(run=apply)
    a = ap.parse_args()
    a.run(a)


if __name__ == "__main__":
    main()
