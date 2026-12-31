"""Summarize Documents/x2_host_profile.txt (host/ios/x2_host_profile.c).

Symbolizes the locations inside the app binary with llvm-symbolizer (WSL,
LLVM 22) against the unstripped binary of the build and prints, for the
busiest threads:
  self      -- where the sampled pc was (system code by the symbol the device
               recorded, app code by function);
  inclusive -- app functions anywhere on the sampled stack;
  callers   -- for the top system leaves, the first app function on the stack;
  sites     -- with --sites: the call instruction the app was in (self time of
               system code, by the app's innermost frame), with its target: what
               each Metal call costs.
Busy = samples not in a known wait (mach_msg, psynch, semaphores, ...).

Usage:
  py tools/host_profile_report.py <x2_host_profile.txt> <app binary> [--top 20] [--threads 6]
"""
import argparse
import bisect
import collections
import re
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devenv  # noqa: E402

LOC = re.compile(r"(\S+)\+0x([0-9a-f]+) (\S+)")
IDLE = re.compile(r"mach_msg2_trap|__ulock_wait|__psynch_cvwait|semaphore_(timed)?wait_trap|__semwait_signal"
                  r"|__workq_kernreturn|kevent|__select|__psynch_mutexwait|__wait4|nanosleep")


def parse(path):
    threads = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("# thread"):
            m = re.match(r'# thread (\d+) "(.*)" samples=(\d+)', line)
            threads.append({"name": m.group(2), "samples": int(m.group(3)), "stacks": []})
        elif threads and line[:1].isdigit():
            count, rest = line.split(" ", 1)
            frames = [(img, int(off, 16), sym) for img, off, sym in LOC.findall(rest)]
            threads[-1]["stacks"].append((int(count), frames))
    return threads


def symbolize(binary, offsets):
    """Nearest preceding text symbol of the binary's symbol table (the app has
    no DWARF, where llvm-symbolizer answers ??)."""
    if not offsets:
        return {}
    script = (f"$X2_ENV/llvm22/usr/lib/llvm-22/bin/llvm-nm -n --defined-only "
              f"{devenv._sh_quote(devenv.win_to_wsl(binary))}")
    r = devenv.run_wsl(None, script=script, capture_output=True, text=True, encoding="utf-8", errors="replace")
    addrs, names = [], []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] in "tT":
            addrs.append(int(parts[0], 16) - 0x100000000)
            names.append(parts[2][1:] if parts[2].startswith("_") else parts[2])
    out = {}
    for o in offsets:
        i = bisect.bisect_right(addrs, o) - 1
        out[o] = names[i] if i >= 0 else f"?+0x{o:x}"
    return out


def call_targets(binary, offsets):
    """What the call at each offset calls: an Objective-C selector (loaded into
    x1 before the call, or by the linker's per-selector stub it goes through),
    an imported symbol (through its __stubs entry) or an app address."""
    data = Path(binary).read_bytes()
    base, segments, at, fixups = 0x100000000, [], 32, 0
    for _ in range(struct.unpack_from("<I", data, 16)[0]):
        cmd, size = struct.unpack_from("<II", data, at)
        if cmd == 0x19:                                 # LC_SEGMENT_64
            va, vs, fo, fs = struct.unpack_from("<QQQQ", data, at + 24)
            segments.append((va, fs, fo))
        elif cmd == 0x80000034:                         # LC_DYLD_CHAINED_FIXUPS
            fixups = struct.unpack_from("<I", data, at + 8)[0]
        at += size
    imports, strings, count, kind = 0, 0, 0, 0
    if fixups:
        _, _, imports, strings, count, kind = struct.unpack_from("<6I", data, fixups)

    def read(va, n):
        for v, size, off in segments:
            if v <= va < v + size:
                return data[off + va - v:off + va - v + n]
        return b"\0" * n

    def loads(start, stop):
        """{register: address of the pointer an adrp/ldr pair loads into it}"""
        page, out = {}, {}
        for pc in range(start, stop, 4):
            w = struct.unpack("<I", read(pc, 4))[0]
            if w & 0x9F000000 == 0x90000000:            # adrp
                imm = (w >> 5 & 0x7FFFF) << 2 | w >> 29 & 3
                page[w & 31] = (pc & ~0xFFF) + ((imm ^ 1 << 20) - (1 << 20) << 12)
            elif w & 0xFFC00000 == 0xF9400000 and (w >> 5 & 31) in page:    # ldr xT, [xN, #imm]
                out[w & 31] = page[w >> 5 & 31] + (w >> 10 & 0xFFF) * 8
            elif w & 0xFF800000 == 0x91000000 and (w >> 5 & 31) in page:    # add xD, xN, #imm (arm64e stubs)
                out[w & 31] = page[w >> 5 & 31] + (w >> 10 & 0xFFF)
        return out

    def selector(slot):
        v = struct.unpack("<Q", read(slot, 8))[0]
        for target in (v & 0xFFFFFFFFF, base + (v & 0xFFFFFFFF)):
            text = read(target, 120).split(b"\0")[0]
            if text and all(32 < c < 127 for c in text):
                return "[%s]" % text.decode()
        return None

    def imported(slot):
        v = struct.unpack("<Q", read(slot, 8))[0]
        n = v & (0xFFFFFF if kind == 1 and not v >> 63 else 0xFFFF)
        if kind != 1 or n >= count:
            return None
        name = struct.unpack_from("<I", data, fixups + imports + 4 * n)[0] >> 9
        return data[fixups + strings + name:].split(b"\0", 1)[0].decode("ascii", "replace") if name else None
    out = {}
    for o in offsets:
        pc = base + o
        w = struct.unpack("<I", read(pc, 4))[0]
        text = None
        if w >> 26 == 0x25:                             # bl
            target = pc + (((w & 0x3FFFFFF) ^ 1 << 25) - (1 << 25)) * 4
            regs = loads(target, target + 12)
            if 1 in regs:
                text = selector(regs[1])
            elif regs:
                text = imported(next(iter(regs.values())))
            if text and "msgSend" in text or not text:
                near = loads(pc - 64, pc).get(1)
                text = near and selector(near) or text
        out[o] = text or "+0x%x" % o
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("profile")
    ap.add_argument("binary")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--threads", type=int, default=6)
    ap.add_argument("--image", help="app image name in the profile (default: the binary's file name)")
    ap.add_argument("--sites", type=int, default=0, metavar="N", help="list the N most expensive call sites of each thread")
    a = ap.parse_args()
    threads = parse(a.profile)
    app = a.image or Path(a.binary).name
    # Return addresses point after the call; symbolize call sites (-4).
    offs = {off if d == 0 else off - 4 for t in threads for _, fr in t["stacks"]
            for d, (img, off, _) in enumerate(fr) if img == app}
    names = symbolize(a.binary, offs)

    def name(d, img, off, sym):
        return names.get(off if d == 0 else off - 4, f"?+0x{off:x}") if img == app else f"{img}:{sym}"

    for t in threads:
        t["busy"] = sum(c for c, fr in t["stacks"] if fr and not IDLE.search(fr[0][2]))
    for t in sorted(threads, key=lambda t: -t["busy"])[:a.threads]:
        total = t["samples"]
        selfc, incl, callers = collections.Counter(), collections.Counter(), collections.defaultdict(collections.Counter)
        for count, fr in t["stacks"]:
            if not fr or IDLE.search(fr[0][2]):
                continue
            leaf = name(0, *fr[0])
            selfc[leaf] += count
            seen = set()
            for d, f in enumerate(fr):
                if f[0] == app:
                    n = name(d, *f)
                    if n not in seen:
                        seen.add(n); incl[n] += count
            if fr[0][0] != app:
                first = next((name(d, *f) for d, f in enumerate(fr) if f[0] == app), "(no app frame)")
                callers[leaf][first] += count
        print(f"\n## {t['name']}  busy {100.0 * t['busy'] / total:.0f}% of {total} samples")
        print("  self:")
        for k, n in selfc.most_common(a.top):
            print(f"    {100.0 * n / total:5.1f}%  {k}")
        print("  inclusive (app):")
        for k, n in incl.most_common(a.top):
            print(f"    {100.0 * n / total:5.1f}%  {k}")
        for leaf, _ in [x for x in selfc.most_common(8) if x[0] in callers][:4]:
            print(f"  callers of {leaf}:")
            for k, n in callers[leaf].most_common(5):
                print(f"    {100.0 * n / total:5.1f}%  {k}")
        if a.sites:
            sites = collections.Counter()
            for count, fr in t["stacks"]:
                if fr and not IDLE.search(fr[0][2]) and fr[0][0] != app:
                    d, f = next(((d, f) for d, f in enumerate(fr) if f[0] == app), (0, None))
                    if f:
                        sites[f[1] - 4] += count
            top = sites.most_common(a.sites)
            targets = call_targets(a.binary, [o for o, _ in top])
            print("  sites:")
            for o, n in top:
                print(f"    {100.0 * n / total:5.1f}%  {names[o]} -> {targets.get(o, '?')}")
        # Where the thread blocks: the first two app frames of each wait.
        waits = collections.Counter()
        for count, fr in t["stacks"]:
            if fr and IDLE.search(fr[0][2]):
                apps = [name(d, *f) for d, f in enumerate(fr) if f[0] == app][:3]
                waits[" <- ".join(apps) or fr[0][2]] += count
        print("  waiting in:")
        for k, n in waits.most_common(min(a.top, 8)):
            print(f"    {100.0 * n / total:5.1f}%  {k}")


if __name__ == "__main__":
    main()
