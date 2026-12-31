"""Tessellation and geometry shaders as Metal mesh functions.

Metal has no geometry stage, and its tessellation needs a compute pass before
the render pass, which would split the pass at every such draw.  A mesh function
does the whole vertex-to-primitive work inside the pass: one threadgroup per
input patch or point runs the vertex shader, then the hull and domain shaders
(with the D3D11 fixed-function tessellator between them) or the geometry shader.

Input is the MSL SPIRV-Cross already produced for each stage.  Every stage goes
into a namespace of its own, its entry becomes a plain function, and one mesh
entry fetches the vertices and calls them.  Which stages a game combines is
found from the signatures: D3D11 links them by register, so an output signature
that differs from the next stage's input signature cannot be a pair.

Resource slots of a stage move up by a per-stage base, recorded in the metadata
("vs_base", "hs_base", "last_base": buffer, texture, sampler), so the runtime
binds each stage from its own metadata.

Covered: quad domains, and geometry shaders that turn points into triangle
strips.  Not covered: triangle and isoline domains, other geometry shaders.
"""
import hashlib
import json
import re
import struct

MAX_FACTOR = 15          # a mesh holds 256 vertices: a 15 x 15 grid
MESH_BYTES = 30 << 10    # Metal allows 32 KiB of vertices and primitives per mesh
TESS_THREADS = 8
ATTRIBUTES = re.compile(r"\s*\[\[[^\]]*\]\]")


class Unsupported(Exception):
    pass


def shader_facts(code):
    """Declarations of an SM5 token stream the mesh entry depends on."""
    total = min(struct.unpack_from("<I", code, 4)[0] * 4, len(code))
    at, out = 8, {}
    while at + 4 <= total:
        token = struct.unpack_from("<I", code, at)[0]
        op = token & 0x7FF
        length = struct.unpack_from("<I", code, at + 4)[0] if op == 53 else token >> 24 & 0x7F
        if not length:
            break
        control = token >> 11
        if op == 92:
            out["topology"] = control & 0x3F            # 5: triangle strip
        elif op == 93:
            out["input"] = control & 0x3F               # 1: point
        elif op == 94:
            out["max_vertices"] = struct.unpack_from("<I", code, at + 4)[0]
        elif op == 147:
            out["control_points_in"] = control & 0x3F
        elif op == 148:
            out["control_points"] = control & 0x3F
        elif op == 149:
            out["domain"] = control & 3                 # 1 isoline, 2 triangle, 3 quad
        elif op == 150:
            out["partitioning"] = control & 7           # 1 integer, 2 pow2, 3 odd, 4 even
        elif op == 151:
            out["primitive"] = control & 7              # 3 clockwise, 4 counterclockwise
        elif op == 152:
            out["max_factor"] = struct.unpack_from("<f", code, at + 4)[0]
        at += length * 4
    return out


def split_params(text):
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch in "(<[{":
            depth += 1
        elif ch in ")>]}":
            depth -= 1
        elif ch == "," and not depth:
            parts.append(text[start:i].strip())
            start = i + 1
    if text[start:].strip():
        parts.append(text[start:].strip())
    return parts


def matching(text, at, pair):
    depth = 0
    for i in range(at, len(text)):
        depth += (text[i] == pair[0]) - (text[i] == pair[1])
        if not depth:
            return i
    raise Unsupported("unbalanced text")


class Stage:
    def __init__(self, ns, msl):
        self.ns = ns
        cut = msl.find("struct x2_points_out")          # shader_pack.py split_point_size
        if cut >= 0:
            msl = msl[:cut]
        msl = re.sub(r"^\s*(#include|#pragma|using namespace).*\n", "", msl, flags=re.M)
        entry = re.search(r"^[^\n]*\bmain0\(", msl, re.M)
        if not entry:
            raise Unsupported("no entry")
        opened = entry.end() - 1
        closed = matching(msl, opened, "()")
        brace = msl.index("{", closed)
        self.head, self.body = msl[:entry.start()], msl[brace + 1:matching(msl, brace, "{}")]
        self.structs = re.findall(r"^struct (\w+)", self.head, re.M)
        self.resources, self.builtins = [], []
        for p in split_params(msl[opened + 1:closed]):
            m = re.fullmatch(r"(.*?[\s&*])(\w+)\s*\[\[(\w+)(?:\((\d+)\))?\]\]", p, re.S)
            if not m:
                raise Unsupported("parameter " + p)
            kind = m[3]
            if kind in ("buffer", "texture", "sampler"):
                self.resources.append((m[1], m[2], kind, int(m[4])))
            else:
                self.builtins.append((m[1].strip(), m[2], kind))

    def members(self, name):
        m = re.search(rf"^struct {name}\n\{{\n(.*?)^\}};", self.head, re.M | re.S)
        out = []
        for line in m[1].splitlines() if m else []:
            f = re.fullmatch(r"\s*([a-z]+)([2-4]?) (\w+)(?:\s*\[\[.*\]\])?;", line)
            if not f:
                raise Unsupported(f"{name} member {line.strip()}")
            out.append((f[1], int(f[2] or 1), f[3]))
        return out

    def count(self):
        """Slots used, per kind."""
        return [max([n + 1 for _, _, k, n in self.resources if k == kind], default=0)
                for kind in ("buffer", "texture", "sampler")]

    def qualify(self, decl):
        return re.sub(r"\b(" + "|".join(map(re.escape, self.structs)) + r")\b", self.ns + r"::\1", decl)

    def declare(self, base):
        """Parameters of the mesh entry for this stage's resources."""
        shift = dict(zip(("buffer", "texture", "sampler"), base))
        return [f"{self.qualify(d)}{self.ns}_{n} [[{k}({slot + shift[k]})]]" for d, n, k, slot in self.resources]

    def parameters(self):
        return [d + n for d, n, _, _ in self.resources]

    def arguments(self):
        return [f"{self.ns}_{n}" for _, n, _, _ in self.resources]

    def wrap(self, function):
        return f"namespace {self.ns} {{\n{ATTRIBUTES.sub('', self.head)}{function}\n}}\n"


COMMON = r"""#include <metal_stdlib>
#include <simd/simd.h>
#pragma clang diagnostic ignored "-Wmissing-prototypes"
#pragma clang diagnostic ignored "-Wmissing-braces"
#pragma clang diagnostic ignored "-Wunused-variable"
using namespace metal;

/* Input assembler state, set by the runtime (graphics/x2_metal.m, x2_mesh_input). */
struct x2_input { uint start, index_size; int base_vertex; uint reserved; uint4 attribute[16]; };   /* DXGI format, stride, per instance, step rate */

static inline uint x2_index(constant x2_input &ia, device const uchar *indices, uint k)
{
    k += ia.start;
    if (!ia.index_size) return k;
    uint v = ia.index_size == 2 ? uint(((device const ushort *)indices)[k]) : ((device const uint *)indices)[k];
    return uint(int(v) + ia.base_vertex);
}
static inline device const uchar *x2_element(device const uchar *p, uint4 a, uint vertex_index, uint instance_index)
{
    return p + ulong(a.y) * (a.z ? (a.w ? instance_index / a.w : 0u) : vertex_index);
}
static inline uint4 x2_fetch_uint(device const uchar *p, uint format)
{
    device const uint *w = (device const uint *)p; device const ushort *h = (device const ushort *)p;
    switch (format) {
    case 3: case 4: return uint4(w[0], w[1], w[2], w[3]);
    case 7: case 8: return uint4(w[0], w[1], w[2], 1u);
    case 17: case 18: return uint4(w[0], w[1], 0u, 1u);
    case 42: case 43: return uint4(w[0], 0u, 0u, 1u);
    case 12: return uint4(h[0], h[1], h[2], h[3]);
    case 14: return as_type<uint4>(int4(as_type<short4>(ushort4(h[0], h[1], h[2], h[3]))));
    case 36: return uint4(h[0], h[1], 0u, 1u);
    case 38: return as_type<uint4>(int4(int2(as_type<short2>(ushort2(h[0], h[1]))), 0, 1));
    case 57: return uint4(h[0], 0u, 0u, 1u);
    case 59: return as_type<uint4>(int4(as_type<short>(h[0]), 0, 0, 1));
    case 30: return uint4(p[0], p[1], p[2], p[3]);
    case 32: return as_type<uint4>(int4(as_type<char4>(uchar4(p[0], p[1], p[2], p[3]))));
    case 50: return uint4(p[0], p[1], 0u, 1u);
    case 62: return uint4(p[0], 0u, 0u, 1u);
    default: return uint4(0u);
    }
}
static inline float4 x2_fetch_float(device const uchar *p, uint format)
{
    device const float *f = (device const float *)p; device const uint *w = (device const uint *)p;
    device const ushort *h = (device const ushort *)p;
    switch (format) {
    case 2: return float4(f[0], f[1], f[2], f[3]);
    case 6: return float4(f[0], f[1], f[2], 1.0);
    case 16: return float4(f[0], f[1], 0.0, 1.0);
    case 41: return float4(f[0], 0.0, 0.0, 1.0);
    case 10: return float4(as_type<half4>(ushort4(h[0], h[1], h[2], h[3])));
    case 34: return float4(float2(as_type<half2>(w[0])), 0.0, 1.0);
    case 54: return float4(float(as_type<half>(h[0])), 0.0, 0.0, 1.0);
    case 11: return float4(unpack_unorm2x16_to_float(w[0]), unpack_unorm2x16_to_float(w[1]));
    case 13: return float4(unpack_snorm2x16_to_float(w[0]), unpack_snorm2x16_to_float(w[1]));
    case 35: return float4(unpack_unorm2x16_to_float(w[0]), 0.0, 1.0);
    case 37: return float4(unpack_snorm2x16_to_float(w[0]), 0.0, 1.0);
    case 56: return float4(float(h[0]) / 65535.0, 0.0, 0.0, 1.0);
    case 24: return unpack_unorm10a2_to_float(w[0]);
    case 28: case 29: return unpack_unorm4x8_to_float(w[0]);
    case 31: return unpack_snorm4x8_to_float(w[0]);
    case 87: case 88: case 91: case 93: return unpack_unorm4x8_to_float(w[0]).zyxw;
    case 49: return float4(float(p[0]) / 255.0, float(p[1]) / 255.0, 0.0, 1.0);
    case 61: return float4(float(p[0]) / 255.0, 0.0, 0.0, 1.0);
    default: return float4(0.0);
    }
}
"""

TESSELLATOR = r"""
/* The D3D11 tessellator for the quad domain.  Vertices: first the outline,
 * edge by edge (v=0, u=1, v=1, u=0), then the inner grid row by row. */
struct x2_quad { uint n[2], edge[4], outline; float inside[2], factor[4]; };
static inline float x2_split(uint k, uint n, float f)
{
    if (k == 0u) return 0.0;
    if (k == n) return 1.0;
    return X2_ODD ? 0.5 + (float(k) - 0.5 * float(n)) / f : float(k) / float(n);
}
static inline uint x2_segments(thread float &f)
{
    f = clamp(f, 1.0f, float(X2_MAX));
    uint n = uint(ceil(f));
    if (X2_ODD) return n | 1u;
    f = float(n);
    return n;
}
static inline bool x2_setup(thread x2_quad &q, thread const half (&outer)[4], thread const half (&inner)[2])
{
    /* D3D's edge order is u=0, v=0, u=1, v=1. */
    q.factor[0] = outer[1]; q.factor[1] = outer[2]; q.factor[2] = outer[3]; q.factor[3] = outer[0];
    bool split = false;
    q.outline = 0u;
    for (uint i = 0u; i < 4u; i++) {
        if (!(q.factor[i] > 0.0)) return false;     /* also NaN: the patch is culled */
        q.edge[i] = x2_segments(q.factor[i]); q.outline += q.edge[i]; split |= q.edge[i] > 1u;
    }
    for (uint i = 0u; i < 2u; i++) {
        q.inside[i] = isnan(inner[i]) ? 1.0 : float(inner[i]);
        q.n[i] = x2_segments(q.inside[i]); split |= q.n[i] > 1u;
    }
    /* Only a patch without any split stays one quad. */
    if (split) for (uint i = 0u; i < 2u; i++) if (q.n[i] < 2u) { q.n[i] = X2_ODD ? 3u : 2u; q.inside[i] = X2_ODD ? 1.0001 : 2.0; }
    return true;
}
static inline uint x2_vertices(thread const x2_quad &q) { return q.outline + (q.n[0] - 1u) * (q.n[1] - 1u); }
static inline float2 x2_domain(thread const x2_quad &q, uint v)
{
    for (uint i = 0u; i < 4u; i++) {
        if (v < q.edge[i]) {
            float t = x2_split(v, q.edge[i], q.factor[i]);
            return i == 0u ? float2(t, 0.0) : i == 1u ? float2(1.0, t) : i == 2u ? float2(1.0 - t, 1.0) : float2(0.0, 1.0 - t);
        }
        v -= q.edge[i];
    }
    uint w = q.n[0] - 1u;
    return float2(x2_split(v % w + 1u, q.n[0], q.inside[0]), x2_split(v / w + 1u, q.n[1], q.inside[1]));
}
static inline uint x2_inner(thread const x2_quad &q, uint edge, uint k)
{
    uint a = q.n[0] - 2u, b = q.n[1] - 2u, w = q.n[0] - 1u;
    uint2 at = edge == 0u ? uint2(k, 0u) : edge == 1u ? uint2(a, k) : edge == 2u ? uint2(a - k, b) : uint2(0u, b - k);
    return q.outline + at.y * w + at.x;
}
static inline void x2_triangle(x2_mesh m, thread uint &count, uint a, uint b, uint c)
{
    m.set_index(count * 3u, a); m.set_index(count * 3u + 1u, X2_CW ? b : c); m.set_index(count * 3u + 2u, X2_CW ? c : b);
    count++;
}
static inline void x2_connect(x2_mesh m, thread const x2_quad &q)
{
    uint count = 0u, start = 0u, w = q.n[0] - 1u;
    if (!w || q.n[1] < 2u) {
        x2_triangle(m, count, 0u, 1u, 2u); x2_triangle(m, count, 0u, 2u, 3u);
        m.set_primitive_count(count);
        return;
    }
    for (uint j = 0u; j + 2u < q.n[1]; j++) for (uint i = 0u; i + 2u < q.n[0]; i++) {
        uint p = q.outline + j * w + i;
        x2_triangle(m, count, p, p + 1u, p + w + 1u); x2_triangle(m, count, p, p + w + 1u, p + w);
    }
    for (uint e = 0u; e < 4u; e++) {
        uint segments = q.edge[e], n = q.n[e & 1u], inner = n - 2u, a = 0u, b = 0u;
        while (a < segments || b < inner) {
            uint o = start + a, i = x2_inner(q, e, b);
            if (b == inner || (a < segments && (a + 1u) * n <= (b + 2u) * segments)) { x2_triangle(m, count, o % q.outline, (o + 1u) % q.outline, i); a++; }
            else { x2_triangle(m, count, o % q.outline, x2_inner(q, e, b + 1u), i); b++; }
        }
        start += segments;
    }
    m.set_primitive_count(count);
}
"""


def convert(value, have, want_type, want):
    """An expression of `have` = (type, width) as want_type with `want` components."""
    base, width = have
    v = value if width >= want else f"{base}4({value}{', ' + ', '.join(['0'] * (4 - width)) if width < 4 else ''})"
    width = max(width, want) if width >= want else 4
    if width > want:
        v = f"{v}.{'xyzw'[:want]}"
    if base != want_type:
        v = f"as_type<{want_type}{want if want > 1 else ''}>({v})"
    return v


def stage_out(last):
    """The vertex type of the mesh: every varying four components wide, as
    Metal requires the fragment side's types (shader_pack.py pad stage)."""
    lines, copies = ["    float4 gl_Position [[position]];"], ["    r.gl_Position = s.gl_Position;"]
    for base, width, name in last.members("main0_out"):
        if name == "gl_Position":
            continue
        m = re.fullmatch(r"o(\d+)(?:_(\d))?", name)
        if not m:
            raise Unsupported("output " + name)
        lines.append(f"    {base}4 {name} [[user(locn{m[1]}{'_' + m[2] if m[2] else ''})]];")
        copies.append(f"    r.{name} = {convert('s.' + name, (base, width), base, 4)};")
    return ("struct x2_vertex\n{\n" + "\n".join(lines) + "\n};\n",
            f"static inline x2_vertex x2_output(thread const {last.ns}::main0_out &s)\n{{\n    x2_vertex r;\n"
            + "\n".join(copies) + "\n    return r;\n}\n")


def link(source, target, member, value):
    """Copies the outputs of one stage into the inputs of the next, by register."""
    outputs = {name: (base, width) for base, width, name in source.members("main0_out")}
    lines = []
    for base, width, name in target.members("main0_in"):
        register = re.fullmatch(r"v(\d+)(?:_0)?", name)
        from_name = "o" + register[1] if register else None
        if from_name not in outputs:                # in the signature all the same: the position builtin
            from_name = "gl_Position"
        if not register or from_name not in outputs:
            raise Unsupported(f"input {name} is not written")
        lines.append(f"{member}.{name} = {convert(value + '.' + from_name, outputs[from_name], base, width)};")
    return lines


BUILTIN_VALUES = {"vertex_id": "x2_v", "base_vertex": "0", "instance_id": "x2_group.y", "base_instance": "0"}
ARRAY = re.compile(r"template<typename T, size_t Num>\nstruct spvUnsafeArray\n\{.*?^\};\n", re.M | re.S)
THREAD_ARRAY = """template<typename T, size_t Num>
struct spvUnsafeArray
{
    T elements[Num ? Num : 1];
    thread T& operator [] (size_t pos) thread { return elements[pos]; }
    constexpr const thread T& operator [] (size_t pos) const thread { return elements[pos]; }
    constexpr const constant T& operator [] (size_t pos) const constant { return elements[pos]; }
};
"""


def combine(vs_msl, hs_msl, last_msl, hs_facts, last_facts):
    """MSL of the mesh entry and its metadata, without the outputs."""
    vs, hs, last = Stage("vs", vs_msl), None, None
    points = 1
    if hs_msl is not None:
        if hs_facts.get("domain") != 3 or hs_facts.get("partitioning") not in (1, 3):
            raise Unsupported("tessellation domain or partitioning")
        hs = Stage("hs", ARRAY.sub(THREAD_ARRAY, hs_msl).replace("device ", "thread ").replace("threadgroup ", "thread "))
        points = hs_facts["control_points_in"]
        limit = max(2, min(MAX_FACTOR, int(hs_facts["max_factor"] + 0.999)))
        if hs_facts["partitioning"] == 3:
            limit |= 1
    elif last_facts.get("input") != 1 or last_facts.get("topology") != 5:
        raise Unsupported("geometry shader form")
    last = Stage("ds" if hs else "gs", last_msl)

    # Vertex stage: a plain function.
    stage_in = [b for b in vs.builtins if b[2] == "stage_in"]
    others = [b for b in vs.builtins if b[2] != "stage_in"]
    if any(b[2] not in BUILTIN_VALUES for b in others):
        raise Unsupported("vertex builtin")
    params = [f"{t} {n}" for t, n, _ in stage_in] + [f"{t} {n}" for t, n, _ in others] + vs.parameters()
    text = [vs.wrap(f"static inline main0_out main0({', '.join(params)})\n{{{vs.body}}}")]
    attributes = []
    fetch = []
    for base, width, name in vs.members("main0_in") if stage_in else []:
        i, register = len(attributes), int(name[1:])
        attributes.append(register)
        kind = "float" if base == "float" else "uint"
        value = f"x2_fetch_{kind}(x2_element(x2_a{i}, x2_ia.attribute[{i}], x2_v, x2_group.y), x2_ia.attribute[{i}].x)"
        fetch.append(f"in.{name} = {convert(value, (kind, 4), base, width)};")
    if len(attributes) > 16:
        raise Unsupported("too many vertex attributes")
    call = ", ".join((["in"] if stage_in else []) + [BUILTIN_VALUES[k] for _, _, k in others] + vs.arguments())

    if hs:
        m = re.search(r"if \(gl_InvocationID >= (\d+)\)\s*return;", hs.body)
        body = re.sub(r"spvTessLevel\[gl_PrimitiveID\]\.edgeTessellationFactor", "x2_outer", hs.body[m.end():])
        body = re.sub(r"spvTessLevel\[gl_PrimitiveID\]\.insideTessellationFactor", "x2_inside", body)
        hs.resources = [r for r in hs.resources if not r[1].startswith("spv")]
        if "spv" in ARRAY.sub("", body) or any(k != "buffer" for _, _, k, _ in hs.resources):
            raise Unsupported("hull shader form")
        controls = hs_facts["control_points"]
        params = ["thread main0_in* gl_in", "thread main0_out* gl_out", "thread half (&x2_outer)[4]",
                  "thread half (&x2_inside)[2]", "uint gl_PrimitiveID"] + hs.parameters()
        text.append(hs.wrap(f"static inline void main0({', '.join(params)})\n{{\n    for (uint x2_i = 0u; x2_i < {controls}u; x2_i++) {{\n"
                            f"    uint gl_InvocationID = x2_i;{body}    }}\n}}"))
        last.head = re.sub(r"patch_control_point<main0_in> gl_in;", f"main0_in gl_in[{controls}];", last.head)
        known = {"stage_in": "x2_patch", "position_in_patch": "x2_uv", "patch_id": "x2_group.x"}
        if any(b[2] not in known for b in last.builtins):
            raise Unsupported("domain builtin")
        params = [f"thread const {t} &{n}" if k == "stage_in" else f"{t} {n}" for t, n, k in last.builtins] + last.parameters()
        last_call = ", ".join([known[k] for _, _, k in last.builtins] + last.arguments())
        text.append(last.wrap(f"static inline main0_out main0({', '.join(params)})\n{{{last.body}}}"))
        size = 16 * len(last.members("main0_out"))
        while (4 * limit + (limit - 1) ** 2) * size > MESH_BYTES:
            limit -= 2 if hs_facts["partitioning"] == 3 else 1
        vertices, primitives, threads = 4 * limit + (limit - 1) ** 2, 2 * limit * limit, TESS_THREADS
    else:
        if any(b[2] != "stage_in" for b in last.builtins):
            raise Unsupported("geometry builtin")
        vertices, primitives, threads = last_facts["max_vertices"], last_facts["max_vertices"] - 2, 1
        if vertices * 16 * len(last.members("main0_out")) > MESH_BYTES:
            raise Unsupported("geometry shader output size")
        body = last.body.replace("EmitVertex();", "x2_s.emit(out);").replace("EndPrimitive();", "x2_s.cut();")
        body = re.sub(r"\breturn out;", "return;", body)
        sink = (f"struct x2_sink\n{{\n    main0_out v[{vertices}]; uint at[{vertices}]; uint count, strip;\n"
                f"    void emit(thread const main0_out &o) thread {{ if (count < {vertices}u) {{ v[count] = o; at[count] = strip++; count++; }} }}\n"
                "    void cut() thread { strip = 0u; }\n};\n")
        params = [f"{t} {n}" for t, n, _ in last.builtins] + ["thread const float4 *gl_Position", "thread x2_sink &x2_s"] + last.parameters()
        text.append(last.wrap(f"{sink}static inline void main0({', '.join(params)})\n{{{body}}}"))

    vertex, output = stage_out(last)
    text += [vertex, output, f"using x2_mesh = mesh<x2_vertex, void, {vertices}, {primitives}, topology::triangle>;\n"]
    if hs:
        text += [f"#define X2_MAX {limit}\n#define X2_ODD {'true' if hs_facts['partitioning'] == 3 else 'false'}\n"
                 f"#define X2_CW {'false' if hs_facts.get('primitive') == 4 else 'true'}\n", TESSELLATOR]

    bases, at = {}, [0, 0, 0]
    for name, stage in (("vs_base", vs), ("hs_base", hs), ("last_base", last)):
        bases[name] = list(at)
        if stage:
            at = [a + b for a, b in zip(at, stage.count())]
    ia = at[0]
    if ia + 2 + len(attributes) > 31:
        raise Unsupported("too many buffers")
    entry = ["x2_mesh x2_m", "uint3 x2_group [[threadgroup_position_in_grid]]", "uint x2_thread [[thread_index_in_threadgroup]]"]
    entry += vs.declare(bases["vs_base"]) + (hs.declare(bases["hs_base"]) if hs else []) + last.declare(bases["last_base"])
    entry += [f"constant x2_input &x2_ia [[buffer({ia})]]", f"device const uchar *x2_ib [[buffer({ia + 1})]]"]
    entry += [f"device const uchar *x2_a{i} [[buffer({ia + 2 + i})]]" for i in range(len(attributes))]
    lines = [f"vs::main0_out x2_vs[{points}];", f"for (uint x2_c = 0u; x2_c < {points}u; x2_c++) {{",
             f"    uint x2_v = x2_index(x2_ia, x2_ib, x2_group.x * {points}u + x2_c);"]
    if stage_in:
        lines += ["    vs::main0_in in;"] + ["    " + f for f in fetch]
    lines += [f"    x2_vs[x2_c] = vs::main0({call});", "}"]
    if hs:
        lines += [f"hs::main0_in x2_hi[{points}]; hs::main0_out x2_ho[{controls}];",
                  f"for (uint x2_c = 0u; x2_c < {points}u; x2_c++) {{"]
        lines += ["    " + s for s in link(vs, hs, "x2_hi[x2_c]", "x2_vs[x2_c]")]
        lines += ["}", "half x2_outer[4] = {}, x2_inside[2] = {};",
                  "hs::main0(" + ", ".join(["x2_hi", "x2_ho", "x2_outer", "x2_inside", "x2_group.x"] + hs.arguments()) + ");",
                  "x2_quad x2_q;",
                  "if (!x2_setup(x2_q, x2_outer, x2_inside)) { if (!x2_thread) x2_m.set_primitive_count(0u); return; }",
                  "ds::main0_patchIn x2_patch;", f"for (uint x2_c = 0u; x2_c < {controls}u; x2_c++) {{"]
        lines += ["    " + s for s in link(hs, last, "x2_patch.gl_in[x2_c]", "x2_ho[x2_c]")]
        lines += ["}", "uint x2_n = x2_vertices(x2_q);",
                  f"for (uint x2_k = x2_thread; x2_k < x2_n; x2_k += {threads}u) {{",
                  "    float2 x2_uv = x2_domain(x2_q, x2_k);",
                  f"    x2_m.set_vertex(x2_k, x2_output(ds::main0({last_call})));", "}",
                  "if (!x2_thread) x2_connect(x2_m, x2_q);"]
    else:
        lines += ["gs::main0_in x2_gi;"]
        lines += link(vs, last, "x2_gi", "x2_vs[0]")
        lines += ["float4 x2_p[1] = { x2_vs[0].gl_Position };", "gs::x2_sink x2_s; x2_s.count = x2_s.strip = 0u;",
                  "gs::main0(" + ", ".join((["x2_gi"] if last.builtins else []) + ["x2_p", "x2_s"] + last.arguments()) + ");",
                  "uint x2_t = 0u;", "for (uint x2_k = 0u; x2_k < x2_s.count; x2_k++) {",
                  "    x2_m.set_vertex(x2_k, x2_output(x2_s.v[x2_k]));",
                  "    uint x2_i = x2_s.at[x2_k];", "    if (x2_i < 2u) continue;",
                  "    x2_m.set_index(x2_t * 3u, x2_i & 1u ? x2_k - 1u : x2_k - 2u);",
                  "    x2_m.set_index(x2_t * 3u + 1u, x2_i & 1u ? x2_k - 2u : x2_k - 1u);",
                  "    x2_m.set_index(x2_t * 3u + 2u, x2_k); x2_t++;", "}", "x2_m.set_primitive_count(x2_t);"]
    text.append(f"[[mesh, max_total_threads_per_threadgroup({threads})]] void x2_mesh_main({', '.join(entry)})\n{{\n    "
                + "\n    ".join(lines) + "\n}\n")
    meta = {"abi_version": 2, "stage": "mesh", "inputs": [], "outputs": [], "bindings": [], **bases,
            "input_slot": ia, "attributes": attributes, "control_points": points, "threads": threads}
    return COMMON + "\n".join(text), meta


def signature(elements):
    """Register and semantic of every element, the part D3D11 links by."""
    return tuple(sorted((e["register"], e["semantic"].upper().removeprefix("SV_"), e["index"]) for e in elements))


def pair_key(*keys):
    """Pack key of a combination: the runtime hashes the same text."""
    return hashlib.sha256("".join(keys).encode("ascii")).hexdigest()


def dumps(meta):
    return json.dumps({"interface": meta}, separators=(",", ":"))
