"""Merge lists of render pipelines (Documents/x2_pipelines.txt, written by
graphics/x2_metal.m) into the list a profile ships.

  python tools/pipeline_list.py profiles/<game>/pipelines.txt <list or bench dir>...

Lines keep their order (first seen first), so what a game needs early is also
prepared early.  A line whose shader is not in --pack is dropped.

--mesh DIR (with --dir, --keys and --meta, as given to shader_pack.py) also adds the
mesh pipelines no run has met yet: every pixel shader whose inputs are exactly
the outputs of a mesh function, with that function and with each render state
(formats, blending) seen in the lists for a pixel shader that writes the same
targets, the most frequent state first.
"""
import argparse
import json
import re
import struct
from pathlib import Path


def pack_keys(path):
    with open(path, "rb") as f:
        magic, version, count = struct.unpack("<4sII", f.read(12))
        if magic != b"X2SP" or version != 1:
            raise SystemExit(f"{path}: not a shader pack")
        return {f.read(88)[:64].decode() for _ in range(count)}


def mesh_lines(lines, mesh_dir, msl_dir, keys_file, meta_dir):
    """The mesh pipelines that can occur, in the states of those in `lines`."""
    def signature(elements):
        return tuple(sorted((e["location"], e["semantic"].upper(), e["index"]) for e in elements))

    def interface(path):
        return json.loads(path.read_text(encoding="utf-8"))["interface"]

    meshes = [(p.stem, signature(interface(p)["outputs"])) for p in sorted(Path(mesh_dir).glob("*.json"))]
    wanted = {outputs for _, outputs in meshes}
    pixel, targets, done = {}, {}, set()
    for line in Path(keys_file).read_text(encoding="utf-8").splitlines():
        stem, key, stage = line.split("\t")[:3]
        path, msl = Path(meta_dir) / (stem + ".json"), Path(msl_dir) / (stem + ".metal")
        if stage != "0" or key in done or not path.exists() or not msl.exists():
            continue
        done.add(key)
        inputs = signature(interface(path)["inputs"])
        if inputs in wanted:
            pixel.setdefault(inputs, []).append(key)
            targets[key] = tuple(sorted(set(re.findall(r"\[\[color\((\d+)\)", msl.read_text(encoding="utf-8")))))
    states = {}
    for line in lines:
        w = line.split(" ")
        if w[0] == "m" and w[3] in targets:
            seen = states.setdefault(targets[w[3]], {})
            state = " ".join(w[4:])
            seen[state] = seen.get(state, 0) + 1
    made = []
    for name, outputs in meshes:
        for key in pixel.get(outputs, []):
            seen = states.get(targets[key], {})
            made += [(rank, f"m {name} x2_mesh_main {key} {state}")
                     for rank, state in enumerate(sorted(seen, key=seen.get, reverse=True))]
    return [line for rank, line in sorted(made, key=lambda x: x[0])]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target")
    ap.add_argument("sources", nargs="+")
    ap.add_argument("--pack")
    ap.add_argument("--mesh")
    ap.add_argument("--dir")
    ap.add_argument("--keys")
    ap.add_argument("--meta")
    a = ap.parse_args()
    target = Path(a.target)
    keys = pack_keys(a.pack) if a.pack else None
    lines, dropped = {}, 0
    files = [target] if target.exists() else []
    files += [Path(s) / "x2_pipelines.txt" if Path(s).is_dir() else Path(s) for s in a.sources]
    for path in files:
        before = len(lines)
        for line in path.read_text(encoding="utf-8").splitlines():
            if not re.match(r"[rm] [0-9a-f]{64} \w+ (\w+|-) (\w+|-) \d+ \d \d+ \d+( [cal]\d+(:\d+)+)*$", line):
                dropped += bool(line)
                continue
            w = line.split(" ")
            if keys is not None and any(k not in keys for k in (w[1], w[3]) if len(k) == 64):
                dropped += 1
                continue
            lines[line] = None
        print(f"{path}: +{len(lines) - before}")
    if a.mesh:
        before = len(lines)
        lines.update(dict.fromkeys(mesh_lines(lines, a.mesh, a.dir, a.keys, a.meta)))
        print(f"{a.mesh}: +{len(lines) - before}")
    target.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8", newline="\n")
    print(f"{target}: {len(lines)} pipelines, {dropped} lines dropped")


if __name__ == "__main__":
    main()
