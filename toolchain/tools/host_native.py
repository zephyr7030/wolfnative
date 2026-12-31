"""Windows host without MSVC: a program's generated code becomes a DLL that a prebuilt host loads.

  py tools/host_native.py --out <dir>       build the prebuilt host (needs MSVC and clang-cl)

  <dir>/x2host.exe     the runtime, OS, graphics and audio layers and host/console, free of any program
  <dir>/x2host.lib     import library of the functions generated code calls
  <dir>/host.json      digest of the sources
Compiling and linking a program needs only these, clang, lld and runtime/prebuilt/sysroot.

Its use is export_shaders(): the graphics front end writes every shader a program creates to a directory
(X2_DUMP_SHADERS, graphics/d3d11.c).  No GPU is involved and no window appears.
"""
import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import devenv  # noqa: E402
import ios_native  # noqa: E402
import x2build  # noqa: E402

WINDOWS = ROOT / "runtime" / "prebuilt" / "windows"
CLANG, LLD, PREBUILT = None, None, None
# What clang and the C headers in runtime/prebuilt/sysroot leave to the C library; __chkstk is called with its own convention
C_LIBRARY = ("__chkstk", "_setjmp", "longjmp", "__acrt_iob_func", "memcpy", "memmove", "memset", "memcmp", "strlen", "strcmp",
             "malloc", "calloc", "realloc", "free", "abort", "exit", "getenv", "ldexp", "fma", "fmaf",
             *(n + s for n in ("sqrt", "floor", "ceil", "trunc", "rint", "nearbyint", "round", "sin", "cos", "tan", "atan", "log2",
                               "exp2", "fmod", "atan2", "pow", "remainder") for s in ("", "f")))
QUIET_SECONDS, LIMIT_SECONDS = 120, 1200      # shaders of the first screen came 53 s after the bulk (measured, Game A)


def configure(clang, lld, prebuilt):
    """lld: any copy of the lld executable; the flavor is given on its command line."""
    global CLANG, LLD, PREBUILT
    CLANG, LLD, PREBUILT = Path(clang), Path(lld), Path(prebuilt)


def available(path):
    try:
        return json.loads((Path(path) / "host.json").read_text(encoding="utf-8"))["sources"] == ios_native.source_digest()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def run(cmd, what, runner=subprocess.run, **kw):
    r = runner([str(c) for c in cmd], capture_output=True, text=True, errors="replace", **kw)
    if r.returncode:
        print((r.stdout + r.stderr)[-6000:], file=sys.stderr)
        raise SystemExit(f"{what} failed")
    return r.stdout


def build_program(out, srcs, incs, module, extra_modules=0):
    """program.dll from the generated sources (runtime sources in srcs are ignored: they are in x2host.exe)."""
    out = Path(out)
    if not PREBUILT or not available(PREBUILT):
        raise SystemExit("the prebuilt Windows host is missing or does not match this source tree")
    defines = [f"X2_GUEST_MODULE={module}", "X2_PERMISSIVE_DEFAULT", f"X2_EXTRA_MODULES={extra_modules}"]
    srcs = [Path(s) for s in srcs if not ios_native.is_host_source(s)]
    objdir = out / "host-obj"
    objdir.mkdir(exist_ok=True)
    srcs += [ios_native.game_table(objdir, defines, incs), WINDOWS / "program_support.c"]
    sig = ios_native.header_signature((x2build.RT, ROOT / "runtime" / "pcrecomp", ROOT / "runtime/prebuilt",
                                       *{Path(s).parent for s in srcs if (Path(s).parent / "recomp_funcs.h").exists()}))
    units, objs = [], []
    for s in srcs:
        o = objdir / (s.stem + ".obj")
        # -O0: a large program is several hundred units of generated C, and this build runs once, for about a minute
        cmd = [str(CLANG), "-target", "x86_64-pc-windows-msvc", "-nostdlibinc", "-isystem", str(ios_native.SYSROOT / "usr" / "include"),
               "-isystem", str(WINDOWS / "include"),
               "-include", str(WINDOWS / "program.h"), "-std=c11", "-O0", "-msse4.2", "-maes", "-mpclmul", "-fms-extensions", "-w",
               "-DX2_PORTABLE_SEG", *[f"-I{i}" for i in [*incs, ROOT / "runtime/prebuilt"]], "-c", str(s), "-o", str(o)]
        units.append((s, o, cmd, sig))
        objs.append(o)
    ios_native.compile_units(units, min(os.cpu_count() or 8, 12), "host")
    dll, rsp = out / "program.dll", objdir / "link.rsp"
    exports = ["recomp_dispatch_table", "recomp_dispatch_count", "recomp_imports", "x2_guest_image", "x2_guest_image_len", "x2_game"]
    rsp.write_text("\n".join(f'"{o}"' for o in objs) + "\n", encoding="utf-8")
    print("[host] linking", flush=True)
    run([LLD, "-flavor", "link", "/dll", "/noentry", "/nodefaultlib", "/nologo", "/ignore:4217", f"/implib:{objdir / 'program.lib'}",
         *[f"/export:{e},DATA" for e in exports], f"@{rsp}", PREBUILT / "x2host.lib", f"/out:{dll}"], "host link")
    return dll


def content_name(data):
    """The file name graphics/d3d11.c gives a shader: 64-bit FNV-1a with its initial value."""
    h = 1469598103934665603
    for b in data:
        h = (h ^ b) * 1099511628211 & 0xffffffffffffffff
    return f"{h:016x}.dxbc"


def embedded_shaders(files, dump):
    """Write the compiled shaders stored in the modules themselves: engines and video players keep some there, and create them
    only on screens a run without a player does not reach."""
    count = 0
    for f in files:
        data = Path(f).read_bytes()
        at = data.find(b"DXBC")
        while at >= 0:
            # container: magic, 16-byte checksum, 1, total size, chunk count, chunk offsets
            one, size, chunks = struct.unpack_from("<III", data, at + 20) if at + 32 <= len(data) else (0, 0, 0)
            if one == 1 and 0 < chunks < 64 and 32 + 4 * chunks <= size <= len(data) - at:
                target = Path(dump) / content_name(data[at:at + size])
                if not target.exists():
                    target.write_bytes(data[at:at + size])
                    count += 1
            at = data.find(b"DXBC", at + 4)
    return count


def export_shaders(out, srcs, incs, module, asset_root, dump, extra_modules=0, files=()):
    """Run the program until it has created no new shader for a while, then add those embedded in files (its modules); all are
    in dump, named by content."""
    out, dump = Path(out).resolve(), Path(dump).resolve()
    dll = build_program(out, srcs, incs, module, extra_modules)
    dump.mkdir(parents=True, exist_ok=True)
    work, log = out / "host-work", out / "host-run.log"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    env = dict(os.environ, X2_ASSET_ROOT=str(asset_root), X2_PERMISSIVE="1", X2_DUMP_SHADERS=str(dump))
    print("[dump] running", flush=True)
    began = changed = said = time.monotonic()
    known = 0
    with open(log, "wb") as f:
        p = subprocess.Popen([str(PREBUILT / "x2host.exe"), str(dll), str(work), "C:\\x2\\work\\" + module], cwd=work, env=env,
                             stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            while p.poll() is None:
                time.sleep(1)
                now, count = time.monotonic(), sum(1 for x in os.scandir(dump) if x.name.endswith(".dxbc"))
                if count != known:
                    known, changed = count, now
                if now - said >= 5:
                    said = now
                    print(f"[dump] {known} shaders, {now - began:.0f} s", flush=True)
                if known and now - changed >= QUIET_SECONDS:
                    break
                if now - began >= LIMIT_SECONDS:
                    print("[dump] time limit reached", flush=True)
                    break
        finally:
            ended = p.poll()
            if ended is None:
                p.kill()
                p.wait()
    known = sum(1 for x in os.scandir(dump) if x.name.endswith(".dxbc"))
    text = log.read_text(encoding="utf-8", errors="replace")
    missing = sorted(set(re.findall(r"unimplemented import (\S+)", text)))
    if missing:
        print(f"[dump] unimplemented imports met: {', '.join(missing)}", flush=True)
    if not known:
        print(text[-3000:], file=sys.stderr)
        steam = "x2 steam: SteamAPI_RestartAppIfNecessary" in text or "x2 steam: SteamAPI_Init" in text
        raise SystemExit("程序没有创建任何着色器" + (f"，退出码 {ended & 0xffffffff:#x}" if ended is not None else "")
                         + ("；程序要求 Steam 正在运行，设备上无法满足" if steam and ended is not None else "")
                         + (f"；遇到未实现的接口：{'、'.join(missing[:5])}" if missing else "") + f"。日志：{log}")
    if ended is not None:
        print(f"[dump] the program ended early (exit {ended & 0xffffffff:#x}); see {log}", flush=True)
    known += embedded_shaders(files, dump)
    print(f"[dump] {known} shaders -> {dump}", flush=True)
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(out / "host-obj")      # about 1 GB for a large program, and not needed again
    dll.unlink()
    return known


# ---- building the prebuilt host ----

def build_host(dest):
    dest = Path(dest).resolve()
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    stand_in = ROOT / "runtime" / "prebuilt"
    srcs, incs = x2build.runtime_sources(stand_in, [ROOT / "host/console/x2_run.c", ROOT / "host/console/x2_shell.c"])
    srcs = [s for s in srcs if ios_native.is_host_source(s) and Path(s).exists()]
    with tempfile.TemporaryDirectory(prefix="x2host-") as t:
        t = Path(t)
        flags = ["/nologo", "/utf-8", "/O2", "/MT", "/std:c11", "/MP8", "/w", "/DX2_PORTABLE_SEG", "/DX2_PREBUILT", "/DX2_NO_MAIN",
                 f"/FI{WINDOWS / 'shell.h'}", *[f"/I{i}" for i in incs]]
        rsp = x2build._response_file(t / "compile.rsp", [*flags, "/c", *srcs, f"/Fo:{t}\\"])
        run(["clang-cl", f"@{rsp}"], "host compile", devenv.run_msvc, cwd=t)
        objs = sorted(t.glob("*.obj"))
        nm = shutil.which("llvm-nm") or r"C:\Program Files\LLVM\bin\llvm-nm.exe"
        lines = [f"  {n}" + (" DATA" if kind in "BDR" else "")
                 for o in objs for kind, n in re.findall(r"^\S+ ([TBDR]) ([A-Za-z_]\w*)$", run([nm, "-g", "--defined-only", o], "llvm-nm"), re.M)
                 if n != "main" and not n.startswith(("x2_shell_dispatch", "__local_stdio", "_"))]
        lines += [f"  {n}" for n in C_LIBRARY]
        (t / "x2host.def").write_text("NAME x2host.exe\nEXPORTS\n" + "\n".join(dict.fromkeys(lines)) + "\n", encoding="ascii")
        rsp = x2build._response_file(t / "link.rsp", ["/nologo", *objs, f"/def:{t / 'x2host.def'}", f"/implib:{dest / 'x2host.lib'}",
                                                      "/manifest:embed", f"/manifestinput:{WINDOWS / 'x2host.manifest'}",
                                                      "/stack:16777216", "/ignore:4197", "/Brepro", f"/out:{dest / 'x2host.exe'}"])
        run(["link", f"@{rsp}"], "host link", devenv.run_msvc, cwd=t)
    (dest / "x2host.exp").unlink(missing_ok=True)
    (dest / "host.json").write_text(json.dumps({"sources": ios_native.source_digest()}) + "\n", encoding="utf-8")
    print(f"[host] {len(srcs)} units, {len(lines)} exports, {(dest / 'x2host.exe').stat().st_size / 1e6:.1f} MB -> {dest}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    build_host(ap.parse_args().out)
