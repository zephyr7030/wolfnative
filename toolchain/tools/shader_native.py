"""The shader pipeline with native programs, in this process: DXBC -> SPIR-V (vkd3d-compiler) -> MSL (x2_msl), without WSL.

configure() points shader_pack.py and shader_build.py at the programs; the other stages are theirs.  Without Apple's Metal
tools the pack carries MSL source, which the device compiles on first use.
"""
import concurrent.futures
import subprocess
import sys
from pathlib import Path

import shader_build
import shader_pack

VKD3D = X2_MSL = None


def cmd_spv(args):
    src, out = Path(args.dump).resolve(), Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    files = sorted(src.glob("*.dxbc"))
    def one(f):
        o = out / (f.stem + ".spv")
        e = out / (f.stem + ".spverr")
        if o.exists() and o.stat().st_size > 0:
            return True
        r = subprocess.run([str(VKD3D), "-x", "dxbc-tpf", "-b", "spirv-binary", "-o", str(o), str(f)],
                           capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            o.unlink(missing_ok=True)
            e.write_text(r.stderr or r.stdout, encoding="utf-8", errors="replace")
            return False
        e.unlink(missing_ok=True)
        return True
    fails = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for ok in ex.map(one, files):
            if not ok:
                fails += 1
    print(f"spir-v: {len(list(out.glob('*.spv')))} modules, {fails} failures", flush=True)
    return 0


def cmd_msl(args):
    src = Path(args.dir).resolve()
    out = Path(args.out).resolve() if args.out else src
    out.mkdir(parents=True, exist_ok=True)
    files = sorted(src.glob("*.spv"))
    def one(f):
        m = out / (f.stem + ".metal")
        j = out / (f.stem + ".reflect.json")
        e = out / (f.stem + ".mslerr")
        if m.exists() and m.stat().st_size > 0 and j.exists() and j.stat().st_size > 0:
            return True
        r = subprocess.run([str(X2_MSL), str(f), str(m), str(j), "--msl-version", str(args.msl_version)],
                           capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            m.unlink(missing_ok=True)
            j.unlink(missing_ok=True)
            e.write_text(r.stderr or r.stdout, encoding="utf-8", errors="replace")
            return False
        e.unlink(missing_ok=True)
        return True
    fails = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for ok in ex.map(one, files):
            if not ok:
                fails += 1
    print(f"msl: {len(list(out.glob('*.metal')))} modules, {fails} failures", flush=True)
    return 0


def build(dump, out):
    """shader_build.build, but in this process, so that the functions above are used."""
    argv = sys.argv
    try:
        for stage, *args in shader_build.stages(dump, out):
            print(f"[shaders] {stage}", flush=True)
            sys.argv = ["shader_pack.py", stage, *map(str, args)]
            code = shader_pack.main()
            if code:
                raise SystemExit(f"着色器转换失败（{stage}，{code}）")
    finally:
        sys.argv = argv
    return Path(out).resolve() / "x2_shaders.pack"


def configure(vkd3d, x2_msl, metal_bin=None, suffix=""):
    global VKD3D, X2_MSL
    VKD3D, X2_MSL = Path(vkd3d), Path(x2_msl)
    shader_pack.cmd_spv, shader_pack.cmd_msl, shader_build.build = cmd_spv, cmd_msl, build
    if metal_bin:
        shader_pack.METAL, shader_pack.METALLIB = Path(metal_bin) / f"metal{suffix}", Path(metal_bin) / f"metallib{suffix}"
