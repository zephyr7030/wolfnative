"""Summarizes the Windows host's x2_host_profile.txt (X2_HOST_PROFILE=1, os/win64/kernel32.c).

  py tools/host_profile_win.py <x2_host_profile.txt> <host.map> [--pdb <pdb> <module PE> <build-time base>]... [--top 12] [--threads 4]

host.map turns host RVAs into host functions; translated guest functions are named L_<guest address>, and the public
symbols given with --pdb (the cache of tools/pdb_symbolize.py) turn guest addresses into the original program's function names.  Addresses outside the image (?0x...,
waits in system DLLs) are shown as <sys>.  Busy threads = those with many samples whose top frame is not in a system DLL.
"""
import argparse
import bisect
import collections
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pdb_symbolize  # noqa: E402


def load_map(path):
    rows, pub = [], False
    for line in open(path, encoding="utf-8", errors="replace"):
        if "Publics by Value" in line or "Static symbols" in line:
            pub = True
            continue
        p = line.split()
        if pub and len(p) >= 4 and re.fullmatch(r"[0-9a-f]{16}", p[2]):
            rows.append((int(p[2], 16) - 0x140000000, p[1]))
    rows.sort()
    return [r for r, _ in rows], [n for _, n in rows]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("profile")
    ap.add_argument("map")
    ap.add_argument("--pdb", nargs=3, action="append", default=[], metavar=("PDB", "PE", "BASE"))
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args()
    keys, names = load_map(a.map)
    guest = []
    for pdb, pe, base in a.pdb:
        rows = pdb_symbolize.load_symbols(pdb, pe)
        guest.append((int(base, 16), [r for r, _ in rows], [n for _, n in rows], Path(pe).stat().st_size))

    def host_name(tok):
        if tok.startswith("?"):
            return "<sys>"
        rva = int(tok[1:], 16)
        i = bisect.bisect_right(keys, rva) - 1
        if i < 0:
            return tok
        n = names[i]
        m = re.fullmatch(r"L_([0-9A-F]{9,16})", n)
        if not m:
            return f"{n}+{rva - keys[i]:#x}"
        va = int(m.group(1), 16)
        for base, gk, gn, _ in guest:
            j = bisect.bisect_right(gk, va - base) - 1
            if j >= 0 and va - base < gk[-1] + 0x100000:
                return f"{n}[{gn[j]}+{va - base - gk[j]:#x}]"
        return n

    threads, cur = [], None
    for line in open(a.profile, encoding="utf-8"):
        if line.startswith("# thread"):
            cur = {"head": line.strip(), "rows": []}
            threads.append(cur)
        elif cur and line.strip():
            cnt, *rest = line.split(" ", 1)
            stack = [t for t in rest[0].strip().split(" <- ")] if rest else []
            cur["rows"].append((int(cnt), stack))
    for t in threads:
        t["busy"] = sum(c for c, s in t["rows"] if s and not s[0].startswith("?"))
    for t in sorted(threads, key=lambda t: -t["busy"])[:a.threads]:
        print(f"{t['head']}  busy={t['busy']}")
        for c, s in t["rows"][:a.top]:
            frames = [host_name(x) for x in s]
            print(f"  {c:6d}  " + "\n          <- ".join(frames[:6]))
        print()


if __name__ == "__main__":
    main()
