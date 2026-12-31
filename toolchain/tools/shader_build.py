"""Compile a directory of DXBC into the app's offline shader pack (runs the stages of tools/shader_pack.py in order).

Usage:
  py tools/shader_build.py <DXBC directory> <output directory>   writes <output directory>/x2_shaders.pack, intermediates next to it
  py tools/shader_build.py --bootstrap              compile the MSL emitter tools/x2_msl.cpp in WSL

Any DXBC file names work (*.dxbc); a game's shaders can be dumped at run time with X2_DUMP_SHADERS=<directory>.  Stages skip outputs that exist,
so it can be rerun.  Needs vkd3d-compiler and x2_msl in WSL (paths in shader_pack.py).  With the Windows version of the
Metal Developer Tools the pack holds compiled libraries, without them MSL source.
"""
import argparse
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import devenv  # noqa: E402
import shader_pack  # noqa: E402


def build(dump, out):
    """Return the path of the shader pack; stop when any stage fails."""
    for stage, *args in stages(dump, out):
        print(f"[shaders] {stage}", flush=True)
        if subprocess.run([sys.executable, str(ROOT / "tools" / "shader_pack.py"), stage, *map(str, args)]).returncode:
            raise SystemExit(f"shader stage failed: {stage}")
    return Path(out).resolve() / "x2_shaders.pack"


def stages(dump, out, metal=None):
    """The shader_pack.py command lines, in order.  Without Apple's Metal Developer Tools the pack carries MSL source,
    which the device compiles (graphics/x2_metal.m, entry_library)."""
    metal = shader_pack.METAL.is_file() and shader_pack.METALLIB.is_file() if metal is None else metal
    source = () if metal else ("--source",)
    dump, out = Path(dump).resolve(), Path(out).resolve()
    if not any(dump.glob("*.dxbc")):
        raise SystemExit(f"no DXBC in {dump}")
    spv, final, meta, mesh = (out / d for d in ("shader_msl", "shader_final", "shader_meta", "shader_mesh"))
    keys, pack = out / "shader_keys.tsv", out / "x2_shaders.pack"
    offline = (
            ("check", "--dir", final),
            # fast math for pixel and compute shaders, strict for vertex shaders (measured, see docs/reference/graphics.md)
            ("air", "--dir", final, "--math", "mixed"),
            ("lib", "--dir", final)) if metal else ()
    return (
            ("spv", "--dump", dump, "--out", spv),
            ("msl", "--dir", spv, "--out", final),
            ("buffers", "--dir", final, "--dump", dump),
            ("points", "--dir", final),
            *offline,
            ("keys", "--dump", dump, "--out", keys),
            ("meta", "--dir", final, "--dump", dump, "--out", meta),
            ("mesh", "--dir", final, "--dump", dump, "--meta", meta, "--keys", keys, "--out", mesh, *source),
            ("pack", "--dir", final, "--meta", meta, "--keys", keys, "--mesh", mesh, "--out", pack, *source))


def bootstrap(target=shader_pack.SPIRV_CROSS):
    """Compile x2_msl with SPIRV-Cross at the locked commit and write it to target inside WSL."""
    src = ROOT / "build" / "upstream" / "spirv-cross"
    want = tomllib.loads((ROOT / "upstream" / "upstream.lock.toml").read_text(encoding="utf-8"))["spirv-cross"]["commit"]
    head = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if head != want:
        import upstream_sync
        upstream_sync.sync("spirv-cross")
    w = devenv.win_to_wsl
    r = devenv.run_wsl(None, script=(
        "B=~/x2sc-build\n"
        f"cmake -S '{w(src)}' -B $B -DCMAKE_BUILD_TYPE=Release -DSPIRV_CROSS_ENABLE_TESTS=OFF >/dev/null\n"
        "make -C $B -j8 spirv-cross-msl >/dev/null\n"
        f"c++ -std=c++17 -O2 -I'{w(src)}' '{w(ROOT / 'tools' / 'x2_msl.cpp')}' -L$B "
        f"-lspirv-cross-msl -lspirv-cross-glsl -lspirv-cross-core -o '{target}.new'\n"
        f"mv '{target}.new' '{target}'\n"))
    if r.returncode:
        raise SystemExit("compiling x2_msl failed")
    print(f"x2_msl -> {target} (SPIRV-Cross {want[:12]})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dump", nargs="?", type=Path)
    ap.add_argument("out", nargs="?", type=Path)
    ap.add_argument("--bootstrap", action="store_true", help="compile x2_msl")
    a = ap.parse_args()
    if a.bootstrap:
        bootstrap()
    if a.dump and a.out:
        build(a.dump, a.out)
    elif a.dump or not a.bootstrap:
        ap.error("give a DXBC directory and an output directory")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
