"""Check whether a Windows program can be converted, and write its profile (data only, see tools/program.py).

  py tools/new_profile.py <program.exe> [--check]

Prints one JSON object: {"ok", "id", "name", "exe", "dir", "checks": [{"id", "label", "status", "detail"}]}; status is ok, warn or error.
With an error nothing is written.  A program whose code is encrypted or packed is refused: there is no option to go on.
The protection test looks for traces (section names, entropy, entry point, import count), so it can miss a scheme or suspect a
plain program.
"""
import argparse
import collections
import hashlib
import json
import math
import re
import sys
from pathlib import Path

import pefile

ROOT = Path(__file__).resolve().parents[1]
DIRECTORIES = ("IMPORT", "DELAY_IMPORT", "DEBUG")
# Section names that packers and protectors leave behind
PROTECTOR_SECTIONS = re.compile(rb"\.bind|\.?vmp\d|\.themida|\.winlice|\.enigma\d?|upx\d|\.aspack|\.adata|\.petite|\.mpress\d|\.arch|\.svmp\d?|\.boot", re.I)
SKIP_DATA = ["*.exe", "*.dll", "*.pdb", "*.lib", "*.log", "*.dmp", "_CommonRedist", "_Redist", "Redist", "redist"]


def entropy(data):
    n = len(data)
    return -sum(v / n * math.log2(v / n) for v in collections.Counter(data).values()) if n else 0.0


def provided():
    """{dll: names of the functions the runtime implements}; "*" stands for all."""
    table = collections.defaultdict(set)
    for d in ("os", "graphics", "audio"):
        for f in (ROOT / d).rglob("*.c"):
            text = f.read_text(encoding="utf-8", errors="replace")
            for dll, name in re.findall(r'\{\s*"([\w.-]+\.(?:dll|drv))"\s*,\s*"([^"]+)"', text):
                table[dll.lower()].add(name)
            for name in re.findall(r'\bZERO\("(\w+)"\)', text):
                table["steam_api64.dll"].add(name)
    return table


class Module:
    def __init__(self, path):
        self.path = Path(path)
        self.data = self.path.read_bytes()
        self.pe = pefile.PE(data=self.data, fast_load=True)
        self.pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY[f"IMAGE_DIRECTORY_ENTRY_{d}"] for d in DIRECTORIES])
        self.imports = collections.defaultdict(list)
        for kind in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT"):
            for e in getattr(self.pe, kind, []):
                self.imports[e.dll.decode(errors="replace").lower()] += [
                    i.name.decode(errors="replace") if i.name else f"#{i.ordinal}" for i in e.imports]

    def directory(self, index):
        d = self.pe.OPTIONAL_HEADER.DATA_DIRECTORY
        return (d[index].VirtualAddress, d[index].Size) if index < len(d) else (0, 0)

    def protection(self):
        """Traces of encrypted or packed code, as text for the user."""
        found, entry = [], self.pe.OPTIONAL_HEADER.AddressOfEntryPoint
        code = [s for s in self.pe.sections if s.Characteristics & 0x20000000]
        for s in self.pe.sections:
            name = s.Name.rstrip(b"\0")
            if PROTECTOR_SECTIONS.fullmatch(name):
                found.append(f"含保护壳节 {name.decode(errors='replace')}")
        for s in code:
            if s.SizeOfRawData >= 4096 and entropy(self.data[s.PointerToRawData:s.PointerToRawData + min(s.SizeOfRawData, 1 << 24)]) > 7.2:
                found.append(f"代码节 {s.Name.rstrip(bytes(1)).decode(errors='replace')} 疑似加密")
            if s.Characteristics & 0x80000000:
                found.append(f"代码节 {s.Name.rstrip(bytes(1)).decode(errors='replace')} 可写")
        if entry and not any(s.VirtualAddress <= entry < s.VirtualAddress + max(s.Misc_VirtualSize, s.SizeOfRawData) for s in code):
            found.append("入口不在代码节内")
        if self.path.suffix.lower() == ".exe" and sum(map(len, self.imports.values())) < 3:
            found.append("导入表过小")
        return found

    def signature(self):
        """True: signed and unchanged, False: changed after signing, None: not signed."""
        at, size = self.directory(4)
        if not at or not size or at + size > len(self.data):
            return None
        opt = self.pe.OPTIONAL_HEADER.get_file_offset()
        checksum, entry = opt + 64, opt + 112 + 4 * 8
        certificate = self.data[at:at + size]
        for algorithm in ("sha256", "sha1"):
            h = hashlib.new(algorithm)
            for part in (self.data[:checksum], self.data[checksum + 4:entry], self.data[entry + 8:at], self.data[at + size:]):
                h.update(part)
            if h.digest() in certificate:
                return True
        return False

    def build(self):
        row = {"module": self.path.name}
        for d in getattr(self.pe, "DIRECTORY_ENTRY_DEBUG", []):
            if d.entry is not None and hasattr(d.entry, "Signature_String"):
                row.update(pdb_guid=d.entry.Signature_String[:32].upper(), pdb_age=d.entry.Age)
        row.update(timestamp=self.pe.FILE_HEADER.TimeDateStamp, size=len(self.data), sha256=hashlib.sha256(self.data).hexdigest())
        return row


def check(exe):
    """(checks, extra modules that come with the program)"""
    checks = []

    def add(key, label, status, detail=""):
        checks.append({"id": key, "label": label, "status": status, "detail": detail})

    try:
        main = Module(exe)
    except (pefile.PEFormatError, OSError) as e:
        add("format", "程序格式", "error", f"无法读取：{e}")
        return checks, None, []
    if main.pe.FILE_HEADER.Machine != 0x8664:
        add("format", "程序格式", "error", "不是 64 位程序")
        return checks, main, []
    add("format", "程序格式", "ok", "64 位 Windows 程序")

    here, table = main.path.parent, provided()
    managed = main.directory(14)[0] or any(here.glob("MonoBleedingEdge")) or any(here.glob("*_Data/Managed"))
    if managed:
        add("runtime", "运行方式", "error", "使用 .NET 或 Mono，依赖运行时生成代码")

    # DLLs that come with the program and that the runtime does not replace are converted with it
    local = {p.name.lower(): p for p in here.iterdir() if p.suffix.lower() == ".dll"}
    modules, queue, seen, missing = [], [main], set(), set()
    while queue:
        m = queue.pop(0)
        for dll, names in m.imports.items():
            if dll in table:
                if "*" not in table[dll]:
                    missing |= {f"{dll}!{n}" for n in names if n not in table[dll]}
            elif dll in local:
                if dll not in seen:
                    seen.add(dll)
                    extra = Module(local[dll])
                    if extra.pe.FILE_HEADER.Machine == 0x8664:
                        modules.append(extra)
                        queue.append(extra)
            else:
                missing |= {f"{dll}!{n}" for n in names}

    traces = [f"{m.path.name}：{'、'.join(p)}" for m in (main, *modules) if (p := m.protection())]
    if traces:
        add("protection", "代码保护", "error", "代码已加密或加壳，不支持（" + "；".join(traces) + "）")
    else:
        add("protection", "代码保护", "ok", "未发现加密或加壳")
    changed = [m.path.name for m in (main, *modules) if m.signature() is False]
    if changed:
        add("signature", "文件完整性", "warn", f"{'、'.join(changed)} 与其数字签名不符，请使用未改动的原版")

    def uses(api):
        return any(f"{api}.dll" in m.imports or re.search(re.escape(api).encode() + rb"\.dll", m.data, re.I)
                   or f"{api}.dll".encode("utf-16-le") in m.data for m in (main, *modules))

    if uses("d3d11"):
        add("graphics", "图形接口", "ok", "Direct3D 11")
    elif other := [label for api, label in (("d3d12", "Direct3D 12"), ("vulkan-1", "Vulkan"), ("d3d10", "Direct3D 10"), ("d3d9", "Direct3D 9"),
                                            ("opengl32", "OpenGL")) if uses(api)]:
        add("graphics", "图形接口", "error", f"仅支持 Direct3D 11，此程序使用 {'、'.join(other)}")
    else:
        add("graphics", "图形接口", "error", "未找到 Direct3D 11")
    if "steam_api64.dll" in main.imports:
        add("steam", "Steam", "warn", "设备上没有 Steam，必须依赖它的程序无法运行")
    if missing:
        names = sorted(missing)
        add("imports", "系统接口", "warn", f"{len(names)} 个尚未实现，可能影响运行：{'、'.join(names[:6])}{' 等' if len(names) > 6 else ''}")
    return checks, main, modules


def profile_text(name, main, modules):
    q = lambda v: json.dumps(v, ensure_ascii=False)
    title = re.sub(r"\s+", " ", main.path.stem)
    lines = ["# 由 tools/new_profile.py 生成；仅含数据，不含可执行内容", f"name = {q(title)}", 'guest = "win64"',
             f"rom_dir = {q(main.path.parent.resolve().as_posix())}", f"main_module = {q(main.path.name)}",
             f"modules = {q([main.path.name, *(m.path.name for m in modules)])}", f"aot_modules = {q([m.path.name for m in modules])}",
             f'bundle_id = "dev.x2ios.{name}"', 'memory_model = "tso"', "",
             "[import]", 'include = ["*"]', f"exclude = {q(SKIP_DATA)}"]
    for m in (main, *modules):
        lines += ["", "[[build]]", *(f"{k} = {q(v)}" for k, v in m.build().items())]
    return "\n".join(lines) + "\n"


def profile_id(main):
    """A directory name from the program's name; another program with that name gets a number."""
    base = re.sub(r"[^a-z0-9]+", "-", main.path.stem.lower()).strip("-") or "program"
    for i in range(1, 1000):
        name = base if i == 1 else f"{base}-{i}"
        path = ROOT / "profiles" / name / "profile.toml"
        if not path.exists() or f'"{hashlib.sha256(main.data).hexdigest()}"' in path.read_text(encoding="utf-8"):
            return name, path
    raise SystemExit("无法为配置命名")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("exe", type=Path)
    ap.add_argument("--check", action="store_true", help="only check, write nothing")
    a = ap.parse_args()
    checks, program, modules = check(a.exe)
    result = {"ok": all(c["status"] != "error" for c in checks), "id": "", "name": a.exe.stem,
              "exe": str(a.exe.resolve()), "dir": str(a.exe.resolve().parent), "checks": checks}
    if result["ok"] and not a.check:
        result["id"], path = profile_id(program)
        if path.exists():       # keep what was edited since; only the location follows the program
            text = path.read_text(encoding="utf-8")
            line = f"rom_dir = {json.dumps(program.path.parent.resolve().as_posix(), ensure_ascii=False)}"
            path.write_text(re.sub(r"(?m)^rom_dir = .*$", lambda _: line, text, count=1), encoding="utf-8", newline="\n")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(profile_text(result["id"], program, modules), encoding="utf-8", newline="\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
