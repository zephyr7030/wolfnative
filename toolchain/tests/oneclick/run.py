"""The whole route on this computer with a program of our own: check -> profile -> build -> IPA, and the data package.

  python tests/oneclick/run.py <mingw gcc> [--runtime <dir>]          run it in a scratch copy of the toolchain: it writes a profile
"""
import argparse
import json
import plistlib
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def tool(name, *args):
    r = subprocess.run([sys.executable, "-B", str(ROOT / "tools" / name), *map(str, args)], capture_output=True, text=True, encoding="utf-8")
    print(r.stdout[-3000:], r.stderr[-3000:], flush=True)
    if r.returncode:
        raise SystemExit(f"{name} {args[:2]} failed: {r.returncode}")
    return r.stdout


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gcc")
    ap.add_argument("--runtime", type=Path, default=ROOT.parent / "runtime")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        game = Path(tmp) / "测试 游戏"
        (game / "data" / "关卡").mkdir(parents=True)
        (game / "data" / "关卡" / "1.bin").write_bytes(bytes(range(256)) * 4096)
        subprocess.run([a.gcc, "-O2", "-shared", str(HERE / "helper.c"), "-o", str(game / "helper.dll")], check=True)
        subprocess.run([a.gcc, "-O2", str(HERE / "game.c"), str(game / "helper.dll"), "-ld3d11", "-ldxguid", "-luser32",
                        "-o", str(game / "One Click.exe")], check=True)
        found = json.loads(tool("new_profile.py", game / "One Click.exe"))
        assert found["ok"] and found["id"] == "one-click", found
        assert json.loads(tool("program.py", "-", "check", "--runtime", a.runtime)) == {"missing": []}
        tool("program.py", "one-click", "all", "--runtime", a.runtime)
        tool("program.py", "one-click", "pack", "--runtime", a.runtime)
    out = ROOT / "build" / "one-click"
    ipa, = out.glob("*.ipa")
    with zipfile.ZipFile(ipa) as z:
        app = next(n for n in z.namelist() if n.endswith(".app/Info.plist")).rsplit("/", 1)[0]
        info = plistlib.loads(z.read(f"{app}/Info.plist"))
        code = z.read(f"{app}/{info['CFBundleExecutable']}")
        assert code[:8] == bytes.fromhex("cffaedfe0c000001"), "not an arm64 Mach-O"
        assert json.loads(z.read(f"{app}/x2/data.json"))["names"] == ["data"]
        assert z.getinfo(f"{app}/shaders/x2_shaders.pack").file_size > 0
    pack, = out.glob("*-data.zip")
    assert zipfile.ZipFile(pack).namelist() == ["data/关卡/1.bin"]
    print(f"passed: {ipa.name} {ipa.stat().st_size} bytes")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
