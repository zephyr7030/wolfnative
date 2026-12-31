"""打包 WolfNative。

用法：
  py packaging/build.py portable    单文件绿色版 -> dist-release/WolfNative.exe
  py packaging/build.py installer   NSIS 安装包 -> dist-release/
  python3 packaging/build.py mac    macOS 应用与 dmg（先运行 packaging/mac_runtime.py） -> dist-release/
  py packaging/build.py payload     只生成 build/stage 与 build/payload.bin

随包内容由下面的白名单决定，没列出的一律不进包（上游源码树里大部分文件构建时用不到）。
"""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / "build" / "stage"
PAYLOAD = ROOT / "build" / "payload.bin"
RELEASE = ROOT / "dist-release"
LLVM = Path(os.environ.get("WOLFNATIVE_LLVM", r"C:\Program Files\LLVM"))

TOOLCHAIN = [
    "LICENSE", "DISCLAIMER.md", "README.md", "pyproject.toml",
    "audio", "graphics", "host", "os", "runtime", "tools",
    "upstream/upstream.lock.toml", "upstream/patches",
    # pcrecomp：只有这几个模块会被 catalog64 / lift64 导入，头文件参与编译
    "build/upstream/pcrecomp/LICENSE", "build/upstream/pcrecomp/NOTICE",
    "build/upstream/pcrecomp/tools/disasm/disasm32.py", "build/upstream/pcrecomp/tools/disasm/disasm64.py",
    "build/upstream/pcrecomp/tools/lift/generate64.py", "build/upstream/pcrecomp/tools/lift/lift32_cpu.py",
    "build/upstream/pcrecomp/tools/lift/lift64_cpu.py",
    "build/upstream/pcrecomp/runtime/recomp64_cpu",
]
MAC = sys.platform == "darwin"
EXE = "" if MAC else ".exe"
SKIP_DIRS = {"__pycache__", ".git"}
FORBIDDEN = {"drm"}     # 这类目录出现在包里就中止


def copy(src: Path, dst: Path):
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns(*SKIP_DIRS, "*.pyc"))
    elif src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    else:
        raise SystemExit(f"缺少打包所需文件：{src}")


def stage():
    shutil.rmtree(STAGE, ignore_errors=True)
    for rel in TOOLCHAIN:
        copy(ROOT / "toolchain" / rel, STAGE / "toolchain" / rel)
    rt = STAGE / "runtime"
    copy(ROOT / "runtime" / "python", rt / "python")
    for name in ("x2_msl", "vkd3d-compiler"):
        copy(ROOT / "runtime" / "bin" / (name + EXE), rt / "bin" / (name + EXE))
    sys.path.insert(0, str(ROOT / "toolchain" / "tools"))
    import ios_native
    if not ios_native.prebuilt_info(ROOT / "runtime" / "ios"):
        raise SystemExit("runtime/ios 缺失或与 toolchain/ 源码不一致，请重新生成："
                         "py toolchain/tools/ios_native.py --sdk <iPhoneOS.sdk> --out runtime/ios")
    copy(ROOT / "runtime" / "ios", rt / "ios")
    llvm = ROOT / "runtime" / "llvm" if MAC else LLVM
    if not MAC:         # 重编译结果只能在 Windows 上运行，macOS 版不带宿主
        import host_native
        if not host_native.available(ROOT / "runtime" / "host"):
            raise SystemExit("runtime/host 缺失或与 toolchain/ 源码不一致，请重新生成："
                             "py toolchain/tools/host_native.py --out runtime/host")
        copy(ROOT / "runtime" / "host", rt / "host")
    for name in ("clang", "ld64.lld"):
        copy(llvm / "bin" / (name + EXE), rt / "llvm" / "bin" / (name + EXE))
    for d in (llvm / "lib" / "clang").iterdir():
        copy(d / "include", rt / "llvm" / "lib" / "clang" / d.name / "include")
    copy(ROOT / "packaging" / "licenses", rt / "licenses")
    copy(ROOT / "toolchain/build/upstream/spirv-cross/LICENSE", rt / "licenses" / "SPIRV-Cross.txt")
    copy(ROOT / "LICENSE", rt / "licenses" / "WolfNative.txt")
    bad = [p for p in STAGE.rglob("*") if p.name.lower() in FORBIDDEN]
    if bad:
        raise SystemExit(f"不应进包：{bad}")


def payload():
    """自有容器：魔数、索引长度、JSON 索引 [[路径, 原始大小, 压缩后大小], ...]，随后依次是各文件的 zlib 数据。"""
    files = sorted(p for p in STAGE.rglob("*") if p.is_file())
    with ThreadPoolExecutor(8) as ex:       # zlib 压缩时释放 GIL
        blobs = list(ex.map(lambda p: zlib.compress(p.read_bytes(), 9), files))
    index = json.dumps([[p.relative_to(STAGE).as_posix(), p.stat().st_size, len(b)] for p, b in zip(files, blobs)],
                       ensure_ascii=False, separators=(",", ":")).encode()
    body = b"".join([b"WNPK0001", struct.pack("<Q", len(index)), index, *blobs])
    PAYLOAD.write_bytes(body)
    PAYLOAD.with_suffix(".id").write_text(hashlib.sha256(body).hexdigest(), encoding="ascii")
    print(f"payload：{len(files)} 个文件，{sum(p.stat().st_size for p in files) / 1e6:.0f} MB -> {len(body) / 1e6:.0f} MB")


def tauri(*args):
    npm = shutil.which("npm") or "npm"
    subprocess.run([npm, "run", "tauri", "build", "--", *args], cwd=ROOT, check=True)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("portable", "installer", "mac", "payload") or (mode == "mac") != MAC and mode != "payload":
        raise SystemExit(__doc__)
    stage()
    target = ROOT / "src-tauri" / "target" / "release"
    if mode != "installer":
        payload()
    if mode == "portable":
        tauri("--no-bundle", "--features", "portable")
        RELEASE.mkdir(exist_ok=True)
        shutil.copy2(target / "wolfnative.exe", RELEASE / "WolfNative.exe")
        print(RELEASE / "WolfNative.exe", (RELEASE / "WolfNative.exe").stat().st_size)
    elif mode == "mac":
        tauri("--features", "portable", "--bundles", "app,dmg", "--config", "src-tauri/tauri.mac.json")
        RELEASE.mkdir(exist_ok=True)
        for f in (target / "bundle" / "dmg").glob("*.dmg"):
            shutil.copy2(f, RELEASE / f.name)
            print(RELEASE / f.name, f.stat().st_size)
    elif mode == "installer":
        tauri("--config", "src-tauri/tauri.installer.json")
        RELEASE.mkdir(exist_ok=True)
        for f in (target / "bundle" / "nsis").glob("*-setup.exe"):
            shutil.copy2(f, RELEASE / f.name)
            print(RELEASE / f.name)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
