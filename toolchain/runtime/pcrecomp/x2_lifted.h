/* Included first by every lifted translation unit (tools/lift64.py adds it).
 *
 * A call or tail jump whose target is a literal address that the generator
 * lifted as a function entry calls that function directly; every other one goes
 * through x2_call (x2_call.h, which also describes the calling convention).
 * Call probes (X2_PROBE) therefore see indirect calls only, unless the code is
 * lifted with X2_LIFT_DIRECT=0.
 *
 * X2_RESTRICT: lifted functions take `CPU *X2_RESTRICT c`.  The CPU record is
 * host memory that guest code never addresses (guest loads and stores go to
 * guest addresses through rd/wr), so a guest store cannot change a register
 * field and the compiler may keep register and flag fields in host registers
 * between guest accesses.  -DX2_NO_RESTRICT removes it for comparison.
 *
 * Most lifted functions go further (tools/regcall.py): the parameter is `gc`,
 * the caller's record, and `c` points to a local copy whose address reaches
 * only inline helpers.  Fields the function reads are loaded from gc at entry,
 * and those changed since are written to gc before a call and at return --
 * except the registers the calling convention passes directly, and those
 * nobody reads afterwards. */
#ifndef X2_LIFTED_H
#define X2_LIFTED_H

/* Every helper of cpu64.h that takes the CPU record must inline.  One call left
 * by the inliner (a shift by cl in a large function was enough) passes the
 * address of the local copy out of the function, and then the compiler keeps
 * all of its registers in memory and reloads them around every ordered guest
 * access.  "static inline" is only a hint, so make it an order.  The system
 * headers cpu64.h uses are included first, unaffected. */
#if defined(__clang__)
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define inline inline __attribute__((always_inline))
/* cpu64.h with the 32- and 64-bit lanes of XMM as vectors instead of arrays
 * (tools/x2build.py lane_header; same size, alignment and bits).  Writing one
 * array element of the union made the optimizer split the register into the
 * element and a 12-byte rest that lived on the stack. */
#if __has_include("x2_cpu64_lanes.h")
#include "x2_cpu64_lanes.h"
#endif
#include "cpu64.h"
#undef inline
#else
#include "cpu64.h"
#endif
/* Functions of the profile's "unoptimized" list (tools/lift64.py). */
#if defined(__clang__)
#define X2_UNOPTIMIZED __attribute__((optnone, noinline))
#else
#define X2_UNOPTIMIZED
#endif
#ifndef X2_UNLIKELY
#define X2_UNLIKELY(x) (x)
#endif

/* Image-relative addresses (rip-relative operands, literal call targets).
 * Upstream adds the run-time load delta, a global: every such access reloaded
 * it (an acquire guest load orders later loads, so it cannot be kept in a
 * register), and the address stayed unknown, so the NULL and alignment checks
 * of the access did not fold -- about ten instructions for `mov eax,[rip+X]`.
 * The loader maps every lifted image at its preferred base or fails
 * (x2_pe64_map with require_pref=1 in x2_pcrecomp.c), so the delta is always 0
 * and the address is the literal.  -DX2_IMAGE_DELTA_RUNTIME restores the
 * upstream form for comparison. */
#ifndef X2_IMAGE_DELTA_RUNTIME
#undef GVA
#define GVA(abs) ((uint64_t)(abs))
#endif

/* An indirect jmp the lifter classified as leaving the function (tail call)
 * reached an address inside it: stops with a report. */
void x2_bad_tail_jump(CPU *c, uint64_t target, uint64_t at);

#include "x2_call.h"
#include "x2_fast_imports.h"

/* An argument the callee does not read: whatever the register holds.  Volatile
 * keeps two of them from being merged into one value that has to be kept. */
#if defined(__clang__) || defined(__GNUC__)
static inline __attribute__((always_inline)) uint64_t x2_any(void)
{
    uint64_t v;
    __asm__ volatile("" : "=r"(v));
    return v;
}
#define X2_ANY x2_any()
#else
#define X2_ANY 0
#endif

/* Functions with a landing frame work on the caller's record itself. */
#define X2_RECORD_ARGS(c) \
    (c->rsp = a_sp, c->rcx = a_cx, c->rdx = a_dx, c->r8 = a_r8, c->r9 = a_r9)
#define X2_RCALL(c, fn, rsp_known, returns_rax) do {                            \
        uint64_t _sp = c->rsp, _ax = fn(c, _sp, c->rcx, c->rdx, c->r8, c->r9);  \
        if (returns_rax) c->rax = _ax;                                          \
        if (rsp_known) c->rsp = _sp + 8;                                        \
    } while (0)

#if defined(X2_NO_RESTRICT)
#define X2_RESTRICT
#elif defined(_MSC_VER) && !defined(__clang__)
#define X2_RESTRICT __restrict
#else
#define X2_RESTRICT restrict
#endif

/* Guest stack accesses: operands addressed from rsp, push and pop
 * (tools/lift64.py rewrites them to these).  A thread's stack is its own, so
 * these are plain accesses -- no ordering against other threads, no NULL
 * check (rsp is never 0) -- and the compiler may optimize them like any local
 * memory.  -DX2_STACK_ORDERED makes them the ordinary rd/wr for comparison. */
#if defined(X2_STACK_ORDERED)
#define srd8 rd8
#define srd16 rd16
#define srd32 rd32
#define srd64 rd64
#define swr8 wr8
#define swr16 wr16
#define swr32 wr32
#define swr64 wr64
#else
#define X2_STACK_RD(T, n) static inline T srd##n(uint64_t a) { T v; memcpy(&v, (const void *)(uintptr_t)a, sizeof v); return v; }
#define X2_STACK_WR(T, n) static inline void swr##n(uint64_t a, T v) { memcpy((void *)(uintptr_t)a, &v, sizeof v); }
X2_STACK_RD(uint8_t, 8)  X2_STACK_RD(uint16_t, 16) X2_STACK_RD(uint32_t, 32) X2_STACK_RD(uint64_t, 64)
X2_STACK_WR(uint8_t, 8)  X2_STACK_WR(uint16_t, 16) X2_STACK_WR(uint32_t, 32) X2_STACK_WR(uint64_t, 64)
#undef X2_STACK_RD
#undef X2_STACK_WR
#endif
static inline float  srdss(uint64_t a) { uint32_t b = srd32(a); float f; memcpy(&f, &b, 4); return f; }
static inline double srdsd(uint64_t a) { uint64_t b = srd64(a); double d; memcpy(&d, &b, 8); return d; }
static inline XMM    srdxm(uint64_t a) { XMM x; x.u64[0] = srd64(a); x.u64[1] = srd64(a + 8); return x; }
static inline void   swrss(uint64_t a, float v)  { uint32_t b; memcpy(&b, &v, 4); swr32(a, b); }
static inline void   swrsd(uint64_t a, double v) { uint64_t b; memcpy(&b, &v, 8); swr64(a, b); }
static inline void   swrxm(uint64_t a, XMM v)    { swr64(a, v.u64[0]); swr64(a + 8, v.u64[1]); }
static inline void   spush64(CPU *c, uint64_t v) { c->rsp -= 8; swr64(c->rsp, v); }
static inline uint64_t spop64(CPU *c) { uint64_t v = srd64(c->rsp); c->rsp += 8; return v; }

/* -DX2_FP_PLAIN: SSE operands in memory (movss/movsd/movaps/movups and packed
 * arithmetic) are plain loads and stores, any alignment, one 128-bit access
 * instead of two 64-bit ordered ones.  Integer accesses keep the program's
 * memory model, so data written with SSE and announced by an integer store
 * (store-release: everything before it is visible first), then read after the
 * integer flag was seen (load-acquire: nothing after it is read earlier), is
 * still ordered.  Not ordered any more: an SSE access that is itself the
 * signal, two SSE accesses against each other, and an SSE read against a later
 * re-check of an integer (sequence locks).  movd/movq to memory are integer
 * accesses here and stay ordered. */
#if defined(X2_FP_PLAIN) && defined(__clang__)
#define X2_FP_RD(T, name, what) \
    X2_MEM_INLINE T name(uint64_t a) { T v; if (X2_UNLIKELY(!a)) { X2_NULL_READ(what); memset(&v, 0, sizeof v); return v; } \
        memcpy(&v, (const void *)(uintptr_t)a, sizeof v); return v; }
#define X2_FP_WR(T, name, what) \
    X2_MEM_INLINE void name(uint64_t a, T v) { if (X2_UNLIKELY(!a)) { X2_NULL_WRITE(what); return; } \
        memcpy((void *)(uintptr_t)a, &v, sizeof v); }
X2_FP_RD(float, x2_fp_rdss, "rdss") X2_FP_RD(double, x2_fp_rdsd, "rdsd") X2_FP_RD(XMM, x2_fp_rdxm, "rdxm")
X2_FP_WR(float, x2_fp_wrss, "wrss") X2_FP_WR(double, x2_fp_wrsd, "wrsd") X2_FP_WR(XMM, x2_fp_wrxm, "wrxm")
#undef X2_FP_RD
#undef X2_FP_WR
#define X2_FP_NN(T, name) \
    X2_MEM_INLINE T x2_fp_rd##name##n(uint64_t a) { T v; memcpy(&v, (const void *)(uintptr_t)a, sizeof v); return v; } \
    X2_MEM_INLINE void x2_fp_wr##name##n(uint64_t a, T v) { memcpy((void *)(uintptr_t)a, &v, sizeof v); }
X2_FP_NN(float, ss) X2_FP_NN(double, sd) X2_FP_NN(XMM, xm)
#undef X2_FP_NN
#define rdssn x2_fp_rdssn
#define rdsdn x2_fp_rdsdn
#define rdxmn x2_fp_rdxmn
#define wrssn x2_fp_wrssn
#define wrsdn x2_fp_wrsdn
#define wrxmn x2_fp_wrxmn
#define rdss x2_fp_rdss
#define rdsd x2_fp_rdsd
#define rdxm x2_fp_rdxm
#define wrss x2_fp_wrss
#define wrsd x2_fp_wrsd
#define wrxm x2_fp_wrxm
#else
#define rdssn rdss
#define rdsdn rdsd
#define rdxmn rdxm
#define wrssn wrss
#define wrsdn wrsd
#define wrxmn wrxm
#endif

/* Flag helpers that store only the flags in m (EFLAGS bit positions), for
 * instructions whose other flags are overwritten before anything reads them
 * (tools/lift64.py flag_liveness).  m is a constant, so the unused
 * computations fold away; m == 0 leaves the bare arithmetic.  Same results as
 * the cpu64.h helpers they replace. */
#define X2F_CF 0x1u
#define X2F_PF 0x4u
#define X2F_AF 0x10u
#define X2F_ZF 0x40u
#define X2F_SF 0x80u
#define X2F_OF 0x800u
static inline uint64_t flags_logicz_m(unsigned m, CPU *c, uint64_t r, int sz) {
    r &= mask_sz(sz);
    if (m & X2F_CF) c->cf = 0;
    if (m & X2F_OF) c->of = 0;
    if (m & X2F_SF) c->sf = (r & signbit_sz(sz)) ? 1 : 0;
    if (m & X2F_ZF) c->zf = (r == 0);
    if (m & X2F_PF) c->pf = parity8((uint8_t)r);
    return r;
}
static inline uint64_t flags_add_m(unsigned m, CPU *c, uint64_t a, uint64_t b, int sz) {
    uint64_t k = mask_sz(sz), sb = signbit_sz(sz);
    a &= k; b &= k;
    uint64_t r = (a + b) & k;
    if (m & X2F_CF) c->cf = (r < a);
    if (m & X2F_ZF) c->zf = (r == 0);
    if (m & X2F_SF) c->sf = (r & sb) ? 1 : 0;
    if (m & X2F_OF) c->of = ((~(a ^ b) & (a ^ r)) & sb) ? 1 : 0;
    if (m & X2F_AF) c->af = ((a ^ b ^ r) >> 4) & 1;
    if (m & X2F_PF) c->pf = parity8((uint8_t)r);
    return r;
}
static inline uint64_t flags_sub_m(unsigned m, CPU *c, uint64_t a, uint64_t b, int sz) {
    uint64_t k = mask_sz(sz), sb = signbit_sz(sz);
    a &= k; b &= k;
    uint64_t r = (a - b) & k;
    if (m & X2F_CF) c->cf = (a < b);
    if (m & X2F_ZF) c->zf = (r == 0);
    if (m & X2F_SF) c->sf = (r & sb) ? 1 : 0;
    if (m & X2F_OF) c->of = (((a ^ b) & (a ^ r)) & sb) ? 1 : 0;
    if (m & X2F_AF) c->af = ((a ^ b ^ r) >> 4) & 1;
    if (m & X2F_PF) c->pf = parity8((uint8_t)r);
    return r;
}
/* inc/dec leave CF unchanged. */
static inline uint64_t flags_incs_m(unsigned m, CPU *c, uint64_t a, int sz) {
    return flags_add_m(m & ~X2F_CF, c, a, 1, sz);
}
static inline uint64_t flags_decs_m(unsigned m, CPU *c, uint64_t a, int sz) {
    return flags_sub_m(m & ~X2F_CF, c, a, 1, sz);
}

/* Packed SSE as vector operations.  The upstream lifter writes a packed op
 * lane by lane (dst.f32[i] = dst.f32[i] OP src.f32[i]); tools/lift64.py
 * rewrites the exact lane patterns into these macros -- the same per-lane
 * IEEE operation or bit operation -- so clang emits one NEON instruction
 * instead of relying on its SLP vectorizer to reassemble four lanes (it often
 * did not: a hot loop in Game A had 69 four-lane instructions, 121 with this).
 * `s` is always a local XMM copy, `d` an XMM lvalue.  Without vector
 * extensions the macros expand back to the lanes. */
#if defined(__clang__) || defined(__GNUC__)
typedef float x2_v4f __attribute__((vector_size(16), aligned(8), may_alias));
typedef uint32_t x2_v4u __attribute__((vector_size(16), aligned(8), may_alias));
typedef uint64_t x2_v2q __attribute__((vector_size(16), aligned(8), may_alias));
#define X2_V4F(x) (*(x2_v4f *)&(x))
#define X2_V4U(x) (*(x2_v4u *)&(x))
#define X2_V2Q(x) (*(x2_v2q *)&(x))
#define X2_PS_OP(d, op, s) (X2_V4F(d) = X2_V4F(d) op X2_V4F(s))
#define X2_PS_CMP(d, op, s) (X2_V4U(d) = (x2_v4u)(X2_V4F(d) op X2_V4F(s)))
#define X2_PS_NCMP(d, op, s) (X2_V4U(d) = ~(x2_v4u)(X2_V4F(d) op X2_V4F(s)))
#define X2_PS_SHUF(d, a, s, i0, i1, i2, i3)     (X2_V4U(d) = __builtin_shufflevector(X2_V4U(a), X2_V4U(s), i0, i1, 4 + (i2), 4 + (i3)))
#define X2_PQ_OP(d, op, s) (X2_V2Q(d) = X2_V2Q(d) op X2_V2Q(s))
#define X2_PQ_ANDN(d, s) (X2_V2Q(d) = ~X2_V2Q(d) & X2_V2Q(s))
#else
#define X2_PS_LANE(d, op, s, i) ((d).f32[i] = (d).f32[i] op (s).f32[i])
#define X2_PS_OP(d, op, s) (X2_PS_LANE(d, op, s, 0), X2_PS_LANE(d, op, s, 1), X2_PS_LANE(d, op, s, 2), X2_PS_LANE(d, op, s, 3))
#define X2_PS_CLANE(d, op, s, i, t) ((d).u32[i] = (((d).f32[i] op (s).f32[i]) ? t : ~t))
#define X2_PS_CMP(d, op, s) (X2_PS_CLANE(d, op, s, 0, 0xFFFFFFFFu), X2_PS_CLANE(d, op, s, 1, 0xFFFFFFFFu),                              X2_PS_CLANE(d, op, s, 2, 0xFFFFFFFFu), X2_PS_CLANE(d, op, s, 3, 0xFFFFFFFFu))
#define X2_PS_NCMP(d, op, s) (X2_PS_CLANE(d, op, s, 0, 0u), X2_PS_CLANE(d, op, s, 1, 0u),                               X2_PS_CLANE(d, op, s, 2, 0u), X2_PS_CLANE(d, op, s, 3, 0u))
#define X2_PS_SHUF(d, a, s, i0, i1, i2, i3)     ((d).u32[0] = (a).u32[i0], (d).u32[1] = (a).u32[i1], (d).u32[2] = (s).u32[i2], (d).u32[3] = (s).u32[i3])
#define X2_PQ_OP(d, op, s) ((d).u64[0] = (d).u64[0] op (s).u64[0], (d).u64[1] = (d).u64[1] op (s).u64[1])
#define X2_PQ_ANDN(d, s) ((d).u64[0] = ~(d).u64[0] & (s).u64[0], (d).u64[1] = ~(d).u64[1] & (s).u64[1])
#endif

#endif /* X2_LIFTED_H */
