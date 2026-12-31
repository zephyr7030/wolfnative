"""iOS build without WSL: the generated C of one program is compiled here and linked with a prebuilt runtime.

  py tools/ios_native.py --out <dir> [--sdk <iPhoneOS.sdk>] [--clang <clang>]     build the prebuilt runtime
                                                    (on macOS the SDK and the Metal tools default to Xcode's)

The runtime (runtime/, os/, graphics/, audio/, host/) does not depend on the program: what differs per program reaches it
through the table x2_game (runtime/include/x2/game.h).  So it is compiled once, where an iPhoneOS SDK is available, into
  <dir>/<memory model>/*.o      runtime objects for tso, ordered and relaxed
  <dir>/lib/*.tbd               the system symbols these objects and generated code import, and nothing else
  <dir>/x2_builtin.metallib     the backend's own shaders (graphics/*.metal)
  <dir>/sysroot/                a few C headers written for generated code (runtime/prebuilt/sysroot)
  <dir>/runtime.json            digest of the sources, SDK version, libraries
Linking a program then needs only this directory, clang and lld.
build() has the signature of x2build.ios_build; with an SDK but no matching prebuilt runtime it compiles everything.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import x2build  # noqa: E402

HOST_DIRS = ("runtime", "os", "graphics", "audio", "host")
SYSROOT = ROOT / "runtime" / "prebuilt" / "sysroot"
MODELS = {"tso": ["X2_MEMORY_TSO"], "ordered": [], "relaxed": ["X2_MEMORY_RELAXED"]}
FRAMEWORKS = ("UIKit", "Foundation", "Metal", "QuartzCore", "AudioToolbox", "AVFAudio", "GameController", "CoreGraphics")
WEAK_FRAMEWORKS = ("MetalFX",)
# What clang may call on its own in generated code, besides the functions the sysroot headers declare
COMPILER_CALLS = ("bzero", "__stack_chk_fail", "__stack_chk_guard", "memset_pattern16", "__udivti3", "__umodti3",
                  "__divti3", "__modti3", "__udivmodti4")
CFLAGS = ("-mcpu=apple-a15", "-fno-fast-math", "-fdeclspec", "-DX2_PORTABLE_SEG",
          "-Wno-unused-label", "-Wno-unused-variable", "-Wno-deprecated-declarations", "-Wno-unused-but-set-variable")

CLANG, SDK, PREBUILT = None, None, None


def configure(clang, sdk=None, prebuilt=None):
    global CLANG, SDK, PREBUILT
    CLANG, SDK, PREBUILT = Path(clang), Path(sdk) if sdk else None, Path(prebuilt) if prebuilt else None


def source_digest():
    """Digest of everything the runtime objects are made from; line endings do not count."""
    files = [p for d in HOST_DIRS for p in (ROOT / d).rglob("*") if p.suffix in (".c", ".h", ".m", ".metal")]
    files += [*x2build.RT.glob("*.[ch]"), ROOT / "host" / "notice.txt"]
    h = hashlib.sha256()
    for p in sorted(files, key=lambda p: p.relative_to(ROOT).as_posix()):
        h.update(p.relative_to(ROOT).as_posix().encode() + b"\0" + p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def prebuilt_info(path):
    """runtime.json of a prebuilt runtime that belongs to this source tree, or None."""
    try:
        info = json.loads((Path(path) / "runtime.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return info if info.get("sources") == source_digest() else None


def is_host_source(path):
    try:
        return Path(path).resolve().relative_to(ROOT).parts[0] in HOST_DIRS
    except ValueError:
        return False


def header_signature(dirs):
    return hashlib.sha256("".join(f"{h}:{h.stat().st_mtime_ns}:{h.stat().st_size};"
                                  for d in dirs for h in sorted(Path(d).rglob("*.h"))).encode()).hexdigest()


def compile_units(units, jobs, label="ios"):
    """units: (source, object, command).  Skips an object whose stamp matches; stops at the first failure."""
    pending = []
    for src, obj, cmd, sig in units:
        st, stamp = src.stat(), obj.with_suffix(".stamp")
        digest = hashlib.sha256(f"{cmd}\n{st.st_mtime_ns}\n{st.st_size}\n{sig}".encode()).hexdigest()
        if not (obj.exists() and stamp.exists() and stamp.read_text() == digest):
            pending.append((src, cmd, stamp, digest))
    print(f"[{label}] compiling {len(pending)}/{len(units)} units (jobs={jobs})", flush=True)

    def one(item):
        src, cmd, stamp, digest = item
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
        if r.returncode:
            return src.name, r.stderr or r.stdout
        stamp.write_text(digest)
        return None

    with ThreadPoolExecutor(jobs) as ex:
        for bad in ex.map(one, pending):
            if bad:
                print(f"{bad[0]}:\n{bad[1][-4000:]}", file=sys.stderr)
                raise SystemExit(f"{label} compile failed: {bad[0]}")


def link(objs, exe, sysroot, libs, order_file=None, extra=()):
    rsp = Path(exe).with_suffix(".rsp") if not Path(exe).parent.name.endswith(".app") else Path(objs[0]).parent / "link.rsp"
    rsp.write_text("\n".join('"' + str(o).replace("\\", "/") + '"' for o in objs) + "\n", encoding="utf-8")
    r = subprocess.run([str(CLANG), "-target", f"arm64-apple-ios{x2build.IOS_MIN}", "-isysroot", str(sysroot), "-fuse-ld=lld",
                        f"@{rsp}", *(["-Wl,-order_file," + str(Path(order_file).resolve())] if order_file else []),
                        *extra, *libs, "-o", str(exe)], capture_output=True, text=True, errors="replace")
    if r.returncode:
        print(r.stderr[-6000:], file=sys.stderr)
        raise SystemExit("iOS link failed")


def sdk_libs():
    return [a for f in FRAMEWORKS for a in ("-framework", f)] + [a for f in WEAK_FRAMEWORKS for a in ("-weak_framework", f)]


def prebuilt_libs(prebuilt, libraries):
    """All libraries, libSystem included, come from the prebuilt runtime's lib/, none from the sysroot."""
    return ["-nostdlib"] + [a for lib in libraries for a in (
        (["-Xlinker", "-weak_library", "-Xlinker"] if lib["weak"] else []) + [str(prebuilt / "lib" / lib["tbd"])])]


def define_value(defines, name):
    for d in defines:
        key, _, value = d.partition("=")
        if key == name:
            return value.strip('"') or "1"
    return None


def game_table(out, defines, incs):
    """The per-program half of the interface in x2/game.h."""
    extra = int(define_value(defines, "X2_EXTRA_MODULES") or 0)
    base = re.search(r"HLE_BASE\s+(\w+)", (ROOT / "runtime/prebuilt/recomp_dispatch.h").read_text(encoding="utf-8")).group(1)
    # HLE_COUNT comes from the generated header: its digest here makes a new lift rebuild this unit
    header = next(p for p in (Path(i) / "recomp_dispatch.h" for i in incs) if p.exists())
    path = Path(out) / "x2_game.c"
    x2build._write_text_if_changed(path, f'''/* {hashlib.sha256(header.read_bytes()).hexdigest()} */
#include "recomp_dispatch.h"
#include "x2/game.h"
_Static_assert(HLE_BASE == {base} && HLE_STRIDE == 8, "the import sentinels differ from the prebuilt runtime");
extern const x2_aot_module *const x2_extra_modules[];
const x2_game_info x2_game = {{ {json.dumps(define_value(defines, "X2_GUEST_MODULE") or "")}, HLE_COUNT, {
        1 if define_value(defines, "X2_PERMISSIVE_DEFAULT") else 0}, {extra}, {"x2_extra_modules" if extra else "0"} }};
''')
    return path


def host_extra():
    d = ROOT / "host" / "ios"
    return [d / n for n in ("x2_perf_overlay.m", "x2_launcher.m", "x2_notice.m", "x2_data.m", "x2_unpack.c", "x2_thread_counts.m", "x2_host_profile.c")] + [
        ROOT / "graphics" / "x2_metal.m"]


def build(out, srcs, incs, app_name, bundle_id, archs=("arm64",), defines=(), resources=(), optimize_aot=False,
          obj_tag="", pgo=None, profile=None, order_file=None):
    out = Path(out)
    if not CLANG.is_file():
        raise SystemExit(f"clang not found: {CLANG}")
    if pgo:
        raise SystemExit("PGO builds need the WSL route (tools/x2build.py)")
    model = next((m for m, d in MODELS.items() if d and d[0] in defines), "ordered")
    info = None if "X2_STACK_ORDERED" in defines else prebuilt_info(PREBUILT)
    if not info and not SDK:
        raise SystemExit("the prebuilt runtime is missing or does not match this source tree, and no iPhoneOS SDK is set")
    srcs = [Path(s) for s in srcs]
    if info:
        srcs = [s for s in srcs if not is_host_source(s)] + [game_table(out, defines, incs)]
        sysroot, builtin = PREBUILT / "sysroot", PREBUILT / "x2_builtin.metallib"
        print(f"[ios] prebuilt runtime: {model}, SDK {info['sdk']}", flush=True)
    else:
        known = {s.resolve() for s in srcs}
        srcs += [s for s in host_extra() if s.resolve() not in known]
        # the module name reaches the compiler without a shell here, so without the quotes a shell would strip
        defines = [d.replace('"', "") if d.startswith("X2_GUEST_MODULE=") else d for d in defines]
        sysroot = SDK
        shipped = PREBUILT / "x2_builtin.metallib" if PREBUILT else None
        from shader_pack import METAL
        builtin = shipped if shipped and shipped.is_file() and not METAL.is_file() else x2build.ios_builtin_metal(out)
    import shell_settings
    resources = [*resources, (builtin, "shaders/x2_builtin.metallib"),
                 (shell_settings.write(out / "launcher.json", profile), "x2/launcher.json")]
    lanes = x2build.lane_header(out)
    gen_sig = header_signature((x2build.RT, ROOT / "runtime" / "pcrecomp", lanes, ROOT / "runtime/prebuilt"))
    host_sig = gen_sig + header_signature(ROOT / d for d in HOST_DIRS) + (ROOT / "host" / "notice.txt").read_text(encoding="utf-8")

    app = out / "ios-arm64" / "Payload" / f"{app_name}.app"
    shutil.rmtree(app.parents[1], ignore_errors=True)
    app.mkdir(parents=True)
    objdir = out / ("ios-obj-arm64" + (f"-{obj_tag}" if obj_tag else "") + ("" if info else "-sdk"))
    objdir.mkdir(exist_ok=True)
    units, objs = [], []
    for s in srcs:
        o = objdir / (s.stem + ".o")
        generated = (s.parent / "recomp_funcs.h").exists()
        opt = ["-O0"] if generated else ["-O2"]
        if optimize_aot and re.match(r"(module_\w+?_)?recomp_funcs_\d", s.name):
            # the reasons for these options are at the same place in x2build.ios_build
            opt = ["-O2", "-finline-hint-functions", "-fno-stack-protector", "-fno-delete-null-pointer-checks", f"-I{lanes}"]
        ro = [f"-D{k}={v}" for k, v in x2build.readonly_defines(s.parent).items()] if generated else []
        cmd = [str(CLANG), "-target", f"arm64-apple-ios{x2build.IOS_MIN}", "-isysroot", str(sysroot), *CFLAGS,
               *(["-fobjc-arc"] if s.suffix == ".m" else []), "-Werror=implicit-function-declaration",
               *[f"-D{d}" for d in defines], *[f"-I{i}" for i in incs], *opt, *ro, "-c", str(s), "-o", str(o)]
        units.append((s, o, cmd, host_sig if is_host_source(s) else gen_sig))
        objs.append(o)
    compile_units(units, min(os.cpu_count() or 8, 10 if optimize_aot else 16))
    if info:
        objs += sorted((PREBUILT / model).glob("*.o"))
        libs = prebuilt_libs(PREBUILT, info["libraries"])
    else:
        libs = sdk_libs()
    print("[ios] linking", flush=True)
    link(objs, app / app_name, sysroot, libs, order_file)
    package(app, app_name, bundle_id, resources)
    ipa = out / f"{app_name}-arm64.ipa"
    with zipfile.ZipFile(ipa, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(p for p in app.rglob("*") if p.is_file()):
            item = zipfile.ZipInfo(f.relative_to(app.parents[1]).as_posix())
            item.external_attr = (0o755 if f.name == app_name else 0o644) << 16
            item.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(item, f.read_bytes())
    print(f"[ios] {ipa.name}  {ipa.stat().st_size} bytes", flush=True)
    return [ipa]


def package(app, app_name, bundle_id, resources):
    plist = (ROOT / "host" / "ios" / "Info.plist.in").read_text(encoding="utf-8")
    for k, v in {"EXECUTABLE": app_name, "BUNDLE_ID": bundle_id, "NAME": app_name, "MIN_OS": x2build.IOS_MIN,
                 "BUILD": time.strftime("%Y%m%d.%H%M%S")}.items():
        plist = plist.replace(f"@{k}@", v)
    (app / "Info.plist").write_text(plist, encoding="utf-8")
    for src, dst in resources:
        target = app / dst
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)


# ---- building the prebuilt runtime ----

STUB = '''#include "recomp_dispatch.h"
const recomp_entry_t recomp_dispatch_table[] = {{ 0, 0 }}; const uint32_t recomp_dispatch_count = 0;
const hle_import_t recomp_imports[] = {{ 0, 0, 0 }};
const unsigned char x2_guest_image[1] = { 0 }; const size_t x2_guest_image_len = 1;
const x2_game_info x2_game = { "stub.exe", 0, 0, 0, 0 };
'''
# Every inline helper generated code can use is compiled when this unit is.
HEADER_PROBE = '#include "x2_lifted.h"\n#include "x2_eh.h"\nint x2_probe(void) { return (int)sizeof(CPU); }\n'


def declared_functions():
    names = set(COMPILER_CALLS)
    for h in (SYSROOT / "usr" / "include").glob("*.h"):
        text = h.read_text(encoding="utf-8")
        names |= set(re.findall(r"(?<![\w#])\*?(\w+)\((?=[a-z_].*\).*;)", re.sub(r"(?m)^#.*$", "", text)))
        names |= {n + s for n in re.findall(r"X2_MATH\d\((\w+)\)", re.sub(r"(?m)^#.*$", "", text)) for s in ("", "f")}
        names |= set(re.findall(r"\*(__std\w+)", text))
    return names - {"__attribute__", "format", "void"}


def imported_symbols(objdump, exe):
    """{library leaf name: symbols} and [(install name, leaf name, compatibility version, current version)] of a linked executable."""
    text = subprocess.run([str(objdump), "--macho", "--bind", "--lazy-bind", str(exe)], capture_output=True, text=True, check=True).stdout
    used = {}
    for line in text.splitlines():      # "__DATA __got 0x... pointer 0 UIKit _symbol (weak_import)"; lazy rows have no type and addend
        m = re.match(r"__\w+\s+__\S+\s+0x\w+\s.*?(\S+)\s+(_\S+|dyld_stub_binder)(?:\s+\(weak.import\))?$", line.strip())
        if m:
            used.setdefault(m.group(1), set()).add(m.group(2))
    libs = []
    listing = subprocess.run([str(objdump), "--macho", "--dylibs-used", str(exe)], capture_output=True, text=True, check=True).stdout
    for line in listing.splitlines()[1:]:
        path = line.strip().split(" (")[0]
        # frameworks look at the version an app was linked with, so the stubs carry the SDK's
        versions = re.search(r"compatibility version ([\d.]+), current version ([\d.]+)", line).groups()
        libs.append((path, re.sub(r"(\.[A-Z0-9]+)?\.dylib$", "", path.rsplit("/", 1)[-1]), *versions))
    return used, libs


def sdk_exports(sdk, names):
    """Those of names that libSystem (with what it re-exports) has in this SDK."""
    text = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in
                     [sdk / "usr/lib/libSystem.tbd", sdk / "usr/lib/libSystem.B.tbd", *(sdk / "usr/lib/system").glob("*.tbd")] if p.exists())
    have = set(re.findall(r"[\w$.]+", text))
    return {n for n in names if "_" + n in have}


def write_tbd(path, install, symbols, compatibility, current):
    rows = ",\n                       ".join(f"'{s}'" for s in sorted(symbols))
    path.write_text(f"--- !tapi-tbd\ntbd-version:     4\ntargets:         [ arm64-ios ]\ninstall-name:    '{install}'\n"
                    f"current-version: {current}\ncompatibility-version: {compatibility}\n" +
                    (f"exports:\n  - targets:         [ arm64-ios ]\n    symbols:         [ {rows} ]\n" if symbols else "") + "...\n",
                    encoding="utf-8", newline="\n")


def build_runtime(dest, objdump):
    dest, digest = Path(dest), source_digest()
    shutil.rmtree(dest, ignore_errors=True)
    (dest / "lib").mkdir(parents=True)
    # Programs must record the SDK version the runtime was compiled with: iOS chooses behavior by it
    sdk = json.loads((SDK / "SDKSettings.json").read_text(encoding="utf-8"))["Version"]
    own = dest / "sysroot"
    shutil.copytree(SYSROOT, own, ignore=shutil.ignore_patterns("README.md"))
    (own / "SDKSettings.json").write_text(json.dumps({"CanonicalName": f"iphoneos{sdk}", "Version": sdk,
                                                      "MaximumDeploymentTarget": f"{sdk}.99"}) + "\n", encoding="utf-8")
    inc = [ROOT / "runtime/prebuilt", x2build.RT, ROOT / "runtime/pcrecomp", ROOT / "runtime/include", ROOT / "os/win64",
           ROOT / "graphics", ROOT / "audio"]
    srcs = x2build.runtime_sources(ROOT / "none", [ROOT / "host/console/x2_run.c", ROOT / "host/ios/x2_console_entry.c",
                                                   ROOT / "host/ios/x2_app.m", *host_extra()])[0]
    srcs = [s for s in map(Path, srcs) if is_host_source(s)]
    # No local paths in objects that are passed on
    common = [str(CLANG), "-target", f"arm64-apple-ios{x2build.IOS_MIN}", *CFLAGS, "-O2", f"-ffile-prefix-map={ROOT}=.",
              f"-ffile-prefix-map={ROOT.as_posix()}=.", "-DX2_PREBUILT", "-DX2_NO_MAIN", *[f"-I{i}" for i in inc]]
    with tempfile.TemporaryDirectory() as tmp:
        tmp, units = Path(tmp), []
        for model, defines in MODELS.items():
            (dest / model).mkdir()
            units += [(s, dest / model / (s.stem + ".o"),
                       [*common, "-isysroot", str(SDK), *(["-fobjc-arc"] if s.suffix == ".m" else []), *[f"-D{d}" for d in defines],
                        "-c", str(s), "-o", str(dest / model / (s.stem + ".o"))], "") for s in srcs]
        lanes = x2build.lane_header(tmp)
        (tmp / "stub.c").write_text(STUB, encoding="utf-8")
        (tmp / "probe.c").write_text(HEADER_PROBE, encoding="utf-8")
        units.append((tmp / "stub.c", tmp / "stub.o", [*common, "-isysroot", str(SDK), "-c", str(tmp / "stub.c"), "-o", str(tmp / "stub.o")], ""))
        for name, root in (("sdk", SDK), ("own", own)):
            units.append((tmp / "probe.c", tmp / f"probe-{name}.o", [
                *common, "-Werror=implicit-function-declaration", f"-I{lanes}", "-isysroot", str(root), "-c", str(tmp / "probe.c"),
                "-o", str(tmp / f"probe-{name}.o")], ""))
        compile_units(units, min(os.cpu_count() or 8, 12))
        for p in dest.rglob("*.stamp"):
            p.unlink()
        if (tmp / "probe-sdk.o").read_bytes() != (tmp / "probe-own.o").read_bytes():
            raise SystemExit("runtime/prebuilt/sysroot gives other code than the SDK headers")
        # The symbols each library must offer are read off an executable linked with the SDK
        used, libs = {}, []
        for model in MODELS:
            exe = tmp / f"stub-{model}"
            link([*sorted((dest / model).glob("*.o")), tmp / "stub.o"], exe, SDK, sdk_libs(), extra=["-Wl,-no_fixup_chains"])
            found, libs = imported_symbols(objdump, exe)
            for k, v in found.items():
                used.setdefault(k, set()).update(v)
        used.setdefault("libSystem", set()).update("_" + n for n in sdk_exports(SDK, declared_functions()))
        unknown = set(used) - {lib[1] for lib in libs}
        if unknown:
            raise SystemExit(f"symbols from libraries that are not linked: {unknown}")
        table = []
        for install, leaf, *versions in libs:
            write_tbd(dest / "lib" / f"{leaf}.tbd", install, used.get(leaf, set()), *versions)
            table.append({"tbd": f"{leaf}.tbd", "weak": leaf in WEAK_FRAMEWORKS})
        # and an executable linked without the SDK shows that nothing is missing
        for model in MODELS:
            link([*sorted((dest / model).glob("*.o")), tmp / "stub.o"], tmp / f"check-{model}", own, prebuilt_libs(dest, table))
        shutil.copyfile(x2build.ios_builtin_metal(tmp), dest / "x2_builtin.metallib")
    clang = subprocess.run([str(CLANG), "--version"], capture_output=True, text=True).stdout.splitlines()[0]
    (dest / "runtime.json").write_text(json.dumps(
        {"sources": digest, "sdk": sdk, "clang": clang, "libraries": table}, indent=2) + "\n", encoding="utf-8")
    print(f"[runtime] {len(srcs)} units x {len(MODELS)} models, {sum(map(len, used.values()))} system symbols, "
          f"{sum(p.stat().st_size for p in dest.rglob('*') if p.is_file()) / 1e6:.1f} MB -> {dest}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sdk", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--clang", type=Path, default=x2build.LLVM / "clang.exe")
    ap.add_argument("--objdump", type=Path, default=None)
    a = ap.parse_args()
    if sys.platform == "darwin":
        def xcrun(*args):
            return Path(subprocess.run(["xcrun", "--sdk", "iphoneos", *args], capture_output=True, text=True, check=True).stdout.strip())
        import shader_pack
        shader_pack.METAL, shader_pack.METALLIB = xcrun("--find", "metal"), xcrun("--find", "metallib")
        a.sdk = a.sdk or xcrun("--show-sdk-path")
    if not a.sdk:
        ap.error("--sdk is needed outside macOS")
    configure(a.clang, a.sdk.resolve())
    build_runtime(a.out.resolve(), a.objdump or a.clang.with_name("llvm-objdump" + a.clang.suffix))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
