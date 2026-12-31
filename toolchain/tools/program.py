"""Build steps for any program that has a profiles/<id>/profile.toml: catalog, lift, dump, shaders, ios.

A profile is data only.  Whatever a profile directory may contain, nothing in it is executed here, so a profile somebody else
wrote can be used without trusting its author.  Beside profile.toml these data files are read when present:
  tested_functions.txt, call_targets.txt   fixes to generated code (misaligned_sites.py, call_targets.py)
  functions.order                          order of the functions in the executable
  pipelines.txt                            render pipelines to prepare at startup

  py tools/program.py <id> [catalog|lift|dump|shaders|ios|pack|import|all] [--dir <program directory>]
tools/new_profile.py writes a profile for a program.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import call_targets  # noqa: E402
import host_native  # noqa: E402
import ios_import  # noqa: E402
import misaligned_sites  # noqa: E402
import shader_build  # noqa: E402
import x2build  # noqa: E402

FILE_NAME = re.compile(r'[^\\/:*?"<>|\x00-\x1f]+')
STAGES = ("catalog", "lift", "dump", "shaders", "ios")
MEMORY_MODELS = {"ordered": [], "tso": ["X2_MEMORY_TSO"], "relaxed": ["X2_MEMORY_RELAXED"]}


def load_profile(directory):
    """profile.toml with the fields that become paths, symbols or property list values checked."""
    path = Path(directory) / "profile.toml"
    profile = tomllib.loads(path.read_text(encoding="utf-8"))
    for name in [profile.get("main_module"), *profile.get("aot_modules", [])]:
        if not isinstance(name, str) or not FILE_NAME.fullmatch(name) or name in (".", ".."):
            raise SystemExit(f"{path}：模块名无效：{name!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", profile.get("bundle_id", "")):
        raise SystemExit(f"{path}：缺少有效的 bundle_id")
    if profile.get("memory_model", "ordered") not in MEMORY_MODELS:
        raise SystemExit(f"{path}：memory_model 应为 {'、'.join(MEMORY_MODELS)}")
    for pattern in profile.get("import", {}).get("include", []) + profile.get("import", {}).get("exclude", []):
        if ".." in re.split(r"[\\/]", pattern) or re.match(r"[\\/]|\w:", pattern):
            raise SystemExit(f"{path}：导入规则只能指向程序目录之内：{pattern}")
    return profile


class Program:
    def __init__(self, name, directory=None, dxbc=None):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
            raise SystemExit(f"配置名无效：{name}")
        self.here = ROOT / "profiles" / name
        self.profile = load_profile(self.here)
        self.dir = Path(directory or self.profile.get("rom_dir") or ".")
        self.main = self.profile["main_module"]
        self.dxbc = Path(dxbc) if dxbc else None
        self.out = ROOT / "build" / name
        self.app = self.profile.get("app_name") or "X2" + re.sub(r"[^A-Za-z0-9]", "", name.title())
        if not re.fullmatch(r"[A-Za-z0-9]+", self.app):
            raise SystemExit(f"app_name 只能包含字母和数字：{self.app}")

    def path(self, module):
        """A module's file, checked against the build the profile was made for."""
        p = self.dir / module
        if not p.is_file():
            raise SystemExit(f"找不到 {p}")
        want = next((b.get("sha256", "") for b in self.profile.get("build", []) if b.get("module") == module), "")
        if want and hashlib.sha256(p.read_bytes()).hexdigest() != want.lower():
            raise SystemExit(f"{module} 与配置记录的版本不同，请重新选择程序")
        return p

    def modules(self):
        """The extra modules with their images laid out so that no two overlap: {name: input file}."""
        self.out.mkdir(parents=True, exist_ok=True)
        return x2build.place_modules(self.out, self.path(self.main), [self.path(m) for m in self.profile.get("aot_modules", [])])

    def lifted(self, out, exe):
        try:
            x2build.verify_lift(out, exe)
            return True
        except (OSError, ValueError, KeyError):
            return False

    def catalog(self):
        self.out.mkdir(parents=True, exist_ok=True)
        exe = self.path(self.main)
        if self.lifted(self.out, exe):
            print("[catalog] already done")
        else:
            x2build.catalog(self.out, exe)

    def lift(self, split=600):
        os.environ["X2_LIFT_UNOPTIMIZED"] = ",".join(self.profile.get("unoptimized", []))
        exe = self.path(self.main)
        if self.lifted(self.out, exe):
            print("[lift] already done")
        else:
            x2build.lift(self.out, exe, split=split)
        for name, module in self.modules().items():
            d = self.out / "modules" / name
            if not self.lifted(d, module):
                d.mkdir(parents=True, exist_ok=True)
                x2build.catalog(d, module)
                x2build.lift(d, module, split=split)

    def sources(self, extra=()):
        """(sources, include directories, number of extra modules) of the lifted program and the runtime."""
        x2build.verify_lift(self.out, self.path(self.main))
        tested = self.here / "tested_functions.txt"
        misaligned_sites.apply_list(tested, [self.out / "gen"])
        call_targets.apply_list(self.here / "call_targets.txt", [self.out / "gen"])
        srcs, incs = x2build.runtime_sources(self.out / "gen", list(extra))
        tags = []
        for i, (name, module) in enumerate(self.modules().items()):
            gen, tag = self.out / "modules" / name / "gen", f"dependency{i + 1}"
            x2build.verify_lift(gen.parent, module)
            misaligned_sites.apply_list(tested, [gen])
            srcs += x2build.ios_module_sources(self.out, name, tag, gen)
            incs.append(gen)
            tags.append(tag)
        if tags:
            srcs.append(x2build.module_manifest(self.out, tags))
        return srcs, incs, len(tags)

    def dump(self):
        """Export the program's shaders by running it here without a GPU; a finished export is kept.  Where the program cannot
        run (not Windows), only those stored in its modules are found."""
        done, dump = self.out / "shader_dump.done", self.out / "shader_dump"
        if self.dxbc:
            print(f"[dump] using {self.dxbc}")
            return
        if done.exists() and any(dump.glob("*.dxbc")):
            print("[dump] already exported")
            return
        modules = [self.path(m) for m in (self.main, *self.profile.get("aot_modules", []))]
        if os.name == "nt":
            srcs, incs, count = self.sources()
            host_native.export_shaders(self.out, srcs, incs, self.main, self.dir.resolve(), dump, count, modules)
        else:
            dump.mkdir(parents=True, exist_ok=True)
            found = host_native.embedded_shaders(modules, dump)
            print(f"[dump] {found} shaders, stored in the program", flush=True)
            if not found:
                raise SystemExit("程序文件中没有内嵌着色器；请在 Windows 版中导出，再于“高级”中指定着色器目录")
        done.touch()

    def shaders(self):
        dump = self.dxbc or self.out / "shader_dump"
        if not any(dump.glob("*.dxbc")):
            raise SystemExit("没有可转换的着色器")
        shader_build.build(dump, self.out)

    def pipelines(self, pack):
        """The recorded pipelines, with every pairing of mesh and pixel shader added when mesh shaders were made."""
        recorded, mesh = self.here / "pipelines.txt", self.out / "shader_mesh"
        if not recorded.exists() or not mesh.exists():
            return recorded
        full, tool = self.out / "x2_pipelines.txt", ROOT / "tools" / "pipeline_list.py"
        if not full.exists() or full.stat().st_mtime < max(p.stat().st_mtime for p in (recorded, pack, tool)):
            full.unlink(missing_ok=True)
            if subprocess.run([sys.executable, str(tool), str(full), str(recorded), "--pack", str(pack), "--mesh", str(mesh),
                               "--dir", str(self.out / "shader_final"), "--keys", str(self.out / "shader_keys.tsv"),
                               "--meta", str(self.out / "shader_meta")]).returncode:
                raise SystemExit("无法生成渲染管线清单")
        return full

    def ios(self, optimize_aot=True, memory_model=None):
        host = ROOT / "host"
        srcs, incs, count = self.sources([host / "console/x2_run.c", host / "ios/x2_console_entry.c", host / "ios/x2_app.m"])
        model = memory_model or self.profile.get("memory_model", "ordered")
        plain = bool(self.profile.get("fp_plain", False)) and model != "relaxed"      # x2_lifted.h, X2_FP_PLAIN
        resources, pack = [], self.out / "x2_shaders.pack"
        if pack.exists():
            resources.append((pack, "shaders/x2_shaders.pack"))
            pipelines = self.pipelines(pack)
            if pipelines.exists():
                resources.append((pipelines, "shaders/x2_pipelines.txt"))
        names = sorted({rel.split("/")[0] for _, rel in self.data_files()})
        if names:           # what the start screen looks for (host/ios/x2_data.m)
            data = self.out / "data.json"
            data.write_text(json.dumps({"program": self.main, "names": names, "exclude": self.profile.get("import", {}).get("exclude", [])},
                                       ensure_ascii=False), encoding="utf-8")
            resources.append((data, "x2/data.json"))
        order = self.here / "functions.order"
        return x2build.ios_build(
            self.out, srcs, incs, self.app, self.profile["bundle_id"], archs=("arm64",),
            defines=[f'X2_GUEST_MODULE="{self.main}"', "X2_NO_MAIN", *MEMORY_MODELS[model], *(["X2_FP_PLAIN"] if plain else []),
                     "X2_PERMISSIVE_DEFAULT",      # an import nobody wrote returns 0 and is logged, instead of ending the program
                     f"X2_EXTRA_MODULES={count}"],
            resources=resources, optimize_aot=optimize_aot, obj_tag=("" if model == "ordered" else model) + ("-fp" if plain else ""),
            profile=self.here / "profile.toml", order_file=order if order.exists() else None)

    def data_files(self):
        """(file, path below the program's directory) of its data, by the profile's [import] rules."""
        rules = self.profile.get("import", {})
        return ios_import.selected(self.dir, rules.get("include", []), rules.get("exclude", []))

    def pack(self):
        """The program's data as one zip for the app's folder, not compressed: game data hardly shrinks."""
        files = self.data_files()
        if not files:
            raise SystemExit("程序目录里没有可导出的数据")
        self.out.mkdir(parents=True, exist_ok=True)
        total = sum(f.stat().st_size for f, _ in files)
        pack, part = self.out / f"{self.app}-data.zip", self.out / f"{self.app}-data.zip.part"
        pack.unlink(missing_ok=True)
        if shutil.disk_usage(self.out).free < total + (1 << 30):
            raise SystemExit(f"磁盘空间不足：资源包需要 {total / 1e9:.1f} GB")
        done, said = 0, 0.0
        try:
            with zipfile.ZipFile(part, "w", zipfile.ZIP_STORED, strict_timestamps=False) as z:
                for f, rel in files:
                    with open(f, "rb") as src, z.open(zipfile.ZipInfo.from_file(f, rel, strict_timestamps=False), "w", force_zip64=True) as dst:
                        while block := src.read(4 << 20):
                            dst.write(block)
                            done += len(block)
                            if time.monotonic() - said >= 1:
                                said = time.monotonic()
                                print(f"[pack] {done * 100 / max(total, 1):.0f}%  {done / 1e9:.2f}/{total / 1e9:.2f} GB", flush=True)
            part.replace(pack)
        finally:
            part.unlink(missing_ok=True)
        print(f"[pack] {pack.name}  {len(files)} 个文件，{total / 1e9:.2f} GB", flush=True)

    def import_data(self):
        """Copy the program's data to the device (tools/ios_import.py)."""
        rules = self.profile.get("import", {})
        try:
            ios_import.run(self.profile["bundle_id"], self.dir, rules.get("include", []), exclude=rules.get("exclude", []))
        except ios_import.DeviceError as e:
            raise SystemExit(str(e)) from None


class Tools:
    """The programs a build uses: runtime/ of the builder, else what this computer has (development)."""

    def __init__(self, runtime, metal=None):
        exe = ".exe" if os.name == "nt" else ""
        self.runtime, self.suffix, self.metal = Path(runtime), exe, metal
        llvm = self.runtime / "llvm" / "bin"
        self.llvm = llvm if llvm.is_dir() else x2build.LLVM
        self.clang, self.lld = self.llvm / f"clang{exe}", self.llvm / f"ld64.lld{exe}"
        self.vkd3d, self.x2_msl = (self.runtime / "bin" / f"{n}{exe}" for n in ("vkd3d-compiler", "x2_msl"))

    def missing(self):
        import ios_native
        out = [p.name for p in (self.clang, self.lld, self.vkd3d, self.x2_msl) if not p.is_file()]
        if not ios_native.prebuilt_info(self.runtime / "ios"):
            out.append("iOS 运行时")
        if os.name == "nt" and not host_native.available(self.runtime / "host"):
            out.append("Windows 宿主")
        return out

    def use(self):
        import ios_native
        import shader_native
        x2build.LLVM = self.llvm
        host_native.configure(self.clang, self.lld, self.runtime / "host")
        ios_native.configure(self.clang, None, self.runtime / "ios")
        x2build.ios_build = ios_native.build
        shader_native.configure(self.vkd3d, self.x2_msl, self.metal, self.suffix)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("id", help='a profile, or "-" for check')
    ap.add_argument("stage", nargs="?", default="all", choices=[*STAGES, "pack", "import", "all", "check"])
    ap.add_argument("--dir", help="the program's directory, when it is not the profile's")
    ap.add_argument("--dxbc", help="a directory with the program's shaders, instead of exporting them")
    ap.add_argument("--runtime", type=Path, default=ROOT.parent / "runtime", help="holds ios/, host/, bin/ and llvm/")
    ap.add_argument("--metal", help="bin directory of Apple's Metal tools")
    ap.add_argument("--memory-model", choices=list(MEMORY_MODELS))
    a = ap.parse_args()
    tools = Tools(a.runtime, a.metal)
    if a.stage == "check":
        print(json.dumps({"missing": tools.missing()}, ensure_ascii=False))
        return
    tools.use()
    program = Program(a.id, a.dir, a.dxbc)
    for stage in STAGES if a.stage == "all" else (a.stage,):
        if stage == "ios":
            program.ios(memory_model=a.memory_model)
        else:
            getattr(program, {"import": "import_data"}.get(stage, stage))()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    main()
