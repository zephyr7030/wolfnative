"""Compresses a signed IPA again with deflate (replacing it in place).

  py tools/ipa_compress.py <signed ipa>...

The toolkit's Sign-IPA.ps1 packs without compression (Game A: a 244 MB package becomes 574 MB when signed), and over Wi-Fi
the upload is then often cut off midway (measured 2026-11-29, two ConnectionTerminatedError in a row).  Code signing checks only
the contents of the files in the package (_CodeSignature/CodeResources and the Mach-O signatures), not how the zip compresses them,
so compressing again does not affect the signature.  Entry order, permission bits and times stay as they are.
"""
import os
import sys
import zipfile
from pathlib import Path


def compress(path):
    src = Path(path)
    tmp = src.with_suffix(".tmp.ipa")
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
        for info in zin.infolist():
            out = zipfile.ZipInfo(info.filename, info.date_time)
            out.external_attr, out.create_system = info.external_attr, info.create_system
            out.compress_type = zipfile.ZIP_STORED if info.is_dir() else zipfile.ZIP_DEFLATED
            with zin.open(info) as f:
                zout.writestr(out, f.read())
    before, after = src.stat().st_size, tmp.stat().st_size
    os.replace(tmp, src)
    print(f"{src.name}: {before / 1e6:.1f} MB -> {after / 1e6:.1f} MB")


if __name__ == "__main__":
    for p in sys.argv[1:]:
        compress(p)
