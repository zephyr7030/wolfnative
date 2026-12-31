"""把 vkd3d-compiler 编译成单个程序：Windows 上为静态 CRT 的 exe，macOS 上为 arm64 程序。

用法：py packaging/build_vkd3d.py <vkd3d 源码目录> <SPIRV-Headers 的 include 目录> [-o runtime/bin/vkd3d-compiler[.exe]]

源码：https://gitlab.winehq.org/wine/vkd3d.git，提交见 COMMIT，不做改动；目录里须已有 flex/bison/widl 的
生成文件（在 Linux 上 ./autogen.sh && ./configure && make 一次即可）。Windows 适配全部在 packaging/vkd3d/。
vkd3d 采用 LGPL-2.1-or-later，随包分发时附上 LICENSE，并提供上述源码与本目录。
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

COMMIT = "d881922d6a8324e16383b007f8d116406e6069c4"
ROOT = Path(__file__).resolve().parents[1]
SHIM = ROOT / "packaging" / "vkd3d"
MAC = sys.platform == "darwin"

SHADER = ("checksum d3d_asm d3dbc dxbc dxil fx glsl hlsl hlsl.tab hlsl.yy hlsl_codegen hlsl_constant_ops ir msl "
          "preproc.tab preproc.yy spirv tpf vkd3d_shader_main").split()
COMMON = "debug error memory string".split()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", type=Path)
    ap.add_argument("spirv", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=ROOT / "runtime" / "bin" / ("vkd3d-compiler" if MAC else "vkd3d-compiler.exe"))
    ap.add_argument("--clang", default="/usr/bin/clang" if MAC else r"C:\Program Files\LLVM\bin\clang.exe")
    a = ap.parse_args()
    src, lib = a.src.resolve(), a.src.resolve() / "libs"
    files = [lib / "vkd3d-shader" / f"{n}.c" for n in SHADER] + [lib / "vkd3d-common" / f"{n}.c" for n in COMMON]
    files.append(src / "programs" / "vkd3d-compiler" / "main.c")
    if MAC:
        env, target, crt = None, ["-target", "arm64-apple-macos12"], []
    else:
        sys.path.insert(0, str(ROOT / "toolchain" / "tools"))
        import devenv
        env, target, crt = devenv.msvc_env(), ["-target", "x86_64-pc-windows-msvc"], ["-fms-runtime-lib=static"]
        files.append(SHIM / "getopt.c")
    # 适配目录排在最前：config.h 盖过 configure 在 Linux 上生成的那份
    windows = ["-D_CRT_SECURE_NO_WARNINGS", "-D_USE_MATH_DEFINES", "-D_CRT_NONSTDC_NO_WARNINGS", "-DWIN32_LEAN_AND_MEAN"]
    flags = [*target, "-std=gnu11", "-O2", *crt, "-w", *([] if MAC else windows),
             "-DLIBVKD3D_SHADER_SOURCE", "-DVKD3D_DEBUG_ENV=VKD3D_SHADER_DEBUG",
             *[f"-I{d}" for d in (ROOT / "build" / "vkd3d-config" if MAC else SHIM, src / "include" / "private", src / "include", lib / "vkd3d-shader", a.spirv.resolve())]]
    if MAC:         # 只要 config.h；同目录的 getopt.h、unistd.h 是给 Windows 的
        (ROOT / "build" / "vkd3d-config").mkdir(parents=True, exist_ok=True)
        shutil.copy2(SHIM / "config.h", ROOT / "build" / "vkd3d-config" / "config.h")
    with tempfile.TemporaryDirectory() as tmp:
        def one(f):
            o = Path(tmp) / f"{f.parent.name}-{f.name}.o"
            r = subprocess.run([a.clang, *flags, "-c", str(f), "-o", str(o)], env=env, capture_output=True, text=True)
            return o, f.name, r.returncode, r.stderr
        with ThreadPoolExecutor(8) as ex:
            res = list(ex.map(one, files))
        for _, name, rc, err in res:
            if rc:
                print(f"== {name}\n{err[-2500:]}", file=sys.stderr)
        if any(rc for _, _, rc, _ in res):
            raise SystemExit("vkd3d-compiler 编译失败")
        a.out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([a.clang, *target, *crt, *([] if MAC else ["-fuse-ld=lld"]),
                        *[str(o) for o, *_ in res], "-o", str(a.out.resolve())], env=env, check=True)
    print(f"{a.out}  {a.out.stat().st_size} bytes")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
