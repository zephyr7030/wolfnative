"""Self-written CRT-free test program: run natively on Windows as the reference, then lifted to AOT, and packaged as a test app for the iPad on request.

  py tests/abi/check_files.py                       metal: per-pixel self-check on D3D11 (WARP), then lift and build the host
  py tests/abi/check_files.py --ios-syntax          also check the runtime layers' sources against the iOS SDK
  py tests/abi/check_files.py --ios-out build/abi-metal/ios    also package an unsigned IPA (with the offline shader pack)

The program checks every pixel itself and prints one PASS line on success; on failure it prints the pixel (P<x> <y> <actual> <expected>) and the source line
(E<line in hex>).  The GPU part has to run on an iPad: the Windows host has no Metal.  After signing and installing, start it with tools/ipad_observe.py
and look for the same PASS line in x2_stdout.txt.

--fixture names tests/abi/<name>/fixture.c; only metal exists at present.
"""
import argparse
import contextlib
import ctypes
import io
import json
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import devenv  # noqa: E402
import shader_build  # noqa: E402
import x2build  # noqa: E402

FXC = Path("C:/Program Files (x86)/Windows Kits/10/bin/10.0.26100.0/x64/fxc.exe")
SHADERS = {"vs": "VSMain", "ps": "PSMain", "bound_vs": "BoundVS", "bound_ps": "BoundPS",
           "cube_ps": "CubePS", "volume_ps": "VolumePS", "ms_ps": "MultisamplePS", "fullscreen_vs": "FullscreenVS",
           "null_ps": "NullPS", "null_state_ps": "NullStatePS", "varying_vs": "VaryingVS", "varying_ps": "VaryingPS",
           "dual_ps": "DualPS", "bias_vs": "BiasVS", "bias_ps": "BiasPS", "mrt_ps": "MrtPS"}


@contextlib.contextmanager
def quiet():
    """Hold back the build steps' output, but print it when one fails."""
    text = io.StringIO()
    try:
        with contextlib.redirect_stdout(text):
            yield
    except BaseException:
        print(text.getvalue()[-6000:])
        raise


def fxc(profile, entry, out):
    r = subprocess.run([str(FXC), "/nologo", "/T", profile, "/E", entry, "/Fo", str(out), str(HERE / "metal" / "fixture.hlsl")],
                       capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise SystemExit(f"fxc {entry}: {r.stdout}{r.stderr}")
    return out.read_bytes()


def input_signature(dxbc):
    """D3DGetInputSignatureBlob: a DXBC container with only the input signature (apps often keep just this part for input layouts)."""
    d3d = ctypes.WinDLL("d3dcompiler_47")
    blob = ctypes.c_void_p()
    if d3d.D3DGetInputSignatureBlob(dxbc, ctypes.c_size_t(len(dxbc)), ctypes.byref(blob)) < 0:
        raise SystemExit("D3DGetInputSignatureBlob failed")
    table = ctypes.cast(ctypes.cast(blob, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    method = lambda slot, result: ctypes.WINFUNCTYPE(result, ctypes.c_void_p)(table[slot])
    data = ctypes.string_at(method(3, ctypes.c_void_p)(blob), method(4, ctypes.c_size_t)(blob))
    method(2, ctypes.c_ulong)(blob)     # Release
    return data


def metal_shaders(out, dump):
    """fixture_shaders.h (bytecode arrays); each shader's DXBC also goes to dump for the offline shader pack."""
    arrays = {name: fxc(name.split("_")[-1] + "_5_0", entry, dump / (name + ".dxbc")) for name, entry in SHADERS.items()}
    # fxc 5.1 with minimum-precision inputs writes the newer signature chunk; the runtime has to accept both.
    for version, entry, tag in (("5_0", "BoundVS", b"ISGN"), ("5_1", "BoundMinVS", b"ISG1")):
        signature = input_signature(fxc("vs_" + version, entry, out / f"signature_{version}.bin"))
        offset = int.from_bytes(signature[32:36], "little")
        if signature[offset:offset + 4] != tag:
            raise SystemExit(f"the signature chunk of vs_{version} is not {tag.decode()}")
        arrays["signature_" + version] = signature
    (out / "fixture_shaders.h").write_text("".join(
        f"static const unsigned char fixture_{name}[]={{{','.join(map(str, data))}}};\n" for name, data in arrays.items()),
        encoding="ascii")


def ios_syntax(incs):
    w = devenv.win_to_wsl
    files = [f for d in ("os/win64", "graphics", "audio", "host/ios", "runtime/pcrecomp", "runtime/src")
             for pattern in ("*.c", "*.m") for f in sorted((ROOT / d).glob(pattern))]
    clang = ("$X2_ENV/llvm22/usr/lib/llvm-22/bin/clang -fsyntax-only -target arm64-apple-ios17.0 "
             "-isysroot $X2_ENV/sdks/source/iPhoneOS26.0.sdk -fobjc-arc -fdeclspec -DX2_PORTABLE_SEG -DX2_GUEST_MODULE='\"x\"' "
             "-w " + " ".join(f"-I'{w(d)}'" for d in [*incs, ROOT / "host/ios"]))
    r = devenv.run_wsl(None, script="printf '%s\\n' " + " ".join(f"'{w(f)}'" for f in files) +
                       f" | xargs -P 8 -I{{}} {clang} '{{}}'", capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise SystemExit(f"iOS syntax check failed:\n{r.stderr[-6000:]}")
    print(f"PASS: {len(files)} runtime files compile against the iOS SDK")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fixture", choices=sorted(p.parent.name for p in HERE.glob("*/fixture.c")), default="metal")
    ap.add_argument("--ios-syntax", action="store_true", help="check the runtime layers' sources against the iOS SDK")
    ap.add_argument("--ios-out", type=Path, help="package the lifted program as an unsigned IPA in this directory")
    ap.add_argument("--app-name", default="X2Fixture")
    ap.add_argument("--bundle-id", default="dev.x2ios.fixture")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="x2ios_fixture_") as scratch:
        out = Path(scratch)
        dump, native, aot = out / "dxbc", out / "native", out / "aot"
        for d in (dump, native, aot):
            d.mkdir()
        metal_shaders(out, dump)
        exe = out / "fixture.exe"
        with quiet():
            x2build.sh(["cl", "/nologo", "/utf-8", "/O2", "/Oi", "/GS-", "/Gs1000000", "/Zi", "/c", f"/I{out}",
                        HERE / a.fixture / "fixture.c"], cwd=out)
            x2build.sh(["link", "/nologo", "/NODEFAULTLIB", "/SUBSYSTEM:CONSOLE", "/DEBUG", "/INCREMENTAL:NO",
                        "/DYNAMICBASE:NO", "/BASE:0x140000000", "/ENTRY:fixture_entry", "fixture.obj", "kernel32.lib",
                        "user32.lib", "d3d11.lib", "dxgi.lib", "dxguid.lib", f"/OUT:{exe}"], cwd=out)
        r = subprocess.run([str(exe)], cwd=native, capture_output=True, timeout=60)
        if r.returncode or not r.stdout.startswith(b"PASS"):
            raise SystemExit(f"native failed: {r.returncode:#x}; {r.stdout!r}")
        print("native D3D11 WARP:", r.stdout.decode().strip(), flush=True)
        with quiet():
            x2build.catalog(aot, exe, exe.with_suffix(".pdb"))
            x2build.lift(aot, exe)
            srcs, incs = x2build.runtime_sources(aot / "gen", [ROOT / "host/console/x2_run.c"])
            x2build.host_build(aot, srcs, incs)
        print("PASS: lifted and linked on Windows; the GPU part needs Metal", flush=True)
        if a.ios_syntax:
            ios_syntax(incs)
        if a.ios_out:
            pack = shader_build.build(dump, out / "shaders")
            built = {json.loads(p.read_text(encoding="utf-8"))["interface"]["stage"]: 0 for p in (out / "shaders/shader_meta").glob("*.json")}
            count = len(list((out / "shaders/shader_meta").glob("*.json")))
            if count != len(SHADERS) or set(built) != {"vs", "ps"}:
                raise SystemExit(f"incomplete shader pack: {count} / {len(SHADERS)}")
            a.ios_out.mkdir(parents=True, exist_ok=True)
            srcs = [*srcs, ROOT / "host/ios/x2_console_entry.c", ROOT / "host/ios/x2_app.m"]
            x2build.ios_build(a.ios_out.resolve(), srcs, incs, a.app_name, a.bundle_id, archs=("arm64",),
                              defines=['X2_GUEST_MODULE="fixture.exe"', "X2_NO_MAIN"],
                              resources=[(pack, "shaders/x2_shaders.pack")])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
