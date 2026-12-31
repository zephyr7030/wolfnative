"""Indirect guest calls that nearly always reach the same function: the build
compares the target with that function first and calls it directly; any other
target still goes through x2_call (runtime/pcrecomp/x2_pcrecomp.c), so a wrong
guess costs a compare.  Calls through the import table to the functions of
runtime/pcrecomp/x2_fast_imports.h go to their x2_import_ entry the same way.

  collect:  python tools/call_targets.py collect --out profiles/<game>/call_targets.txt
                [--cover 0.98] [--share 0.6] <X2_CALL_LOG file or bench dir>...
  apply:    python tools/call_targets.py apply profiles/<game>/call_targets.txt <gen dir>...

A line of the list is "<return address of the call> <target> <share of the site's calls, percent>".
The addresses hold for one build of the game.  collect replaces the list: give
it every log it should reflect.  apply rewrites the calls in recomp_funcs_*.c and
undoes what is no longer listed.
"""
import argparse
import collections
import re
from pathlib import Path

import misaligned_sites

NAME = "x2_calls.txt"
ARGS = "gc, _l.rsp, _l.rcx, _l.rdx, _l.r8, _l.r9"
PLAIN = f"_l.rax = x2_call({ARGS}, _ct)"
FAST = re.compile(r"rd64\(GVA\(0x([0-9A-F]+)\)\).*?\b(x2_call|x2_import_\w+)\(" + re.escape(ARGS) + r", _c?t\)")
GUESS = re.compile(r"_l\.rax = \(_ct == 0x[0-9A-F]+ull \? L_[0-9A-F]+\(" + re.escape(ARGS) + r"\) : x2_call\("
                   + re.escape(ARGS) + r", _ct\)\)")
SITE = re.compile(r"spush64\(c, 0x([0-9A-F]+)ull\); \(\(\(void\)0\), _l\.rax = ")


def read_list(path):
    rows = (line.split() for line in Path(path).read_text(encoding="utf-8").splitlines() if line and line[0] != "#")
    return {int(w[0], 16): int(w[1], 16) for w in rows}


def collect(a):
    sites = collections.defaultdict(collections.Counter)
    for src in a.logs:
        p = Path(src) / NAME if Path(src).is_dir() else Path(src)
        for line in p.read_text(encoding="utf-8").splitlines():
            ret, target, n = line.split()
            sites[int(ret, 16)][int(target, 16)] += int(n)
    total, seen, rows, guessed = sum(sum(c.values()) for c in sites.values()), 0, [], 0
    for ret, c in sorted(sites.items(), key=lambda kv: -sum(kv[1].values())):
        if seen >= a.cover * total:
            break
        n = sum(c.values())
        seen += n
        target, hits = c.most_common(1)[0]
        if hits >= a.share * n:
            rows.append((ret, target, 100 * hits // n))
            guessed += hits
    text = "# tools/call_targets.py collect: return address, target, share of the site's calls (percent)\n"
    text += "".join(f"{r:X} {t:X} {s}\n" for r, t, s in sorted(rows))
    Path(a.out).write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(sites)} call sites, {total} calls; {len(rows)} sites listed, {100 * guessed / max(total, 1):.1f}% of the calls")


def fast_imports(gen):
    """Import table slots of the functions listed in x2_fast_imports.h: address -> name"""
    header = Path(__file__).parents[1] / "runtime" / "pcrecomp" / "x2_fast_imports.h"
    names = set(re.findall(r"^X2_FAST_IMPORT\((\w+)\);", header.read_text(encoding="utf-8"), re.M))
    table = (gen / "recomp_imports.c").read_text(encoding="utf-8")
    return {int(a, 16): n for a, d, n in re.findall(r'\{ 0x([0-9A-F]+)ull, "([^"]+)", "([^"]+)" \}', table)
            if n in names and d.lower().startswith("kernel32")}


def rewrite(text, targets, declared, imports):
    def fast(m):
        name = imports.get(int(m[1], 16))
        i, j = m.start(2) - m.start(), m.end(2) - m.start()
        return m[0][:i] + (f"x2_import_{name}" if name else "x2_call") + m[0][j:]

    out = []
    for line in text.split("\n"):
        if "rd64(GVA(" in line:
            line = FAST.sub(fast, line)
        if "_ct" in line:
            m = SITE.search(line)
            if m:
                line = GUESS.sub(PLAIN, line)
                t = targets.get(int(m[1], 16))
                if t is not None and f"{t:012X}" in declared:
                    line = line.replace(PLAIN, f"_l.rax = (_ct == 0x{t:X}ull ? L_{t:012X}({ARGS}) : x2_call({ARGS}, _ct))")
        out.append(line)
    return "\n".join(out)


def apply_list(path, gens):
    targets = read_list(path) if Path(path).exists() else {}
    known = {}
    for gen in map(Path, gens):
        declared = re.findall(r"X2_GUEST_FN\(L_([0-9A-F]+)\)", (gen / "recomp_funcs.h").read_text(encoding="utf-8"))
        known[gen] = set(declared), fast_imports(gen)
    inputs = repr((sorted(targets.items()), [sorted(i.items()) for _, i in known.values()]))
    changed, files = misaligned_sites.rewrite_units(gens, "call_targets.stamp", inputs,
                                                    lambda gen, text: rewrite(text, targets, *known[gen]))
    print(f"guessed targets at {len(targets)} calls, {sum(len(i) for _, i in known.values())} direct imports: "
          f"{changed} of {files} files changed")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    c = sub.add_parser("collect")
    c.add_argument("--out", required=True)
    c.add_argument("--cover", type=float, default=0.98)
    c.add_argument("--share", type=float, default=0.6)
    c.add_argument("logs", nargs="+")
    c.set_defaults(run=collect)
    b = sub.add_parser("apply")
    b.add_argument("list")
    b.add_argument("gen", nargs="+")
    b.set_defaults(run=lambda a: apply_list(a.list, a.gen))
    a = ap.parse_args()
    a.run(a)


if __name__ == "__main__":
    main()
