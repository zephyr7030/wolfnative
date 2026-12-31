"""Turns reads of structured/raw buffer SRVs in MSL from texture_buffer into reads of device memory.

vkd3d-shader translates StructuredBuffer and ByteAddressBuffer into R32_UINT texel buffers, and SPIRV-Cross
turns those into texture_buffer<uint>: one texture unit read per 32-bit number, 13 for a 52-byte structure.
Apple GPUs read buffers by another path, which delivers 128 bits at once.

This step (shader_pack.py buffers), after msl and before check, rewrites <hash>.metal and <hash>.reflect.json:
  * Only SRVs the DXBC declares as dcl_resource_raw/dcl_resource_structured; a formatted Buffer<T>
    needs format conversion and stays a texture.
  * D3D11 says out-of-range reads give 0: the runtime writes each buffer's length (in 32-bit numbers, at least 1 when bound) to an
    additional buffer x2_sizes, compared before reading.  Structured buffers are out of range by whole elements, so adjacent numbers are read at once; raw buffers
    are checked number by number.
  * A shader with any use that is not recognized is left alone as a whole.
"""
import re
import struct

HELPERS = """
static inline __attribute__((always_inline)) uint x2_rd1(device const uint *b, uint n, uint i)
{ bool ok = i < n; uint v = b[ok ? i : 0u]; return ok ? v : 0u; }
static inline __attribute__((always_inline)) uint2 x2_rd2(device const uint *b, uint n, uint i)
{ bool ok = n >= 2u && i <= n - 2u; uint2 v = uint2(*(device const packed_uint2 *)(b + (ok ? i : 0u))); return ok ? v : uint2(0u); }
static inline __attribute__((always_inline)) uint3 x2_rd3(device const uint *b, uint n, uint i)
{ bool ok = n >= 3u && i <= n - 3u; uint3 v = uint3(*(device const packed_uint3 *)(b + (ok ? i : 0u))); return ok ? v : uint3(0u); }
static inline __attribute__((always_inline)) uint4 x2_rd4(device const uint *b, uint n, uint i)
{ bool ok = n >= 4u && i <= n - 4u; uint4 v = uint4(*(device const packed_uint4 *)(b + (ok ? i : 0u))); return ok ? v : uint4(0u); }
"""
PARAM = re.compile(r"texture_buffer<uint> (t\d+) \[\[texture\((\d+)\)\]\]")


def buffer_kinds(payload):
    """{t register: "raw" | "structured"} from the declarations in SHEX."""
    out = {}
    if not payload or len(payload) < 8:
        return out
    total = min(struct.unpack_from("<I", payload, 4)[0] * 4, len(payload))
    at = 8
    while at + 4 <= total:
        token = struct.unpack_from("<I", payload, at)[0]
        opcode = token & 0x7FF
        length = struct.unpack_from("<I", payload, at + 4)[0] if opcode == 0x35 and at + 8 <= total else token >> 24 & 0x7F
        if not length:
            break
        if opcode in (0xA1, 0xA2) and at + 12 <= total:
            out[struct.unpack_from("<I", payload, at + 8)[0]] = "raw" if opcode == 0xA1 else "structured"
        at += length * 4
    return out


def closing(text, at):
    """Index after the parenthesis that closes the one at text[at]."""
    depth = 0
    for i in range(at, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if not depth:
                return i + 1
    raise ValueError("unbalanced")


def split_args(text):
    out, depth, start = [], 0, 0
    for i, c in enumerate(text):
        if c == "(" or c == "[":
            depth += 1
        elif c == ")" or c == "]":
            depth -= 1
        elif c == "," and not depth:
            out.append(text[start:i].strip()); start = i + 1
    return out + [text[start:].strip()]


def read_of(expr, name):
    """The index text of `name.read(uint(<index>)).x`, else None."""
    head = name + ".read(uint("
    if not expr.startswith(head) or not expr.endswith(".x"):
        return None
    inner = closing(expr, len(head) - 1)
    return expr[len(head):inner - 1] if expr[inner:] == ").x" else None


def rewrite_reads(text, name, size, vectors):
    if vectors:
        for n in (4, 3, 2):
            head, at = f"uint{n}({name}.read(", 0
            while (at := text.find(head, at)) >= 0:
                end = closing(text, at + 5)
                args = [read_of(a, name) for a in split_args(text[at + 6:end - 1])]
                base = args[0]
                if len(args) == n and base is not None and all(a == f"({base} + {k}u)" for k, a in enumerate(args) if k):
                    text = text[:at] + f"x2_rd{n}({name}, {size}, uint({base}))" + text[end:]
                at += 1
    head, at = name + ".read(uint(", 0
    while (at := text.find(head, at)) >= 0:
        inner = closing(text, at + len(head) - 1)
        if text[inner:inner + 3] != ").x" or text[inner + 3:inner + 4].isalnum():
            raise ValueError("read form")
        text = text[:at] + f"x2_rd1({name}, {size}, uint({text[at + len(head):inner - 1]}))" + text[inner + 3:]
        at += 1
    return text.replace(name + ".get_width()", size)


def convert(msl, reflect, kinds):
    """(new MSL, new reflection), or None (nothing to change, or a use that is not recognized)."""
    params = {m.group(1): m for m in PARAM.finditer(msl)}
    used = [b["atomic_slot"] + 1 for b in reflect["bindings"] if "atomic_slot" in b]
    used += [b["metal_slot"] + 1 for b in reflect["bindings"] if b["kind"] == "cbv"]
    slot = max(used + [0])
    chosen = [b for b in reflect["bindings"] if b["kind"] == "buffer" and b["name"] in params
              and int(b["name"][1:]) in kinds]
    # Vertex buffers follow the last buffer the shader uses: leave them room.
    if not chosen or slot + len(chosen) + 1 > (15 if reflect["stage"] == "vs" else 30):
        return None
    try:
        for i, b in enumerate(chosen):
            name = b["name"]
            m = params[name]
            if msl.count(m.group(0)) != 1 or len(re.findall(rf"\btexture_buffer<uint> {name}\b", msl)) != 1:
                return None                         # also passed to a function
            msl = msl.replace(m.group(0), f"device const uint *{name} [[buffer({slot + i})]]")
            msl = rewrite_reads(msl, name, f"x2_sizes[{i}]", kinds[int(name[1:])] == "structured")
            left = re.sub(rf"\bx2_rd[1-4]\({name}, |\bdevice const uint \*{name} ", "", msl)
            if re.search(rf"\b{name}\b", left):
                return None
    except ValueError:
        return None
    entry = re.search(r"^(vertex|fragment|kernel) .*?\bmain0\(", msl, re.M)
    if not entry:
        return None
    # After the first parameter: stage_in, when there is one, stays first.
    end = closing(msl, entry.end() - 1)
    args = split_args(msl[entry.end():end - 1])
    args.insert(1, f"constant uint *x2_sizes [[buffer({slot + len(chosen)})]]")
    msl = msl[:entry.end()] + ", ".join(args) + msl[end - 1:]
    msl = msl.replace("using namespace metal;\n", "using namespace metal;\n" + HELPERS, 1)
    names = {b["name"]: i for i, b in enumerate(chosen)}
    out = dict(reflect, sizes_slot=slot + len(chosen))
    out["bindings"] = [dict(b, kind="raw_buffer", metal_slot=slot + names[b["name"]], size_index=names[b["name"]])
                       if b["name"] in names else b for b in reflect["bindings"]]
    return msl, out
