"""Writes an app's settings list (x2/launcher.json) for the iOS shell.

Rows come from host/settings.tsv (generic), then from the game profile's [shell] table:
  [shell.defaults]  VARIABLE = "value"   replaces a row's tested default
  [[shell.setting]] variable, kind, values, default, section, label, note   adds a row of the game's own;
                    with file = "<id>" and keys = [...] its value is also written into a config file
  [[shell.file]]    id, path, encoding, root, header, template, set   a config file of the game's own
                    (XML elements one level under the root) the shell rewrites before the game starts
  [[shell.device]]  max_memory_gb, defaults = { VARIABLE = "value" }   tested defaults on devices with at
                    most that much memory (the smallest matching entry wins)
  [shell.env]       VARIABLE = "value"   fixed environment for the game (constants of this build that
                    generic code reads, not shown on the settings screen; x2_env.txt still wins)
The host reads the list in host/ios/x2_launcher.m.  Usage:
  py tools/shell_settings.py [--profile profiles/<game>/profile.toml] --out <launcher.json>
"""
import argparse
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KINDS = ("toggle", "choice", "range")
# Sections in this order on the settings screen; any other section follows, in table order.
SECTION_ORDER = ("Display", "Graphics", "Controls", "Performance")
ENCODINGS = ("utf-16le", "utf-8")
TOKEN = re.compile(r"[A-Za-z0-9_.:-]+")


def parse_row(variable, kind, values, default, section, label, note, where):
    if not re.fullmatch(r"X2_[A-Z0-9_]+", variable):
        raise SystemExit(f"{where}: variable {variable!r} is not X2_<NAME>")
    if kind not in KINDS:
        raise SystemExit(f"{where}: kind {kind!r} is not one of {KINDS}")
    row = {"env": variable, "kind": kind, "section": section, "label": label,
           "note": "" if note in ("", "-") else note, "default": str(default)}
    if kind == "toggle":
        on, _, off = values.partition("/")
        if not on or not off:
            raise SystemExit(f"{where}: toggle values must be <on>/<off>")
        row["on"], row["off"] = on, off
        ok = row["default"] in (on, off)
    elif kind == "choice":
        row["options"] = [list(o.split("=", 1)) for o in values.split(",")]
        if any(len(o) != 2 for o in row["options"]):
            raise SystemExit(f"{where}: choice values must be value=label,...")
        ok = row["default"] in (o[0] for o in row["options"])
    else:
        lo, hi, step = (float(x) for x in values.split(":"))
        row["min"], row["max"], row["step"] = lo, hi, step
        ok = lo <= float(row["default"]) <= hi
    if not ok:
        raise SystemExit(f"{where}: default {row['default']!r} is not one of the values")
    return row


def parse_file(f, where):
    """A config file the shell rewrites: <header>CRLF<root><k>v</k>CRLF ... </root>CRLF, the layout
    Windows games write.  template lists every element in file order (the file is made from it
    when missing); set holds values written every start, whatever the settings say."""
    out = {"id": f["id"], "path": f["path"], "encoding": f.get("encoding", "utf-8"),
           "root": f["root"], "header": f.get("header", ""),
           "template": [list(map(str, p)) for p in f["template"]],
           "set": {k: str(v) for k, v in f.get("set", {}).items()}}
    if out["encoding"] not in ENCODINGS:
        raise SystemExit(f"{where}: encoding must be one of {ENCODINGS}")
    if out["path"].startswith("/") or ".." in out["path"].split("/"):
        raise SystemExit(f"{where}: path must be relative to Documents")
    names = [p[0] for p in out["template"]]
    if any(len(p) != 2 for p in out["template"]) or len(set(names)) != len(names):
        raise SystemExit(f"{where}: template must be unique [name, value] pairs")
    for k, v in [*out["template"], *out["set"].items()]:
        if not TOKEN.fullmatch(k) or not TOKEN.fullmatch(v):
            raise SystemExit(f"{where}: {k}={v} is not a plain name and value")
    for k in out["set"]:
        if k not in names:
            raise SystemExit(f"{where}: set {k} is not in the template")
    return out


def bind_file(row, s, files, where):
    """A setting written into a file: its value goes to keys; with several keys the value is
    split on "x" and the keys take the parts in turn (1280x720 -> width, height)."""
    if "file" not in s:
        return
    f = files.get(s["file"])
    if not f:
        raise SystemExit(f"{where}: file {s['file']!r} is not a [[shell.file]] id")
    keys = list(s["keys"])
    names = {p[0] for p in f["template"]}
    if not keys or any(k not in names for k in keys) or any(k in f["set"] for k in keys):
        raise SystemExit(f"{where}: keys must be template elements not in set")
    if row["kind"] == "toggle":
        values = [row["on"], row["off"]]
    elif row["kind"] == "choice":
        values = [o[0] for o in row["options"]]
    else:
        raise SystemExit(f"{where}: a range setting cannot write a file")
    for v in values:
        parts = v.split("x") if len(keys) > 1 else [v]
        if len(keys) % len(parts) or not all(TOKEN.fullmatch(p) for p in parts):
            raise SystemExit(f"{where}: value {v!r} does not fit keys {keys}")
    row["file"], row["keys"] = f["id"], keys


def build(profile=None):
    rows = []
    for n, line in enumerate((ROOT / "host" / "settings.tsv").read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) != 7:
            raise SystemExit(f"host/settings.tsv:{n}: expected 7 tab-separated columns, got {len(cols)}")
        rows.append(parse_row(*cols, where=f"host/settings.tsv:{n}"))
    shell = tomllib.loads(Path(profile).read_text(encoding="utf-8")).get("shell", {}) if profile else {}
    files = {}
    for i, f in enumerate(shell.get("file", [])):
        f = parse_file(f, where=f"{profile} [[shell.file]] #{i + 1}")
        if f["id"] in files:
            raise SystemExit(f"{profile}: [[shell.file]] id {f['id']} is listed twice")
        files[f["id"]] = f
    for i, s in enumerate(shell.get("setting", [])):
        where = f"{profile} [[shell.setting]] #{i + 1}"
        row = parse_row(s["variable"], s["kind"], s["values"], s["default"], s["section"], s["label"],
                        s.get("note", ""), where=where)
        bind_file(row, s, files, where)
        rows.append(row)
    by_env = {r["env"]: r for r in rows}
    for env, value in shell.get("defaults", {}).items():
        if env not in by_env:
            raise SystemExit(f"{profile} [shell.defaults]: {env} is not a setting")
        r = dict(by_env[env], default=str(value))
        parse_row(r["env"], r["kind"], *_values(r), r["default"], r["section"], r["label"], r["note"],
                  where=f"{profile} [shell.defaults] {env}")
        by_env[env].update(default=str(value))
    if len(by_env) != len(rows):
        raise SystemExit("a variable is listed twice")
    devices = []
    for i, dev in enumerate(shell.get("device", [])):
        where = f"{profile} [[shell.device]] #{i + 1}"
        gb = float(dev["max_memory_gb"])
        for env, value in dev["defaults"].items():
            if env not in by_env:
                raise SystemExit(f"{where}: {env} is not a setting")
            r = by_env[env]
            parse_row(r["env"], r["kind"], *_values(r), str(value), r["section"], r["label"], r["note"], where=where)
        devices.append({"max_memory_gb": gb, "defaults": {k: str(v) for k, v in dev["defaults"].items()}})
    devices.sort(key=lambda d: d["max_memory_gb"])
    env = {}
    for k, v in shell.get("env", {}).items():
        if not re.fullmatch(r"X2_[A-Z0-9_]+", k) or k in by_env:
            raise SystemExit(f"{profile} [shell.env]: {k} is not X2_<NAME> or is also a setting")
        env[k] = str(v)
    order = {s: i for i, s in enumerate(SECTION_ORDER)}
    rows.sort(key=lambda r: order.get(r["section"], len(order)))   # stable: table order within a section
    return {"schema": 1, "settings": rows, "files": list(files.values()), "device_defaults": devices, "env": env}


def _values(r):
    if r["kind"] == "toggle":
        return (f"{r['on']}/{r['off']}",)
    if r["kind"] == "choice":
        return (",".join("=".join(o) for o in r["options"]),)
    return (f"{r['min']}:{r['max']}:{r['step']}",)


def write(out, profile=None):
    data = build(profile)
    Path(out).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return Path(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    print(write(a.out, a.profile))
