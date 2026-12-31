"""在 macOS（Apple 芯片）上备好随包组件 runtime/{python,llvm,bin,ios}，之后运行 packaging/build.py mac。

用法：python3 packaging/mac_runtime.py <vkd3d 源码目录> <SPIRV-Headers 的 include 目录>
需要 Xcode；vkd3d 源码目录的要求见 packaging/build_vkd3d.py。
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
TARGET = "arm64-apple-macos12"
PYTHON = ("https://github.com/astral-sh/python-build-standalone/releases/download/20261215/"
          "cpython-3.13.18%2B20261215-aarch64-apple-darwin-install_only_stripped.tar.gz",
          "d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8")
PACKAGES = ("pefile==2024.8.26", "capstone==5.0.9")
LLVM = ("https://github.com/llvm/llvm-project/releases/download/llvmorg-22.1.8/LLVM-22.1.8-macOS-ARM64.tar.xz",
        "f260f4f7c0d430828a81ae8a3826a1d63fc0963ec2459489308cc23b1f7eab4f")
UNUSED = ("test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "pydoc_data")


def run(*args, **kw):
    subprocess.run([str(a) for a in args], check=True, **kw)


def download(url, digest, path):
    h = hashlib.sha256()
    with urllib.request.urlopen(url) as r, open(path, "wb") as f:
        while block := r.read(1 << 20):
            f.write(block)
            h.update(block)
    if h.hexdigest() != digest:
        raise SystemExit(f"校验值不符：{url}")
    return path


def portable(path):
    """程序只能依赖系统自带的库，否则到别的机器上无法运行。"""
    lines = subprocess.run(["otool", "-L", str(path)], capture_output=True, text=True, check=True).stdout.splitlines()[1:]
    bad = [s.split()[0] for s in lines if not s.strip().startswith(("/usr/lib/", "/System/"))]
    if bad:
        raise SystemExit(f"{path.name} 依赖非系统库：{bad}")


def install(src, dst):
    """去掉符号并重新做本地签名（arm64 上改动过的程序不签名不能运行）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    dst.chmod(0o755)
    run("strip", "-S", "-x", dst)
    run("codesign", "--force", "--sign", "-", dst)
    portable(dst)


def python(tmp):
    archive = download(*PYTHON, tmp / "python.tar.gz")
    run("tar", "-xzf", archive, "-C", tmp)
    home = tmp / "python"
    run(home / "bin/python3", "-m", "pip", "install", "--quiet", "--only-binary", "capstone", "--no-compile", *PACKAGES)
    lib = home / "lib/python3.13"
    for name in UNUSED:
        shutil.rmtree(lib / name, ignore_errors=True)
    for p in [*(lib / "site-packages").glob("pip*"), *home.rglob("__pycache__"), *home.glob("lib/tcl*"), *home.glob("lib/tk*"),
              *home.glob("lib/itcl*"), *home.glob("lib/thread*"), home / "include", home / "share"]:
        shutil.rmtree(p, ignore_errors=True)
    out = RUNTIME / "python"
    shutil.rmtree(out, ignore_errors=True)
    (out / "bin").mkdir(parents=True)
    shutil.copy2(home / "bin/python3.13", out / "bin/python3")
    shutil.copytree(home / "lib", out / "lib", ignore=shutil.ignore_patterns("pkgconfig", "*.a", "libtcl*", "libtk*", "config-3.13*"))
    run(out / "bin/python3", "-B", "-I", "-c", "import ssl, tomllib, pefile, capstone; capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)")


def llvm(tmp):
    archive = download(*LLVM, tmp / "llvm.tar.xz")
    run("tar", "-xJf", archive, "-C", tmp, "--strip-components", "1", "--include", "*/bin/clang-22", "--include", "*/bin/lld",
        "--include", "*/bin/llvm-objdump", "--include", "*/lib/clang/22/include/*")
    archive.unlink()
    out = RUNTIME / "llvm"
    shutil.rmtree(out, ignore_errors=True)
    install(tmp / "bin/clang-22", out / "bin/clang")
    install(tmp / "bin/lld", out / "bin/ld64.lld")
    shutil.copytree(tmp / "lib/clang/22/include", out / "lib/clang/22/include")
    shutil.copy2(tmp / "bin/llvm-objdump", RUNTIME / "llvm-objdump")         # 只在生成 iOS 运行时时用，不随包


def x2_msl(tmp):
    src = ROOT / "toolchain/build/upstream/spirv-cross"
    files = [src / f"{n}.cpp" for n in ("spirv_cross", "spirv_cfg", "spirv_cross_parsed_ir", "spirv_parser", "spirv_glsl", "spirv_msl")]
    files.append(ROOT / "toolchain/tools/x2_msl.cpp")

    def one(f):
        o = tmp / f"{f.stem}.o"
        run("xcrun", "clang++", "-target", TARGET, "-std=c++17", "-O2", f"-I{src}", "-c", f, "-o", o)
        return o
    with ThreadPoolExecutor(os.cpu_count()) as ex:
        objs = list(ex.map(one, files))
    run("xcrun", "clang++", "-target", TARGET, *objs, "-o", tmp / "x2_msl")
    install(tmp / "x2_msl", RUNTIME / "bin/x2_msl")


def compiler(tmp, vkd3d, spirv):
    run(sys.executable, ROOT / "packaging/build_vkd3d.py", vkd3d, spirv, "-o", tmp / "vkd3d-compiler")
    install(tmp / "vkd3d-compiler", RUNTIME / "bin/vkd3d-compiler")


def main():
    vkd3d, spirv = (Path(a).resolve() for a in sys.argv[1:3])
    (ROOT / "build").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as c, \
            tempfile.TemporaryDirectory() as d, ThreadPoolExecutor(4) as ex:
        steps = [("python/bin/python3", python, a), ("llvm/bin/clang", llvm, b), ("bin/x2_msl", x2_msl, c),
                 ("bin/vkd3d-compiler", lambda tmp: compiler(tmp, vkd3d, spirv), d)]
        jobs = [ex.submit(step, Path(tmp)) for made, step, tmp in steps if not (RUNTIME / made).exists()]     # 已有的沿用
        for j in jobs:
            j.result()
    run(sys.executable, ROOT / "toolchain/tools/ios_native.py", "--out", RUNTIME / "ios", "--clang", RUNTIME / "llvm/bin/clang",
        "--objdump", RUNTIME / "llvm-objdump")


if __name__ == "__main__":
    if sys.platform != "darwin" or len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main()
