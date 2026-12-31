"""Turns guest addresses into function names with a PDB's public symbols (for modules with a public PDB, such as UnityPlayer on Unity's symbol server).

  py tools/pdb_symbolize.py <pdb> <module PE> <build-time base> <address> [address ...]
  py tools/pdb_symbolize.py <pdb> <module PE> <build-time base> --grep <regex>      list symbols whose names match

The build-time base is the one after place_modules has moved the module (e.g. 0x141000000), not the preferred base in the PE header.
The symbol table is cached next to the PDB as <pdb>.syms.tsv (RVA\\tname), exported with llvm-pdbutil on the first run.
"""
import bisect
import re
import struct
import subprocess
import sys
from pathlib import Path

LLVM_PDBUTIL = r"C:\Program Files\LLVM\bin\llvm-pdbutil.exe"


def section_rvas(pe_path):
    d = Path(pe_path).read_bytes()[:4096]
    pe = struct.unpack_from("<I", d, 0x3c)[0]
    n = struct.unpack_from("<H", d, pe + 6)[0]
    opt = struct.unpack_from("<H", d, pe + 20)[0]
    return [struct.unpack_from("<I", d, pe + 24 + opt + 40 * i + 12)[0] for i in range(n)]


def load_symbols(pdb, pe):
    cache = Path(str(pdb) + ".syms.tsv")
    if not cache.exists():
        secs = section_rvas(pe)
        out = subprocess.run([LLVM_PDBUTIL, "dump", "--publics", str(pdb)], capture_output=True,
                             text=True, encoding="utf-8", errors="replace").stdout
        rows, name = [], None
        for line in out.splitlines():
            m = re.search(r"S_PUB32 \[size = \d+\] `(.*)`", line)
            if m:
                name = m.group(1)
                continue
            m = re.search(r"addr = (\d+):(\d+)", line)
            if m and name:
                sec, off = int(m.group(1)), int(m.group(2))
                if 1 <= sec <= len(secs):
                    rows.append((secs[sec - 1] + off, name))
                name = None
        rows.sort()
        cache.write_text("".join(f"{r:x}\t{n}\n" for r, n in rows), encoding="utf-8")
    rows = []
    for line in cache.read_text(encoding="utf-8").splitlines():
        r, n = line.split("\t", 1)
        rows.append((int(r, 16), n))
    return rows


def main():
    if len(sys.argv) < 5:
        sys.exit(__doc__)
    pdb, pe, base = sys.argv[1], sys.argv[2], int(sys.argv[3], 16)
    rows = load_symbols(pdb, pe)
    if sys.argv[4] == "--grep":
        pat = re.compile(sys.argv[5])
        for r, n in rows:
            if pat.search(n):
                print(f"{base + r:#x} {n}")
        return
    keys = [r for r, _ in rows]
    for a in sys.argv[4:]:
        va = int(a, 16)
        i = bisect.bisect_right(keys, va - base) - 1
        print(f"{va:#x} " + (f"{rows[i][1]}+{va - base - rows[i][0]:#x}" if i >= 0 else "?"))


if __name__ == "__main__":
    main()
