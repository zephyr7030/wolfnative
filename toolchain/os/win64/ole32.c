/* OLE32 / OLEAUT32 basics: COM initialization, GUIDs and BSTRs.
 *
 * The guest sees a single-threaded apartment by default; class activation is
 * answered with REGDB_E_CLASSNOTREG unless a host COM class was registered
 * through x2_com (DXGI/D3D11 create their objects directly, not via COM).
 */
#include "win64.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define S_OK 0u
#define S_FALSE 1u
#define REGDB_E_CLASSNOTREG 0x80040154u
#define E_NOINTERFACE 0x80004002u

static void h_CoInitialize(CPU *c) { (void)c; x2_hle_return(c, S_OK); }
static void h_CoInitializeEx(CPU *c) { (void)c; x2_hle_return(c, S_OK); }
static void h_CoUninitialize(CPU *c) { (void)c; x2_hle_return(c, 0); }

static void h_CoCreateGuid(CPU *c)
{
    uint64_t out = c->rcx;
    if (!out) { x2_hle_return(c, E_NOINTERFACE); return; }
    uint64_t t = x2_win64_monotonic_ns();
    static uint32_t counter;
    uint32_t n = ++counter;
    uint8_t g[16];
    memcpy(g, &t, 8);
    memcpy(g + 8, &n, 4);
    g[6] = (uint8_t)((g[6] & 0x0f) | 0x40);   /* version 4 */
    g[8] = (uint8_t)((g[8] & 0x3f) | 0x80);   /* variant */
    memcpy((void *)(uintptr_t)out, g, sizeof g);
    x2_hle_return(c, S_OK);
}

static void h_CoCreateInstance(CPU *c)
{
    (void)c;
    x2_hle_return(c, REGDB_E_CLASSNOTREG);
}

static void h_CoSetProxyBlanket(CPU *c) { (void)c; x2_hle_return(c, S_OK); }

/* BSTR: a 4-byte byte-length prefix followed by UTF-16, as SysAllocString
 * returns a pointer to the first character. */
static void h_SysAllocString(CPU *c)
{
    uint64_t src = c->rcx;
    if (!src) { x2_hle_return(c, 0); return; }
    size_t units = 0;
    while (rd16(src + units * 2)) units++;
    uint8_t *p = malloc(4 + (units + 1) * 2);
    if (!p) { x2_hle_return(c, 0); return; }
    uint32_t bytes = (uint32_t)(units * 2);
    memcpy(p, &bytes, 4);
    for (size_t i = 0; i <= units; i++) {
        uint16_t ch = rd16(src + i * 2);
        memcpy(p + 4 + i * 2, &ch, 2);
    }
    x2_hle_return(c, (uint64_t)(uintptr_t)(p + 4));
}

static void h_SysFreeString(CPU *c)
{
    if (c->rcx) free((uint8_t *)(uintptr_t)c->rcx - 4);
    x2_hle_return(c, 0);
}

/* New BSTR of `units` UTF-16 units (src may be NULL: contents zeroed), with a final 0 */
static uint64_t bstr_alloc(uint64_t src, uint32_t units)
{
    uint8_t *p = calloc(1, 4 + ((size_t)units + 1) * 2);
    if (!p) return 0;
    uint32_t bytes = units * 2;
    memcpy(p, &bytes, 4);
    if (src) for (uint32_t i = 0; i < units; i++) { uint16_t ch = rd16(src + 2ull * i); memcpy(p + 4 + 2 * i, &ch, 2); }
    return (uint64_t)(uintptr_t)(p + 4);
}

/* SysStringLen(bstr): the number of characters (the prefix counts bytes); 0 for NULL */
static void h_SysStringLen(CPU *c) { x2_hle_return(c, c->rcx ? rd32(c->rcx - 4) / 2 : 0); }

/* VARIANT (24 bytes on x64): vt @0 (VARTYPE), value @8.  Only the types this layer produces are modeled:
 * VT_EMPTY 0, VT_I2 2, VT_I4 3, VT_BSTR 8, VT_BOOL 11, VT_UI1 17, VT_UI2 18, VT_UI4 19,
 * VT_I8 20, VT_UI8 21, VT_INT 22, VT_UINT 23; clearing an interface (VT_DISPATCH 9 / VT_UNKNOWN 13) calls Release. */
#define VT_EMPTY 0
#define VT_BSTR 8
#define DISP_E_TYPEMISMATCH 0x80020005u
static void h_VariantInit(CPU *c)
{
    if (c->rcx) { wr16(c->rcx, VT_EMPTY); wr16(c->rcx + 2, 0); wr32(c->rcx + 4, 0); }
    x2_hle_return(c, 0);
}

static void variant_clear(CPU *c, uint64_t v)
{
    uint16_t vt = rd16(v);
    if (vt == VT_BSTR && rd64(v + 8)) free((uint8_t *)(uintptr_t)rd64(v + 8) - 4);
    if ((vt == 9 || vt == 13) && rd64(v + 8)) {                 /* IUnknown::Release, the third vtable entry */
        uint64_t obj = rd64(v + 8), args[1] = { obj };
        x2_guest_call(c, rd64(rd64(obj) + 16), 1, args);
    }
    wr16(v, VT_EMPTY);
    wr64(v + 8, 0);
}
static void h_VariantClear(CPU *c)
{
    if (c->rcx) variant_clear(c, c->rcx);
    x2_hle_return(c, 0);
}

/* Reads an integer VARIANT as int64; returns 0 if it is not one */
static int variant_int(uint64_t v, int64_t *out)
{
    switch (rd16(v)) {
    case 2: *out = (int16_t)rd16(v + 8); return 1;
    case 3: case 22: *out = (int32_t)rd32(v + 8); return 1;
    case 11: *out = (int16_t)rd16(v + 8); return 1;              /* VARIANT_BOOL: -1/0 */
    case 17: *out = rd8(v + 8); return 1;
    case 18: *out = rd16(v + 8); return 1;
    case 19: case 23: *out = rd32(v + 8); return 1;
    case 20: case 21: *out = (int64_t)rd64(v + 8); return 1;
    default: return 0;
    }
}

/* VariantChangeType(dest, src, flags, vt): between integer types, integer -> BSTR (decimal), BSTR -> BSTR,
 * BSTR -> integer (decimal).  Other combinations return DISP_E_TYPEMISMATCH as on Windows, dest unchanged. */
static void h_VariantChangeType(CPU *c)
{
    uint64_t dst = c->rcx, src = c->rdx;
    uint16_t vt = (uint16_t)c->r9, svt = src ? rd16(src) : 0;
    if (!dst || !src) { x2_hle_return(c, 0x80070057u); return; }  /* E_INVALIDARG */
    int64_t n;
    uint64_t val = 0;
    if (vt == VT_BSTR) {
        if (svt == VT_BSTR) {
            uint64_t s = rd64(src + 8);
            val = bstr_alloc(s, s ? rd32(s - 4) / 2 : 0);
        } else if (variant_int(src, &n)) {
            char buf[32];
            int len = svt == 21 ? snprintf(buf, sizeof buf, "%llu", (unsigned long long)n)
                                : snprintf(buf, sizeof buf, "%lld", (long long)n);
            uint16_t w[32];
            for (int i = 0; i < len; i++) w[i] = (uint8_t)buf[i];
            val = bstr_alloc((uint64_t)(uintptr_t)w, (uint32_t)len);
        } else { x2_hle_return(c, DISP_E_TYPEMISMATCH); return; }
        if (!val) { x2_hle_return(c, 0x8007000Eu); return; }      /* E_OUTOFMEMORY */
    } else {
        int have = variant_int(src, &n);
        if (!have && svt == VT_BSTR && rd64(src + 8)) {
            char buf[64];
            x2_utf16_to_utf8(rd64(src + 8), rd32(rd64(src + 8) - 4) / 2, buf, sizeof buf);
            buf[sizeof buf - 1] = 0;
            char *end;
            n = strtoll(buf, &end, 10);
            have = end != buf && !*end;
        }
        int is_int = vt == 2 || vt == 3 || vt == 11 || (vt >= 17 && vt <= 23);
        if (!have || !is_int) { x2_hle_return(c, DISP_E_TYPEMISMATCH); return; }
        val = vt == 11 ? (n ? 0xFFFFu : 0u) : (uint64_t)n;
    }
    if (dst != src) variant_clear(c, dst);
    else if (svt == VT_BSTR && vt != VT_BSTR && rd64(src + 8)) free((uint8_t *)(uintptr_t)rd64(src + 8) - 4);
    wr16(dst, vt);
    wr16(dst + 2, 0); wr32(dst + 4, 0);
    wr64(dst + 8, val);
    x2_hle_return(c, 0);
}

/* CoGetContextToken(ULONG_PTR *pToken): no COM apartment is modelled, so
 * report CO_E_NOTINITIALIZED.  A permissive S_OK with a null token is worse:
 * IL2CPP stores the token and dereferences it as a vtable pointer. */
static void h_CoGetContextToken(CPU *c)
{
    if (c->rcx) wr64(c->rcx, 0);
    x2_hle_return(c, 0x800401F0u);          /* CO_E_NOTINITIALIZED */
}

/* COM task allocator: plain host heap, so CoTaskMemFree pairs with it. */
static void h_CoTaskMemAlloc(CPU *c)
{
    x2_hle_return(c, (uint64_t)(uintptr_t)malloc((size_t)c->rcx));
}

static void h_CoTaskMemRealloc(CPU *c)
{
    x2_hle_return(c, (uint64_t)(uintptr_t)realloc((void *)(uintptr_t)c->rcx, (size_t)c->rdx));
}

static void h_CoTaskMemFree(CPU *c)
{
    if (c->rcx) free((void *)(uintptr_t)c->rcx);
    x2_hle_return(c, 0);
}

const x2_hle_entry x2_win64_hle_ole[] = {
    { "ole32.dll", "CoInitialize", h_CoInitialize },
    { "ole32.dll", "CoInitializeEx", h_CoInitializeEx },
    { "ole32.dll", "CoUninitialize", h_CoUninitialize },
    { "ole32.dll", "CoCreateGuid", h_CoCreateGuid },
    { "ole32.dll", "CoCreateInstance", h_CoCreateInstance },
    { "ole32.dll", "CoSetProxyBlanket", h_CoSetProxyBlanket },
    { "ole32.dll", "CoGetContextToken", h_CoGetContextToken },
    { "ole32.dll", "CoTaskMemAlloc", h_CoTaskMemAlloc },
    { "ole32.dll", "CoTaskMemRealloc", h_CoTaskMemRealloc },
    { "ole32.dll", "CoTaskMemFree", h_CoTaskMemFree },
    { "oleaut32.dll", "SysAllocString", h_SysAllocString },
    { "oleaut32.dll", "SysFreeString", h_SysFreeString },
    { "oleaut32.dll", "SysStringLen", h_SysStringLen },
    { "oleaut32.dll", "VariantInit", h_VariantInit },
    { "oleaut32.dll", "VariantClear", h_VariantClear },
    { "oleaut32.dll", "VariantChangeType", h_VariantChangeType },
    /* OLEAUT32 is often imported by ordinal (measured: UnityPlayer of Unity 2021.3 #2/#6/#8/#9/#12, IL2CPP's GameAssembly #7) */
    { "oleaut32.dll", "#2", h_SysAllocString },
    { "oleaut32.dll", "#6", h_SysFreeString },
    { "oleaut32.dll", "#7", h_SysStringLen },
    { "oleaut32.dll", "#8", h_VariantInit },
    { "oleaut32.dll", "#9", h_VariantClear },
    { "oleaut32.dll", "#12", h_VariantChangeType },
    { 0, 0, 0 },
};
