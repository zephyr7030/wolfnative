"""Tests host/ios/x2_unpack.c on this computer against archives made by Python, 7-Zip (deflate64) and by hand.

  py tests/tools/unpack/run.py <clang> [7z]
"""
import os
import random
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OK, INCOMPLETE, DAMAGED, ENCRYPTED, METHOD, FOREIGN = range(6)


def main():
    clang, seven = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None
    failed = []
    with tempfile.TemporaryDirectory(prefix="x2-unpack-") as tmp:
        tmp = Path(tmp)
        exe = tmp / "unpack.exe"
        subprocess.run([clang, "-O2", "-Wall", "-Wextra", "-D_CRT_SECURE_NO_WARNINGS", "-D_CRT_NONSTDC_NO_WARNINGS",
                        str(HERE / "main.c"), str(HERE / "../../../host/ios/x2_unpack.c"), "-o", str(exe)], check=True)
        rng = random.Random(1)
        words = [rng.randbytes(rng.randint(2, 40)) for _ in range(500)]
        text = b"".join(rng.choice(words) for _ in range(150000))
        noise = rng.randbytes(700001)
        files = {"data/a.txt": b"hello", "data/empty.bin": b"", "data/deep/er/text.bin": text, "data/noise.bin": noise,
                 "data/zeros.bin": bytes(3000000), "data/far.bin": noise[:60000] + noise[:60000] + text[:100000], "settings.ini": b"x=1"}
        other = {"Game.exe": b"MZ", "redist/x.txt": b"no", "data/lib.dll": b"no"}
        n = 0

        def check(label, archive, want, expect=None, names="data,settings.ini", program="Game.exe", dest=None):
            nonlocal n
            n += 1
            dest = dest or tmp / f"out{n}"
            dest.mkdir(exist_ok=True)
            got = subprocess.run([str(exe), str(archive), str(dest), program, names, "*.exe,*.dll,redist"]).returncode
            found = {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
            good = got == want and (expect is None or found == expect)
            print("ok  " if good else "FAIL", label, "" if good else f"(returned {got}, {sorted(found)})")
            if not good:
                failed.append(label)

        def make(name, prefix="", method=zipfile.ZIP_DEFLATED, level=6, content=None):
            p = tmp / name
            with zipfile.ZipFile(p, "w", method, compresslevel=level) as z:
                for k, v in (content or {**files, **other}).items():
                    z.writestr(prefix + k, v)
            return p

        plain = make("plain.zip")
        check("deflate", plain, OK, files)
        for level in (1, 9):
            check(f"deflate, level {level}", make(f"l{level}.zip", level=level), OK, files)
        check("stored", make("stored.zip", method=zipfile.ZIP_STORED), OK, files)
        check("inside two folders", make("folder.zip", "My Game/sub/"), OK, files)
        check("one folder of data without the program", make("part.zip", content={"data/a.txt": b"hello"}), OK, {"data/a.txt": b"hello"})
        check("names in another case", make("case.zip", content={"X/DATA/a.txt": b"1"}), OK, {"DATA/a.txt": b"1"})
        check("other content", make("foreign.zip", content={"photo.jpg": b"1"}), FOREIGN, {})
        z64 = tmp / "z64.zip"
        with zipfile.ZipFile(z64, "w", zipfile.ZIP_DEFLATED) as z:
            for k, v in files.items():
                with z.open(k, "w", force_zip64=True) as f:
                    f.write(v)
        check("zip64 sizes", z64, OK, files)
        many = {f"data/{i}": b"%d" % i for i in range(66000)}
        p = make("many.zip", content=many, method=zipfile.ZIP_STORED)
        out = tmp / "many"
        out.mkdir()
        r = subprocess.run([str(exe), str(p), str(out), "", "data", ""]).returncode
        good = r == OK and len(os.listdir(out / "data")) == 66000 and (out / "data/65999").read_bytes() == b"65999"
        print("ok  " if good else "FAIL", "zip64 directory, 66000 files")
        if not good:
            failed.append("many")
        check("path out of the folder is left out", make("evil.zip", content={"data/a": b"1", "../evil": b"2", "data/../../evil": b"2", "C:/evil": b"2"}), OK, {"data/a": b"1"})
        if (tmp / "evil").exists():
            failed.append("evil written")
        raw = plain.read_bytes()
        (tmp / "cut.zip").write_bytes(raw[: len(raw) // 2])
        check("cut off", tmp / "cut.zip", INCOMPLETE, {})
        bad = bytearray(raw)
        at = raw.index(b"data/deep/er/text.bin") + 5000
        bad[at] ^= 0x55
        (tmp / "bad.zip").write_bytes(bad)
        check("damaged content", tmp / "bad.zip", DAMAGED)
        assert not any(p.name == "text.bin" for p in tmp.glob(f"out{n}/**/*"))
        check("the same folder again with a good archive", plain, OK, files, dest=tmp / f"out{n}")
        check("bzip2", make("bz.zip", method=zipfile.ZIP_BZIP2), METHOD, {})
        locked = bytearray(make("locked.zip", content={"data/a": b"1"}).read_bytes())
        c = locked.index(b"PK\1\2")
        struct.pack_into("<H", locked, c + 8, 1)
        (tmp / "locked.zip").write_bytes(locked)
        check("encrypted", tmp / "locked.zip", ENCRYPTED, {})
        for i in range(300):            # damaged anywhere: an error or the right result, never a crash
            b = bytearray(raw)
            for _ in range(rng.randint(1, 4)):
                b[rng.randrange(len(b)) if i % 2 else rng.randrange(len(b) - 900, len(b))] = rng.randrange(256)
            (tmp / "fuzz.zip").write_bytes(b)
            out = tmp / "fuzz"
            out.mkdir(exist_ok=True)
            r = subprocess.run([str(exe), str(tmp / "fuzz.zip"), str(out), "Game.exe", "data", "*.exe"]).returncode
            if not 0 <= r <= 8:
                failed.append(f"fuzz {i}: {r:#x}")
        print("fuzz done")
        if seven:
            src = tmp / "src"
            for k, v in {**files, **other}.items():
                (src / k).parent.mkdir(parents=True, exist_ok=True)
                (src / k).write_bytes(v)
            for level in (1, 9):
                p = tmp / f"d64-{level}.zip"
                subprocess.run([seven, "a", "-tzip", "-mm=Deflate64", f"-mx={level}", str(p), "."], cwd=src, check=True, stdout=subprocess.DEVNULL)
                assert any(i.compress_type == 9 for i in zipfile.ZipFile(p).infolist())
                check(f"deflate64, level {level}", p, OK, files)
    print("failed:", failed) if failed else print("all passed")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
