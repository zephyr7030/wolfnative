/*
 * cpu64.h - the runtime contract for lift64_cpu.py.
 *
 * The 64-bit sibling of recomp32_cpu/cpu.h, and deliberately a separate header
 * rather than an #ifdef inside that one. The two differ in the one place a
 * shared header cannot paper over: what a 32-bit register write does. On x86-32
 * `mov eax, 1` writes a whole register; on x86-64 `mov eax, 1` writes the low
 * half AND ZEROES THE HIGH HALF, while `mov ax, 1` preserves it. That rule is
 * not a special case, it is the single most common instruction in the binary
 * (1.3M of 3.6M here), so it belongs in the type system rather than in a flag.
 *
 * What is deliberately NOT here:
 *
 *   * x87. The Win64 ABI passes and returns floats in XMM, and a shipping
 *     UE3 build measured 421 x87 instructions in 3.6M - roughly all of them
 *     inside data that the unwind table does not cover and the disassembler
 *     walked into anyway. A stack of doubles that is never right is worse than
 *     an honest RECOMP_TODO, so the lifter emits the latter.
 *   * MMX. Four instructions in the whole image, same reasoning.
 *   * Segment bases. Long mode has none for cs/ds/es/ss, and the only segment
 *     that addresses anything is gs (the TEB). See rd_gs/wr_gs below.
 */
#ifndef RECOMP_CPU64_H
#define RECOMP_CPU64_H

#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#if defined(_MSC_VER)
#include <intrin.h>
#endif

/* A 128-bit SSE register. Same union as the 32-bit runtime, extended to the
 * sixteen that long mode has. f64[2] matters: x64 does all double arithmetic
 * here, where a 32-bit target would have used the x87 stack. */
typedef union {
    float    f32[4];
    double   f64[2];
    uint32_t u32[4];
    uint64_t u64[2];
    int32_t  i32[4];
    int64_t  i64[2];
    uint8_t  u8[16];
    /* The narrow lanes the packed-integer ops work in. A 32-bit target never
     * needed these because its compiler had x87 to convert with; a Win64 one
     * has only SSE, so pack/unpack/shift of bytes and words is everywhere. */
    int8_t   i8[16];
    uint16_t u16[8];
    int16_t  i16[8];
} XMM;

typedef struct {
    /* The sixteen general-purpose registers, in Intel encoding order so that
     * a register number from a REX-extended ModRM indexes this directly. */
    uint64_t rax, rcx, rdx, rbx, rsp, rbp, rsi, rdi;
    uint64_t r8, r9, r10, r11, r12, r13, r14, r15;
    uint64_t rip;
    /* Flags as discrete 0/1 bytes, as in the 32-bit runtime. */
    uint64_t cf, zf, sf, of, pf, af;
    XMM      xmm[16];
    /* x2ios: upper 128 bits of ymm0-15.  Legacy SSE writes leave this
     * untouched (that is the architectural rule: without VEX the upper half
     * survives); every VEX.128 destination store clears it. */
    XMM      xmm_hi[16];
    /* x2ios: MMX registers.  Real hardware aliases mm0-7 with x87 st(0-7),
     * which this runtime does not model at all; Unity's own CRT uses MMX for
     * strlen/memcmp, so the registers are carried separately and no code in
     * this image mixes the two files. */
    uint64_t mm[8];
    uint32_t mxcsr;
} CPU;

/* ---- partial register access ----
 *
 * The asymmetry below is the whole point of this header. Reads are plain
 * truncations; it is the WRITES that differ by width:
 *
 *   SET32  zeroes bits 63:32          (x86-64 rule, and the common case)
 *   SET16  preserves bits 63:16
 *   SET8L  preserves bits 63:8
 *   SET8H  preserves everything but bits 15:8
 *
 * Getting SET32 wrong does not fault. It leaves stale high bits in a register
 * that the next `lea`/`add` folds into an address, and the resulting pointer is
 * wrong by a multiple of 4 GB - which on Windows is an access violation a long
 * way from the instruction that caused it.
 */
#define R8L(r)        ((uint8_t)(r))
#define R8H(r)        ((uint8_t)((r) >> 8))
#define R16(r)        ((uint16_t)(r))
#define R32(r)        ((uint32_t)(r))
#define R64(r)        ((uint64_t)(r))

#define SET8L(r, v)   ((r) = ((r) & ~(uint64_t)0xFFu) | (uint64_t)(uint8_t)(v))
#define SET8H(r, v)   ((r) = ((r) & ~(uint64_t)0xFF00u) | ((uint64_t)(uint8_t)(v) << 8))
#define SET16(r, v)   ((r) = ((r) & ~(uint64_t)0xFFFFu) | (uint64_t)(uint16_t)(v))
#define SET32(r, v)   ((r) = (uint64_t)(uint32_t)(v))      /* zero-extends! */
#define SET64(r, v)   ((r) = (uint64_t)(v))

/* ---- memory access: a register holds a real 64-bit address ---- */
#ifdef X2_PORTABLE_SEG
#include "x2_memory.h"
#else
static inline uint8_t  rd8 (uint64_t a) { return *(uint8_t  *)(uintptr_t)a; }
static inline uint16_t rd16(uint64_t a) { return *(uint16_t *)(uintptr_t)a; }
static inline uint32_t rd32(uint64_t a) { return *(uint32_t *)(uintptr_t)a; }
static inline uint64_t rd64(uint64_t a) { return *(uint64_t *)(uintptr_t)a; }
static inline void wr8 (uint64_t a, uint8_t  v) { *(uint8_t  *)(uintptr_t)a = v; }
static inline void wr16(uint64_t a, uint16_t v) { *(uint16_t *)(uintptr_t)a = v; }
static inline void wr32(uint64_t a, uint32_t v) { *(uint32_t *)(uintptr_t)a = v; }
static inline void wr64(uint64_t a, uint64_t v) { *(uint64_t *)(uintptr_t)a = v; }
#endif

/* XMM moves share the scalar guest-memory ordering path. Two 64-bit lanes
 * preserve unaligned addressing without claiming 128-bit atomicity. */
static inline void rd128(uint64_t a, XMM *d) { d->u64[0] = rd64(a); d->u64[1] = rd64(a + 8); }
static inline void wr128(uint64_t a, const XMM *s) { wr64(a, s->u64[0]); wr64(a + 8, s->u64[1]); }
static inline void rd256(uint64_t a, XMM *lo, XMM *hi) { rd128(a, lo); rd128(a + 16, hi); }
static inline void wr256(uint64_t a, const XMM *lo, const XMM *hi)
{
    wr128(a, lo); wr128(a + 16, hi);
}

/* ---- gs: the TEB ----
 * The only segment in long mode with a base that addresses anything. Thread
 * information block accesses (stack limits, TLS, the SEH chain) come through
 * it and nothing else does. */
#if defined(_MSC_VER) && !defined(X2_PORTABLE_SEG)
static inline uint64_t rd_gs64(uint64_t off) { return __readgsqword((unsigned long)off); }
static inline uint32_t rd_gs32(uint64_t off) { return __readgsdword((unsigned long)off); }
static inline void wr_gs64(uint64_t off, uint64_t v) { __writegsqword((unsigned long)off, v); }
static inline void wr_gs32(uint64_t off, uint32_t v) { __writegsdword((unsigned long)off, v); }
#else
/* x2ios: 没有 gs 段的主机（arm64）上，TEB 是运行时为每个 guest 线程分配的一块内存 */
extern uint8_t *x2_guest_teb(void);
static inline uint64_t rd_gs64(uint64_t off) { uint64_t v; memcpy(&v, x2_guest_teb() + off, 8); return v; }
static inline uint32_t rd_gs32(uint64_t off) { uint32_t v; memcpy(&v, x2_guest_teb() + off, 4); return v; }
static inline void wr_gs64(uint64_t off, uint64_t v) { memcpy(x2_guest_teb() + off, &v, 8); }
static inline void wr_gs32(uint64_t off, uint32_t v) { memcpy(x2_guest_teb() + off, &v, 4); }
#endif

/* ---- atomics ---- */
#if defined(_MSC_VER)
static inline uint32_t atomic_xadd32(uint64_t a, uint32_t v) {
    return (uint32_t)_InterlockedExchangeAdd((volatile long *)(uintptr_t)a, (long)v);
}
static inline uint64_t atomic_xadd64(uint64_t a, uint64_t v) {
    return (uint64_t)_InterlockedExchangeAdd64((volatile __int64 *)(uintptr_t)a, (__int64)v);
}
static inline uint32_t atomic_cmpxchg32(uint64_t a, uint32_t cmp, uint32_t nv) {
    return (uint32_t)_InterlockedCompareExchange((volatile long *)(uintptr_t)a, (long)nv, (long)cmp);
}
static inline uint64_t atomic_cmpxchg64(uint64_t a, uint64_t cmp, uint64_t nv) {
    return (uint64_t)_InterlockedCompareExchange64((volatile __int64 *)(uintptr_t)a,
                                                   (__int64)nv, (__int64)cmp);
}
static inline uint32_t atomic_xchg32(uint64_t a, uint32_t v) {
    return (uint32_t)_InterlockedExchange((volatile long *)(uintptr_t)a, (long)v);
}
static inline uint64_t atomic_xchg64(uint64_t a, uint64_t v) {
    return (uint64_t)_InterlockedExchange64((volatile __int64 *)(uintptr_t)a, (__int64)v);
}
#else
static inline uint32_t atomic_xadd32(uint64_t a, uint32_t v) {
    return __sync_fetch_and_add((volatile uint32_t *)(uintptr_t)a, v);
}
static inline uint64_t atomic_xadd64(uint64_t a, uint64_t v) {
    return __sync_fetch_and_add((volatile uint64_t *)(uintptr_t)a, v);
}
static inline uint32_t atomic_cmpxchg32(uint64_t a, uint32_t cmp, uint32_t nv) {
    return __sync_val_compare_and_swap((volatile uint32_t *)(uintptr_t)a, cmp, nv);
}
static inline uint64_t atomic_cmpxchg64(uint64_t a, uint64_t cmp, uint64_t nv) {
    return __sync_val_compare_and_swap((volatile uint64_t *)(uintptr_t)a, cmp, nv);
}
static inline uint32_t atomic_xchg32(uint64_t a, uint32_t v) {
    return __sync_lock_test_and_set((volatile uint32_t *)(uintptr_t)a, v);
}
static inline uint64_t atomic_xchg64(uint64_t a, uint64_t v) {
    return __sync_lock_test_and_set((volatile uint64_t *)(uintptr_t)a, v);
}
#endif

/* ---- RFLAGS pack/unpack (modelled bits only) ---- */
/* x2ios: narrow CAS for lock-prefixed byte/word read-modify-writes */
#if defined(_MSC_VER)
static inline uint8_t atomic_cmpxchg8(uint64_t a, uint8_t cmp, uint8_t nv) {
    return (uint8_t)_InterlockedCompareExchange8((volatile char *)(uintptr_t)a, (char)nv, (char)cmp);
}
static inline uint16_t atomic_cmpxchg16(uint64_t a, uint16_t cmp, uint16_t nv) {
    return (uint16_t)_InterlockedCompareExchange16((volatile short *)(uintptr_t)a, (short)nv, (short)cmp);
}
#else
static inline uint8_t atomic_cmpxchg8(uint64_t a, uint8_t cmp, uint8_t nv) {
    return __sync_val_compare_and_swap((volatile uint8_t *)(uintptr_t)a, cmp, nv);
}
static inline uint16_t atomic_cmpxchg16(uint64_t a, uint16_t cmp, uint16_t nv) {
    return __sync_val_compare_and_swap((volatile uint16_t *)(uintptr_t)a, cmp, nv);
}
#endif

static inline uint64_t eflags_pack(CPU *c) {
    return 0x202u | (c->cf) | (c->pf << 2) | (c->af << 4) |
           (c->zf << 6) | (c->sf << 7) | (c->of << 11);
}
static inline void eflags_unpack(CPU *c, uint64_t v) {
    c->cf = v & 1; c->pf = (v >> 2) & 1; c->af = (v >> 4) & 1;
    c->zf = (v >> 6) & 1; c->sf = (v >> 7) & 1; c->of = (v >> 11) & 1;
}

/* ---- stack ----
 * RSP is a real address. Long mode has no SS base, so unlike the 32-bit header
 * there is no STACK_BASE hook to leave open. */
static inline void push64(CPU *c, uint64_t v) { c->rsp -= 8; wr64(c->rsp, v); }
static inline uint64_t pop64(CPU *c) { uint64_t v = rd64(c->rsp); c->rsp += 8; return v; }

/* ---- cpuid ----
 * Forwarded to the host, which is the same architecture: the guest is asking
 * what this CPU can do, and the lifted code will run on this CPU. Making up an
 * answer would either hide SSE levels the host has or promise ones it does
 * not. */
static inline void do_cpuid(CPU *c)
{
    int r[4] = { 0, 0, 0, 0 };
#if defined(_MSC_VER) && !defined(X2_PORTABLE_SEG)
    __cpuidex(r, (int)(uint32_t)c->rax, (int)(uint32_t)c->rcx);
#else
    extern void x2_cpuid(int r[4], uint32_t leaf, uint32_t subleaf);
    x2_cpuid(r, (uint32_t)c->rax, (uint32_t)c->rcx);
#endif
    SET32(c->rax, (uint32_t)r[0]);
    SET32(c->rbx, (uint32_t)r[1]);
    SET32(c->rcx, (uint32_t)r[2]);
    SET32(c->rdx, (uint32_t)r[3]);
}

#ifndef RECOMP_TODO
#define RECOMP_TODO(va, text) abort()
#endif

/* ---- absolute image references ----
 * A 64-bit PE is built to relocate and this one has a .reloc, but it asks for
 * 0x140000000 and the runtime reserves that range before anything else can take
 * it, so the delta is normally 0. GVA stays because "normally" is not "always":
 * a host with a conflicting reservation loads it elsewhere, and then every
 * RIP-relative address the lifter resolved statically needs the same shift. */
extern int64_t g_image_delta;   /* live_base - PE ImageBase */
#define GVA(abs) ((uint64_t)((int64_t)(abs) + g_image_delta))

/* ---- flag helpers ----
 *
 * Width-generic, because x86-64 operands come in four sizes and writing four
 * copies of each was how the 32-bit runtime grew its longest functions. `sz` is
 * in bytes and is always a compile-time constant at the call site, so the shifts
 * fold away.
 */
static inline uint64_t mask_sz(int sz) {
    return sz == 8 ? ~(uint64_t)0 : (((uint64_t)1 << (sz * 8)) - 1);
}
static inline uint64_t signbit_sz(int sz) { return (uint64_t)1 << (sz * 8 - 1); }

static inline uint32_t parity8(uint8_t v) {
    v ^= v >> 4; v ^= v >> 2; v ^= v >> 1; return (~v) & 1;
}

/* logical ops (AND/OR/XOR/TEST): CF=OF=0 */
static inline uint64_t flags_logicz(CPU *c, uint64_t r, int sz) {
    r &= mask_sz(sz);
    c->cf = 0; c->of = 0;
    c->sf = (r & signbit_sz(sz)) ? 1 : 0;
    c->zf = (r == 0);
    c->pf = parity8((uint8_t)r);
    return r;
}

static inline uint64_t flags_add(CPU *c, uint64_t a, uint64_t b, int sz) {
    uint64_t m = mask_sz(sz), sb = signbit_sz(sz);
    a &= m; b &= m;
    uint64_t r = (a + b) & m;
    c->cf = (r < a);
    c->zf = (r == 0);
    c->sf = (r & sb) ? 1 : 0;
    c->of = ((~(a ^ b) & (a ^ r)) & sb) ? 1 : 0;
    c->af = ((a ^ b ^ r) >> 4) & 1;
    c->pf = parity8((uint8_t)r);
    return r;
}

static inline uint64_t flags_sub(CPU *c, uint64_t a, uint64_t b, int sz) {
    uint64_t m = mask_sz(sz), sb = signbit_sz(sz);
    a &= m; b &= m;
    uint64_t r = (a - b) & m;
    c->cf = (a < b);
    c->zf = (r == 0);
    c->sf = (r & sb) ? 1 : 0;
    c->of = (((a ^ b) & (a ^ r)) & sb) ? 1 : 0;
    c->af = ((a ^ b ^ r) >> 4) & 1;
    c->pf = parity8((uint8_t)r);
    return r;
}

static inline uint64_t flags_adc(CPU *c, uint64_t a, uint64_t b, int sz) {
    uint64_t m = mask_sz(sz), sb = signbit_sz(sz), cin = c->cf;
    a &= m; b &= m;
    uint64_t r = (a + b + cin) & m;
    c->cf = cin ? (r <= a) : (r < a);
    c->zf = (r == 0);
    c->sf = (r & sb) ? 1 : 0;
    c->of = ((~(a ^ b) & (a ^ r)) & sb) ? 1 : 0;
    c->af = ((a ^ b ^ r) >> 4) & 1;
    c->pf = parity8((uint8_t)r);
    return r;
}

static inline uint64_t flags_sbb(CPU *c, uint64_t a, uint64_t b, int sz) {
    uint64_t m = mask_sz(sz), sb = signbit_sz(sz), cin = c->cf;
    a &= m; b &= m;
    uint64_t r = (a - b - cin) & m;
    c->cf = cin ? (a <= b) : (a < b);
    c->zf = (r == 0);
    c->sf = (r & sb) ? 1 : 0;
    c->of = (((a ^ b) & (a ^ r)) & sb) ? 1 : 0;
    c->af = ((a ^ b ^ r) >> 4) & 1;
    c->pf = parity8((uint8_t)r);
    return r;
}

/* inc/dec leave CF alone - the one thing that makes them not `add 1`. */
static inline uint64_t flags_incs(CPU *c, uint64_t a, int sz) {
    uint64_t keep = c->cf, r = flags_add(c, a, 1, sz); c->cf = keep; return r;
}
static inline uint64_t flags_decs(CPU *c, uint64_t a, int sz) {
    uint64_t keep = c->cf, r = flags_sub(c, a, 1, sz); c->cf = keep; return r;
}

/* ---- shifts ----
 * The count is masked to 6 bits for 64-bit operands and 5 bits otherwise, which
 * is the hardware rule and not the same as C's. A count of 0 leaves every flag
 * untouched.
 *
 * OF is defined ONLY for a count of 1. For any other count the manual leaves it
 * undefined, and both Intel and AMD leave it clear - which is what difftest64
 * measures against the real CPU. Setting it unconditionally from the operand's
 * sign bit, as the obvious reading of the manual's count-of-1 rule invites,
 * disagrees with the hardware on every multi-bit shift. */
static inline uint64_t op_shl(CPU *c, uint64_t v, uint64_t n, int sz) {
    n &= (sz == 8) ? 63 : 31;
    if (!n) return v & mask_sz(sz);
    uint64_t m = mask_sz(sz), sb = signbit_sz(sz);
    v &= m;
    uint64_t r = (v << n) & m;
    c->cf = (n <= sz * 8) ? ((v >> (sz * 8 - n)) & 1) : 0;
    /* SHL computes OF for EVERY count, unlike SHR which clears it for counts
     * above one. The manual defines OF only for a count of 1 in both cases, so
     * the difference is invisible in the spec and measurable on the CPU -
     * difftest64 caught it going both ways in one run. */
    c->of = (((r & sb) ? 1u : 0u) ^ (uint32_t)c->cf);
    c->zf = (r == 0); c->sf = (r & sb) ? 1 : 0; c->pf = parity8((uint8_t)r);
    return r;
}
static inline uint64_t op_shr(CPU *c, uint64_t v, uint64_t n, int sz) {
    n &= (sz == 8) ? 63 : 31;
    if (!n) return v & mask_sz(sz);
    uint64_t m = mask_sz(sz), sb = signbit_sz(sz);
    v &= m;
    uint64_t r = v >> n;
    c->cf = (v >> (n - 1)) & 1;
    c->of = (n == 1) ? ((v & sb) ? 1 : 0) : 0;
    c->zf = (r == 0); c->sf = (r & sb) ? 1 : 0; c->pf = parity8((uint8_t)r);
    return r;
}
static inline uint64_t op_sar(CPU *c, uint64_t v, uint64_t n, int sz) {
    n &= (sz == 8) ? 63 : 31;
    if (!n) return v & mask_sz(sz);
    uint64_t m = mask_sz(sz), sb = signbit_sz(sz);
    v &= m;
    /* sign-extend to 64, shift arithmetically, mask back */
    int64_t sv = (int64_t)(v | ((v & sb) ? ~m : 0));
    uint64_t r = ((uint64_t)(sv >> n)) & m;
    c->cf = (uint64_t)(sv >> (n - 1)) & 1;
    c->of = 0;
    c->zf = (r == 0); c->sf = (r & sb) ? 1 : 0; c->pf = parity8((uint8_t)r);
    return r;
}
static inline uint64_t op_rol(CPU *c, uint64_t v, uint64_t n, int sz) {
    int w = sz * 8;
    n &= (sz == 8) ? 63 : 31;
    n %= w;
    uint64_t m = mask_sz(sz);
    v &= m;
    if (!n) return v;
    uint64_t r = ((v << n) | (v >> (w - n))) & m;
    c->cf = r & 1;
    /* Computed for every count, as SHL does. Only SHR clears it. */
    c->of = (uint32_t)(((r & signbit_sz(sz)) ? 1u : 0u) ^ (uint32_t)c->cf);
    return r;
}
static inline uint64_t op_ror(CPU *c, uint64_t v, uint64_t n, int sz) {
    int w = sz * 8;
    n &= (sz == 8) ? 63 : 31;
    n %= w;
    uint64_t m = mask_sz(sz);
    v &= m;
    if (!n) return v;
    uint64_t r = ((v >> n) | (v << (w - n))) & m;
    c->cf = (r & signbit_sz(sz)) ? 1 : 0;
    /* ROR's OF is the XOR of the result's top two bits, for every count. */
    c->of = (((r >> (w - 1)) ^ (r >> (w - 2))) & 1) ? 1 : 0;
    return r;
}
/* RCL/RCR rotate through CF: the count is masked as for the other rotates,
 * and the 8/16-bit forms rotate a (w+1)-bit value, so they reduce it mod
 * w+1. A zero count changes nothing. OF uses the count-1 definition (RCL:
 * result MSB xor new CF; RCR: original MSB xor original CF) for every count. */
static inline uint64_t op_rcl(CPU *c, uint64_t v, uint64_t n, int sz) {
    int w = sz * 8;
    n &= (sz == 8) ? 63 : 31;
    if (sz < 4) n %= (uint64_t)(w + 1);
    uint64_t m = mask_sz(sz), cf = c->cf & 1;
    v &= m;
    if (!n) return v;
    for (uint64_t i = 0; i < n; i++) {
        uint64_t out = (v >> (w - 1)) & 1;
        v = ((v << 1) | cf) & m;
        cf = out;
    }
    c->cf = cf ? 1 : 0;
    c->of = (((v >> (w - 1)) & 1) ^ cf) ? 1 : 0;
    return v;
}
static inline uint64_t op_rcr(CPU *c, uint64_t v, uint64_t n, int sz) {
    int w = sz * 8;
    n &= (sz == 8) ? 63 : 31;
    if (sz < 4) n %= (uint64_t)(w + 1);
    uint64_t m = mask_sz(sz), cf = c->cf & 1;
    v &= m;
    if (!n) return v;
    c->of = (((v >> (w - 1)) & 1) ^ cf) ? 1 : 0;
    for (uint64_t i = 0; i < n; i++) {
        uint64_t out = v & 1;
        v = (v >> 1) | (cf << (w - 1));
        cf = out;
    }
    c->cf = cf ? 1 : 0;
    return v;
}
/* DIV/IDIV r/m64 divide RDX:RAX. Compilers set RDX to the zero or sign
 * extension of RAX first, which is the fast path; a genuine 128-bit dividend
 * uses the host's 128/64 division. A quotient that does not fit is #DE on
 * x86 and stops here; a zero divisor behaves as the host division does. */
static inline void op_div64(CPU *c, uint64_t d, uint64_t va) {
    if (!d) { RECOMP_TODO(va, "div: divide by zero (#DE)"); return; }
    if (!c->rdx) { uint64_t n = c->rax; c->rax = n / d; c->rdx = n % d; return; }
    if (c->rdx >= d) { RECOMP_TODO(va, "div: quotient overflow (#DE)"); return; }
#if defined(_MSC_VER) && !defined(__clang__)
    uint64_t r, q = _udiv128(c->rdx, c->rax, d, &r);
#else
    unsigned __int128 n = ((unsigned __int128)c->rdx << 64) | c->rax;
    uint64_t q = (uint64_t)(n / d), r = (uint64_t)(n % d);
#endif
    c->rax = q; c->rdx = r;
}
static inline void op_idiv64(CPU *c, int64_t d, uint64_t va) {
    if (!d) { RECOMP_TODO(va, "idiv: divide by zero (#DE)"); return; }
    int64_t lo = (int64_t)c->rax;
    if (c->rdx == (lo < 0 ? ~(uint64_t)0 : 0)) { c->rax = (uint64_t)(lo / d); c->rdx = (uint64_t)(lo % d); return; }
#if defined(_MSC_VER) && !defined(__clang__)
    /* Magnitudes through _udiv128, then the x86 signs: the quotient's is the
     * xor of both, the remainder's follows the dividend. */
    int neg = (int64_t)c->rdx < 0;
    uint64_t hi = c->rdx, lo2 = c->rax;
    if (neg) { lo2 = ~lo2 + 1; hi = ~hi + (lo2 == 0); }
    uint64_t dmag = d < 0 ? (uint64_t)0 - (uint64_t)d : (uint64_t)d, rmag;
    if (hi >= dmag) { RECOMP_TODO(va, "idiv: quotient overflow (#DE)"); return; }
    uint64_t qmag = _udiv128(hi, lo2, dmag, &rmag);
    int qneg = neg ^ (d < 0);
    if (qmag > (qneg ? (uint64_t)1 << 63 : (uint64_t)INT64_MAX)) { RECOMP_TODO(va, "idiv: quotient overflow (#DE)"); return; }
    int64_t q = (int64_t)(qneg ? (uint64_t)0 - qmag : qmag), r = (int64_t)(neg ? (uint64_t)0 - rmag : rmag);
#else
    __int128 n = (__int128)(((unsigned __int128)c->rdx << 64) | c->rax);
    __int128 q128 = n / d;
    if (q128 > INT64_MAX || q128 < INT64_MIN) { RECOMP_TODO(va, "idiv: quotient overflow (#DE)"); return; }
    int64_t q = (int64_t)q128, r = (int64_t)(n % d);
#endif
    c->rax = (uint64_t)q; c->rdx = (uint64_t)r;
}
static inline uint64_t op_shld(CPU *c, uint64_t d, uint64_t s, uint64_t n, int sz) {
    int w = sz * 8;
    n &= (sz == 8) ? 63 : 31;
    if (!n || n >= (uint64_t)w) return d & mask_sz(sz);
    uint64_t m = mask_sz(sz);
    d &= m; s &= m;
    uint64_t r = ((d << n) | (s >> (w - n))) & m;
    c->cf = (d >> (w - n)) & 1;
    c->zf = (r == 0); c->sf = (r & signbit_sz(sz)) ? 1 : 0; c->pf = parity8((uint8_t)r);
    return r;
}
static inline uint64_t op_shrd(CPU *c, uint64_t d, uint64_t s, uint64_t n, int sz) {
    int w = sz * 8;
    n &= (sz == 8) ? 63 : 31;
    if (!n || n >= (uint64_t)w) return d & mask_sz(sz);
    uint64_t m = mask_sz(sz);
    d &= m; s &= m;
    uint64_t r = ((d >> n) | (s << (w - n))) & m;
    c->cf = (d >> (n - 1)) & 1;
    c->zf = (r == 0); c->sf = (r & signbit_sz(sz)) ? 1 : 0; c->pf = parity8((uint8_t)r);
    return r;
}

/* ---- 64x64 -> 128 multiply ----
 *
 * MUL and IMUL with a 64-bit operand put a 128-bit product in RDX:RAX, and C
 * has no such type portably. MSVC has the intrinsics, GCC and Clang have
 * __int128; the fallback is the schoolbook split, which is what the other two
 * compile to anyway.
 *
 * The signed version is the unsigned one with a correction: interpreting a
 * negative operand as unsigned adds 2^64 times the other operand, so subtract
 * that back out of the high half. Doing it this way rather than negating the
 * operands avoids the INT64_MIN special case that trips the obvious version.
 */
static inline uint64_t mulu64_128(uint64_t a, uint64_t b, uint64_t *hi) {
#if defined(_MSC_VER) && defined(_M_X64)
    return _umul128(a, b, hi);
#elif defined(__SIZEOF_INT128__)
    unsigned __int128 p = (unsigned __int128)a * b;
    *hi = (uint64_t)(p >> 64);
    return (uint64_t)p;
#else
    uint64_t al = (uint32_t)a, ah = a >> 32;
    uint64_t bl = (uint32_t)b, bh = b >> 32;
    uint64_t ll = al * bl, lh = al * bh, hl = ah * bl, hh = ah * bh;
    uint64_t mid = (ll >> 32) + (uint32_t)lh + (uint32_t)hl;
    *hi = hh + (lh >> 32) + (hl >> 32) + (mid >> 32);
    return (mid << 32) | (uint32_t)ll;
#endif
}

static inline uint64_t muls64_128(int64_t a, int64_t b, uint64_t *hi) {
#if defined(_MSC_VER) && defined(_M_X64)
    __int64 h;
    uint64_t lo = (uint64_t)_mul128(a, b, &h);
    *hi = (uint64_t)h;
    return lo;
#elif defined(__SIZEOF_INT128__)
    __int128 p = (__int128)a * b;
    *hi = (uint64_t)((unsigned __int128)p >> 64);
    return (uint64_t)p;
#else
    uint64_t h;
    uint64_t lo = mulu64_128((uint64_t)a, (uint64_t)b, &h);
    if (a < 0) h -= (uint64_t)b;
    if (b < 0) h -= (uint64_t)a;
    *hi = h;
    return lo;
#endif
}

/* ---- bit test family ---- */
static inline uint64_t op_bt(CPU *c, uint64_t v, uint64_t n, int sz) {
    n &= (sz == 8) ? 63 : 31;
    c->cf = (v >> n) & 1;
    return v;
}
static inline uint64_t op_bts(CPU *c, uint64_t v, uint64_t n, int sz) {
    n &= (sz == 8) ? 63 : 31; c->cf = (v >> n) & 1;
    return (v | ((uint64_t)1 << n)) & mask_sz(sz);
}
static inline uint64_t op_btr(CPU *c, uint64_t v, uint64_t n, int sz) {
    n &= (sz == 8) ? 63 : 31; c->cf = (v >> n) & 1;
    return (v & ~((uint64_t)1 << n)) & mask_sz(sz);
}
static inline uint64_t op_btc(CPU *c, uint64_t v, uint64_t n, int sz) {
    n &= (sz == 8) ? 63 : 31; c->cf = (v >> n) & 1;
    return (v ^ ((uint64_t)1 << n)) & mask_sz(sz);
}
/* bsf/bsr leave the destination UNCHANGED when the source is zero, which is
 * why these take the old value rather than returning a sentinel.
 *
 * Only ZF is architecturally defined; CF, OF, SF, AF and PF are undefined. Both
 * Intel and AMD clear them, which is what difftest64 measures, and leaving them
 * at whatever the previous instruction set produces a visible divergence from
 * the hardware for no benefit. Undefined means a correct program cannot depend
 * on the value - it does not mean any value is as good for a recompiler trying
 * to reproduce a specific machine. */
static inline void bitscan_undef_flags(CPU *c) {
    c->cf = 0; c->of = 0; c->sf = 0; c->af = 0; c->pf = 0;
}
static inline uint64_t op_bsf(CPU *c, uint64_t old, uint64_t v, int sz) {
    v &= mask_sz(sz);
    bitscan_undef_flags(c);
    if (!v) { c->zf = 1; return old; }
    c->zf = 0;
    uint64_t i = 0; while (!((v >> i) & 1)) i++;
    return i;
}
static inline uint64_t op_bsr(CPU *c, uint64_t old, uint64_t v, int sz) {
    v &= mask_sz(sz);
    bitscan_undef_flags(c);
    if (!v) { c->zf = 1; return old; }
    c->zf = 0;
    uint64_t i = sz * 8 - 1; while (!((v >> i) & 1)) i--;
    return i;
}

/* ---- SSE memory operands ----
 * Ordered scalar helpers below also support unaligned operands (movups
 * exists for a reason), and on x64 the compiler emits movups far more often
 * than on x86 because it no longer has the x87 stack to fall back on. */
static inline float  rdss(uint64_t a) { uint32_t b = rd32(a); float f; memcpy(&f, &b, 4); return f; }
static inline double rdsd(uint64_t a) { uint64_t b = rd64(a); double d; memcpy(&d, &b, 8); return d; }
static inline XMM    rdxm(uint64_t a) { XMM x; rd128(a, &x); return x; }
static inline float  rdf32(uint64_t a) { return rdss(a); }
static inline void   wrss(uint64_t a, float  v) { uint32_t b; memcpy(&b, &v, 4); wr32(a, b); }
static inline void   wrsd(uint64_t a, double v) { uint64_t b; memcpy(&b, &v, 8); wr64(a, b); }
static inline void   wrxm(uint64_t a, XMM    v) { wr128(a, &v); }

/* MOVSS/MOVSD from memory zero the rest of the register; the register-to-
 * register forms leave the high lanes alone. Named helpers because getting it
 * backwards is invisible until something reads the high lanes. */
static inline void sse_load_ss(XMM *d, float  v) { d->u64[0] = 0; d->u64[1] = 0; d->f32[0] = v; }
static inline void sse_load_sd(XMM *d, double v) { d->u64[0] = 0; d->u64[1] = 0; d->f64[0] = v; }

/* UCOMISS/COMISS/UCOMISD/COMISD: the result lands in ZF/PF/CF and clears
 * OF/SF/AF. An unordered compare - either operand NaN - sets all three, which
 * is what makes `ucomiss; jp` a NaN test. The flags are the UNSIGNED set: a
 * compiler emits `ja`/`jbe` after a float compare, never `jg`/`jle`. */
static inline void sse_compare(CPU *c, double a, double b) {
    c->of = 0; c->sf = 0; c->af = 0;
    if (a != a || b != b) { c->zf = 1; c->pf = 1; c->cf = 1; }   /* unordered */
    else                  { c->zf = (a == b); c->pf = 0; c->cf = (a < b); }
}

/* MINSS/MAXSS are not fmin/fmax. The manual defines them as
 *     if (dst OP src) then dst else src
 * and that "else src" is load-bearing when the operands are equal (so
 * min(+0,-0) is -0 but min(-0,+0) is +0) and when either is NaN, where the
 * comparison is false and the SECOND operand wins. In this exact shape C's
 * "any compare with NaN is false" rule delivers both for free. */
static inline float  sse_minf(float  d, float  s) { return (d < s) ? d : s; }
static inline float  sse_maxf(float  d, float  s) { return (d > s) ? d : s; }
static inline double sse_mind(double d, double s) { return (d < s) ? d : s; }
static inline double sse_maxd(double d, double s) { return (d > s) ? d : s; }

/* CVTTSS2SI and friends yield "integer indefinite" when the source does not
 * fit, where the equivalent C cast is undefined behaviour and may trap. x64
 * adds the 64-bit destination forms, which the 32-bit runtime has no need of:
 * `cvttss2si rax, xmm0` is how a compiler converts a float to a size_t. */
static inline int32_t sse_cvtt_i32(double v) {
    return (v >= -2147483648.0 && v < 2147483648.0) ? (int32_t)v : (int32_t)0x80000000;
}
static inline int64_t sse_cvtt_i64(double v) {
    return (v >= -9223372036854775808.0 && v < 9223372036854775808.0)
           ? (int64_t)v : (int64_t)0x8000000000000000LL;
}

/* RCPPS/RSQRTSS are ~12-bit approximations on hardware. Computing them exactly
 * is the safer error: code that uses them feeds the result to a Newton step or
 * to a normalise, and a MORE accurate input never makes that worse. Matching
 * the hardware's exact error would mean reproducing a lookup table per stepping.
 *
 * The denormal flush is NOT an approximation and is not optional. These four
 * instructions treat a denormal input as a zero of the same sign regardless of
 * MXCSR.DAZ - it is in their specification, not a mode - so a denormal input
 * yields an infinity, where computing in C yields a large finite number.
 * difftest64 caught exactly that: native +Inf against a lifted 0x60B5054D. */
static inline float sse_flush_denormal(float v) {
    /* 0x00800000 is the smallest normal; anything below it with a zero exponent
     * is a denormal. Compared as bits to avoid the host's own FTZ affecting it. */
    uint32_t b; memcpy(&b, &v, 4);
    if ((b & 0x7F800000u) == 0) { b &= 0x80000000u; memcpy(&v, &b, 4); }
    return v;
}
/* The flush applies to the RESULT as well as the operand: a reciprocal small
 * enough to land in the denormal range comes back as a signed zero, not as a
 * denormal. difftest64 found this one lane at a time - `rcpps` where three
 * lanes agreed within the estimate's tolerance and the fourth was native
 * 0x00000000 against a lifted 0x002FF8A1. */
static inline float sse_rcp(float v) {
    return sse_flush_denormal(1.0f / sse_flush_denormal(v));
}
static inline float sse_rsqrt(float v) {
    return sse_flush_denormal(1.0f / sqrtf(sse_flush_denormal(v)));
}

/* MOVMSKPS gathers the four sign bits into the low four bits of a GPR. */
static inline uint32_t sse_movmskps(const XMM *x) {
    return ((x->u32[0] >> 31) & 1) | (((x->u32[1] >> 31) & 1) << 1) |
           (((x->u32[2] >> 31) & 1) << 2) | (((x->u32[3] >> 31) & 1) << 3);
}
static inline uint32_t sse_movmskpd(const XMM *x) {
    return (uint32_t)((x->u64[0] >> 63) & 1) | (uint32_t)(((x->u64[1] >> 63) & 1) << 1);
}


/* ROUNDSS/ROUNDSD/ROUNDPS/ROUNDPD rounding mode.
 *
 * imm8[1:0]: 0 nearest (ties to even), 1 down, 2 up, 3 truncate.
 * imm8[3] says "use MXCSR's RC instead"; the lifter passes the MXCSR RC bits
 * in that case, so the mode argument is already the effective one here.
 * imm8[2] only suppresses the precision exception, which this runtime does
 * not raise. */
static inline double x2_round(double v, unsigned mode)
{
    switch (mode & 3) {
    case 0: return nearbyint(v);
    case 1: return floor(v);
    case 2: return ceil(v);
    default: return trunc(v);
    }
}

/* ---- x2ios: SSE4.1 / SSE4.2 / AES-NI ---------------------------------- *
 *
 * Unity's own CRT and its SIMD scan loops use these, so they are on the very
 * early startup path.  Each one is written as a helper here rather than in the
 * generated code because the unrolled form would be enormous (PCMPISTRI and
 * AESENC are loops over sixteen bytes).
 */

/* PMOVMSKB: the sign bit of each of the sixteen bytes, in encoding order. */
static inline uint32_t sse_pmovmskb(const XMM *x)
{
    uint32_t m = 0;
    int i;
    for (i = 0; i < 16; i++) m |= (uint32_t)(x->u8[i] >> 7) << i;
    return m;
}

/* MPSADBW xmm1, xmm2/m128, imm8.
 *
 * The operand selection is measured, not recalled (build/_simd_truth.c):
 * imm8[2] picks A's base offset (0 or 4), imm8[1:0]*4 picks B's base offset,
 * imm8[7:3] are ignored, and result word w is the 4-byte SAD of A starting at
 * a_off + w against B starting at b_off. */
static inline void x2_mpsadbw(XMM *d, const XMM *a, const XMM *b, unsigned imm)
{
    unsigned a_off = (imm & 4) ? 4 : 0, b_off = (imm & 3) * 4;
    int w, k;
    for (w = 0; w < 8; w++) {
        unsigned s = 0;
        for (k = 0; k < 4; k++) {
            int t = (int)a->u8[a_off + w + k] - (int)b->u8[b_off + k];
            s += (unsigned)(t < 0 ? -t : t);
        }
        d->u16[w] = (uint16_t)s;
    }
}

/* AES round primitives.  Byte order is the AES-NI convention, byte 4*col+row,
 * so ShiftRows moves row r by r columns and MixColumns works on 4-byte
 * columns. */
static const uint8_t x2_aes_sbox[256] = {
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5,
    0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0,
    0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC,
    0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A,
    0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0,
    0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B,
    0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85,
    0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5,
    0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17,
    0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88,
    0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C,
    0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9,
    0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6,
    0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E,
    0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94,
    0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68,
    0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
};

static inline uint8_t x2_aes_xtime(uint8_t v)
{
    return (uint8_t)((uint8_t)(v << 1) ^ (uint8_t)((v >> 7) * 0x1B));
}

/* SubBytes followed by ShiftRows. */
static inline void x2_aes_sub_shift(XMM *s)
{
    XMM t = *s;
    int r, c;
    for (int i = 0; i < 16; i++) t.u8[i] = x2_aes_sbox[s->u8[i]];
    for (r = 0; r < 4; r++)
        for (c = 0; c < 4; c++)
            s->u8[4 * c + r] = t.u8[4 * ((c + r) & 3) + r];
}

static inline void x2_aes_mix(XMM *s)
{
    int c;
    for (c = 0; c < 4; c++) {
        uint8_t a0 = s->u8[4 * c], a1 = s->u8[4 * c + 1];
        uint8_t a2 = s->u8[4 * c + 2], a3 = s->u8[4 * c + 3];
        uint8_t t = (uint8_t)(a0 ^ a1 ^ a2 ^ a3);
        s->u8[4 * c]     = (uint8_t)(a0 ^ t ^ x2_aes_xtime((uint8_t)(a0 ^ a1)));
        s->u8[4 * c + 1] = (uint8_t)(a1 ^ t ^ x2_aes_xtime((uint8_t)(a1 ^ a2)));
        s->u8[4 * c + 2] = (uint8_t)(a2 ^ t ^ x2_aes_xtime((uint8_t)(a2 ^ a3)));
        s->u8[4 * c + 3] = (uint8_t)(a3 ^ t ^ x2_aes_xtime((uint8_t)(a3 ^ a0)));
    }
}

static inline void x2_aesenc(XMM *d, const XMM *a, const XMM *rk)
{
    XMM s = *a;
    int i;
    x2_aes_sub_shift(&s);
    x2_aes_mix(&s);
    for (i = 0; i < 16; i++) d->u8[i] = (uint8_t)(s.u8[i] ^ rk->u8[i]);
}

static inline void x2_aesenclast(XMM *d, const XMM *a, const XMM *rk)
{
    XMM s = *a;
    int i;
    x2_aes_sub_shift(&s);
    for (i = 0; i < 16; i++) d->u8[i] = (uint8_t)(s.u8[i] ^ rk->u8[i]);
}

/* SubWord on one dword, in AES-NI byte order (the word's top byte is the
 * first byte of the AES column). */
static inline uint32_t x2_aes_subword(uint32_t w)
{
    return (uint32_t)x2_aes_sbox[w & 0xFF]
         | ((uint32_t)x2_aes_sbox[(w >> 8) & 0xFF] << 8)
         | ((uint32_t)x2_aes_sbox[(w >> 16) & 0xFF] << 16)
         | ((uint32_t)x2_aes_sbox[(w >> 24) & 0xFF] << 24);
}

static inline void x2_aeskeygenassist(XMM *d, const XMM *a, unsigned imm)
{
    /* Measured: the SubWord inputs are the odd dwords, and RotWord in this
     * byte order is a shift left by 8 with RCON landing in the low byte. */
    uint32_t w0 = x2_aes_subword(a->u32[1]);
    uint32_t w1 = x2_aes_subword(a->u32[3]);
    uint32_t rc = imm & 0xFF;
    d->u32[0] = w0;
    d->u32[1] = ((w0 >> 8) | (w0 << 24)) ^ rc;
    d->u32[2] = w1;
    d->u32[3] = ((w1 >> 8) | (w1 << 24)) ^ rc;
}

/* AES decryption round and carry-less multiply.
 *
 * AESDEC/AESDECLAST/AESIMC are the inverse of the round above: InvSubBytes,
 * InvShiftRows (row r moves right by r), InvMixColumns (the 9/11/13/14
 * matrix).  UnityPlayer contains both directions, so assets are decrypted on
 * this path and it has to be exact. */
static const uint8_t x2_aes_inv_sbox[256] = {
    0x52, 0x09, 0x6A, 0xD5, 0x30, 0x36, 0xA5, 0x38,
    0xBF, 0x40, 0xA3, 0x9E, 0x81, 0xF3, 0xD7, 0xFB,
    0x7C, 0xE3, 0x39, 0x82, 0x9B, 0x2F, 0xFF, 0x87,
    0x34, 0x8E, 0x43, 0x44, 0xC4, 0xDE, 0xE9, 0xCB,
    0x54, 0x7B, 0x94, 0x32, 0xA6, 0xC2, 0x23, 0x3D,
    0xEE, 0x4C, 0x95, 0x0B, 0x42, 0xFA, 0xC3, 0x4E,
    0x08, 0x2E, 0xA1, 0x66, 0x28, 0xD9, 0x24, 0xB2,
    0x76, 0x5B, 0xA2, 0x49, 0x6D, 0x8B, 0xD1, 0x25,
    0x72, 0xF8, 0xF6, 0x64, 0x86, 0x68, 0x98, 0x16,
    0xD4, 0xA4, 0x5C, 0xCC, 0x5D, 0x65, 0xB6, 0x92,
    0x6C, 0x70, 0x48, 0x50, 0xFD, 0xED, 0xB9, 0xDA,
    0x5E, 0x15, 0x46, 0x57, 0xA7, 0x8D, 0x9D, 0x84,
    0x90, 0xD8, 0xAB, 0x00, 0x8C, 0xBC, 0xD3, 0x0A,
    0xF7, 0xE4, 0x58, 0x05, 0xB8, 0xB3, 0x45, 0x06,
    0xD0, 0x2C, 0x1E, 0x8F, 0xCA, 0x3F, 0x0F, 0x02,
    0xC1, 0xAF, 0xBD, 0x03, 0x01, 0x13, 0x8A, 0x6B,
    0x3A, 0x91, 0x11, 0x41, 0x4F, 0x67, 0xDC, 0xEA,
    0x97, 0xF2, 0xCF, 0xCE, 0xF0, 0xB4, 0xE6, 0x73,
    0x96, 0xAC, 0x74, 0x22, 0xE7, 0xAD, 0x35, 0x85,
    0xE2, 0xF9, 0x37, 0xE8, 0x1C, 0x75, 0xDF, 0x6E,
    0x47, 0xF1, 0x1A, 0x71, 0x1D, 0x29, 0xC5, 0x89,
    0x6F, 0xB7, 0x62, 0x0E, 0xAA, 0x18, 0xBE, 0x1B,
    0xFC, 0x56, 0x3E, 0x4B, 0xC6, 0xD2, 0x79, 0x20,
    0x9A, 0xDB, 0xC0, 0xFE, 0x78, 0xCD, 0x5A, 0xF4,
    0x1F, 0xDD, 0xA8, 0x33, 0x88, 0x07, 0xC7, 0x31,
    0xB1, 0x12, 0x10, 0x59, 0x27, 0x80, 0xEC, 0x5F,
    0x60, 0x51, 0x7F, 0xA9, 0x19, 0xB5, 0x4A, 0x0D,
    0x2D, 0xE5, 0x7A, 0x9F, 0x93, 0xC9, 0x9C, 0xEF,
    0xA0, 0xE0, 0x3B, 0x4D, 0xAE, 0x2A, 0xF5, 0xB0,
    0xC8, 0xEB, 0xBB, 0x3C, 0x83, 0x53, 0x99, 0x61,
    0x17, 0x2B, 0x04, 0x7E, 0xBA, 0x77, 0xD6, 0x26,
    0xE1, 0x69, 0x14, 0x63, 0x55, 0x21, 0x0C, 0x7D,
};

static inline uint8_t x2_aes_mul(uint8_t a, uint8_t b)
{
    uint8_t r = 0;
    while (b) {
        if (b & 1) r ^= a;
        a = x2_aes_xtime(a);
        b >>= 1;
    }
    return r;
}

static inline void x2_aes_inv_sub_shift(XMM *s)
{
    XMM t = *s;
    int r, c;
    for (int i = 0; i < 16; i++) t.u8[i] = x2_aes_inv_sbox[s->u8[i]];
    for (r = 0; r < 4; r++)
        for (c = 0; c < 4; c++)
            s->u8[4 * c + r] = t.u8[4 * ((c - r) & 3) + r];
}

static inline void x2_aes_inv_mix(XMM *s)
{
    int c;
    for (c = 0; c < 4; c++) {
        uint8_t a0 = s->u8[4 * c], a1 = s->u8[4 * c + 1];
        uint8_t a2 = s->u8[4 * c + 2], a3 = s->u8[4 * c + 3];
        s->u8[4 * c]     = (uint8_t)(x2_aes_mul(a0, 14) ^ x2_aes_mul(a1, 11)
                                     ^ x2_aes_mul(a2, 13) ^ x2_aes_mul(a3, 9));
        s->u8[4 * c + 1] = (uint8_t)(x2_aes_mul(a0, 9) ^ x2_aes_mul(a1, 14)
                                     ^ x2_aes_mul(a2, 11) ^ x2_aes_mul(a3, 13));
        s->u8[4 * c + 2] = (uint8_t)(x2_aes_mul(a0, 13) ^ x2_aes_mul(a1, 9)
                                     ^ x2_aes_mul(a2, 14) ^ x2_aes_mul(a3, 11));
        s->u8[4 * c + 3] = (uint8_t)(x2_aes_mul(a0, 11) ^ x2_aes_mul(a1, 13)
                                     ^ x2_aes_mul(a2, 9) ^ x2_aes_mul(a3, 14));
    }
}

static inline void x2_aesimc(XMM *d, const XMM *a)
{
    XMM s = *a;
    x2_aes_inv_mix(&s);
    *d = s;
}

static inline void x2_aesdec(XMM *d, const XMM *a, const XMM *rk)
{
    XMM s = *a;
    int i;
    x2_aes_inv_sub_shift(&s);
    x2_aes_inv_mix(&s);
    for (i = 0; i < 16; i++) d->u8[i] = (uint8_t)(s.u8[i] ^ rk->u8[i]);
}

static inline void x2_aesdeclast(XMM *d, const XMM *a, const XMM *rk)
{
    XMM s = *a;
    int i;
    x2_aes_inv_sub_shift(&s);
    for (i = 0; i < 16; i++) d->u8[i] = (uint8_t)(s.u8[i] ^ rk->u8[i]);
}

/* PCLMULQDQ: carry-less product of two selected 64-bit halves. */
static inline void x2_pclmulqdq(XMM *d, const XMM *a, const XMM *b, unsigned imm)
{
    uint64_t x = a->u64[imm & 1], y = b->u64[(imm >> 4) & 1];
    uint64_t lo = 0, hi = 0;
    int i;
    for (i = 0; i < 64; i++) {
        if ((y >> i) & 1) {
            lo ^= x << i;
            if (i) hi ^= x >> (64 - i);
        }
    }
    d->u64[0] = lo;
    d->u64[1] = hi;
}

/* PCMPISTRI / PCMPESTRI string compare.
 *
 * Decoded exactly as the instruction defines it, and checked against the host
 * for every imm8 on three haystacks (build/_psi_truth.txt):
 *
 *   imm8[1:0] element format (unsigned byte/word, signed byte/word)
 *   imm8[3:2] aggregation, result bits index the SECOND operand
 *   imm8[5:4] polarity
 *   imm8[6]   index direction
 *
 * Aggregations 0/1/3 compare only the valid elements; aggregation 2 (equal
 * each) compares all of them, so a null terminator shows up as a match.
 *
 * The masked polarities (imm8[5:4] = 10b/11b) are NOT modelled: the measured
 * behaviour does not match either reading of the manual's mask rule, and this
 * image never uses them (its immediates are 0x40/0x41/0x0c/0x0d/0x15). The
 * lifter emits a RECOMP_TODO for them instead of guessing.
 */
static inline int x2_pcmpistr_core(CPU *c, const XMM *a, int lenA, const XMM *b, int lenB,
                                  unsigned imm)
{
    const int words = imm & 1;
    const int sgn = (imm >> 1) & 1;
    const int agg = (imm >> 2) & 3;
    const int pol = (imm >> 4) & 3;
    const int msb = (imm >> 6) & 1;
    const int ne = words ? 8 : 16;
    int i, j;
    unsigned res = 0;

#define AE(k) (words ? (sgn ? (int)a->i16[k] : (int)a->u16[k]) \
                     : (sgn ? (int)a->i8[k]  : (int)a->u8[k]))
#define BE(k) (words ? (sgn ? (int)b->i16[k] : (int)b->u16[k]) \
                     : (sgn ? (int)b->i8[k]  : (int)b->u8[k]))
#define SETBIT(k) (res |= 1u << (k))

    if (agg == 0) {                        /* equal any: B[i] in the set A */
        for (i = 0; i < lenB; i++)
            for (j = 0; j < lenA; j++)
                if (BE(i) == AE(j)) { SETBIT(i); break; }
    } else if (agg == 1) {                 /* ranges: pairs from A */
        for (i = 0; i < lenB; i++)
            for (j = 0; j + 1 < lenA; j += 2)
                if (BE(i) >= AE(j) && BE(i) <= AE(j + 1)) { SETBIT(i); break; }
    } else if (agg == 2) {                 /* equal each: every element */
        for (i = 0; i < ne; i++)
            if (AE(i) == BE(i)) SETBIT(i);
    } else {                               /* equal ordered: A inside B */
        if (lenA == 0) {
            for (i = 0; i < lenB; i++) SETBIT(i);
        } else {
            for (i = 0; i + lenA <= lenB; i++) {
                for (j = 0; j < lenA; j++)
                    if (BE(i + j) != AE(j)) break;
                if (j == lenA) SETBIT(i);
            }
        }
    }
#undef SETBIT
#undef AE
#undef BE

    if (pol == 1) res = ~res;
    res &= (1u << ne) - 1;

    c->cf = res != 0;
    c->zf = lenB < ne;
    c->sf = lenA < ne;
    c->of = res & 1;
    c->pf = c->af = 0;

    if (!res) return ne;
    if (msb) {
        int k = ne - 1;
        while (!(res & (1u << k))) k--;
        return k;
    }
    {
        int k = 0;
        while (!(res & (1u << k))) k++;
        return k;
    }
}

/* Implicit lengths: valid elements are those before the first null one. */
static inline int x2_pcmpistr_len(const XMM *x, int words)
{
    int n = 0, ne = words ? 8 : 16;
    if (words) {
        while (n < ne && x->u16[n]) n++;
    } else {
        while (n < ne && x->u8[n]) n++;
    }
    return n;
}

static inline int x2_pcmpistri(CPU *c, const XMM *a, const XMM *b, unsigned imm)
{
    int words = imm & 1;
    return x2_pcmpistr_core(c, a, x2_pcmpistr_len(a, words),
                            b, x2_pcmpistr_len(b, words), imm);
}

static inline int x2_pcmpestri(CPU *c, const XMM *a, const XMM *b, unsigned imm,
                              int lenA, int lenB)
{
    int ne = (imm & 1) ? 8 : 16;
    if (lenA > ne) lenA = ne;
    if (lenB > ne) lenB = ne;
    return x2_pcmpistr_core(c, a, lenA, b, lenB, imm);
}

/* x2ios: rdtsc reads a monotonic host counter provided by the runtime */
uint64_t x2_rdtsc(void);

static inline uint32_t op_bswap32(uint64_t v) {
    uint32_t x = (uint32_t)v;
    return (x >> 24) | ((x >> 8) & 0xFF00u) | ((x << 8) & 0xFF0000u) | (x << 24);
}
static inline uint64_t op_bswap64(uint64_t v) {
    return ((uint64_t)op_bswap32(v) << 32) | op_bswap32(v >> 32);
}
static inline uint64_t op_popcnt(CPU *c, uint64_t v) {
    uint64_t n = 0;
    for (uint64_t x = v; x; x &= x - 1) n++;
    c->zf = (v == 0); c->cf = c->of = c->sf = c->af = c->pf = 0;
    return n;
}

/* ---- control transfer, provided by the generated dispatch table ---- */
void dispatch(CPU *c, uint64_t target);
void dispatch_jmp(CPU *c, uint64_t target);

/* Guest C++ exception handling. Included here, after the CPU typedef, so
 * that every generated translation unit gets the ES3_EH_ENTER macros the
 * lifter emits without the generator having to add an include. */
#include "eh64.h"

/* ---- x2ios: lock cmpxchg16b -------------------------------------------
 *
 * 16-byte compare-exchange has no portable C intrinsic (MSVC has
 * _InterlockedCompareExchange128 on x86-64; arm64 has no single instruction
 * and libatomic is not linked into the iOS build).  The guest only needs the
 * semantics, so serialize through a spin lock.  rd64/wr64 already carry the
 * guest memory ordering. */
static long x2_cmpxchg16b_lock;
static inline int x2_cmpxchg16b_acquire(void)
{
#if defined(_MSC_VER) && !defined(__clang__)
    return _InterlockedExchange(&x2_cmpxchg16b_lock, 1) == 0;
#else
    return __atomic_exchange_n(&x2_cmpxchg16b_lock, 1, __ATOMIC_ACQUIRE) == 0;
#endif
}
static inline void x2_cmpxchg16b_release(void)
{
#if defined(_MSC_VER) && !defined(__clang__)
    _InterlockedExchange(&x2_cmpxchg16b_lock, 0);
#else
    __atomic_store_n(&x2_cmpxchg16b_lock, 0, __ATOMIC_RELEASE);
#endif
}
/* Compares {*hi, *lo} with DEST:RAX-style memory at addr; on success stores
 * new_hi:new_lo, otherwise writes the observed value back through lo/hi.
 * Returns 1 on store (ZF=1). */
/* x2ios（2026-11-24）：自旋锁只让 cmpxchg16b 彼此互斥，对同一 16 字节上的其他原子操作
 * （lock cmpxchg/xadd、普通对齐写）不是原子的，Unity JobQueue 的无锁栈/队列因此丢节点（作业组
 * 永远完不成，主线程卡在 WaitForJobGroupID）。改用宿主真正的 128 位 CAS：x86-64 的
 * _InterlockedCompareExchange128（cmpxchg16b 本身），arm64 的 16 字节 __atomic（LSE 的 CASP /
 * LDAXP-STLXP），与 lock 前缀一样按全屏障。cmpxchg16b 要求 16 字节对齐，宿主指令也一样要求。 */
#if defined(_MSC_VER) && !defined(__clang__)
#include <intrin.h>
#endif
static inline int x2_cmpxchg16b(uint64_t addr, uint64_t *lo, uint64_t *hi,
                                uint64_t new_lo, uint64_t new_hi)
{
#if defined(_MSC_VER) && defined(_M_X64)
    __int64 cmp[2] = { (__int64)*lo, (__int64)*hi };
    unsigned char ok = _InterlockedCompareExchange128((volatile __int64 *)(uintptr_t)addr,
                                                      (__int64)new_hi, (__int64)new_lo, cmp);
    *lo = (uint64_t)cmp[0];
    *hi = (uint64_t)cmp[1];
    return ok;
#elif defined(__SIZEOF_INT128__)
    unsigned __int128 expect = ((unsigned __int128)*hi << 64) | *lo;
    unsigned __int128 desired = ((unsigned __int128)new_hi << 64) | new_lo;
    int ok = __atomic_compare_exchange_n((unsigned __int128 *)(uintptr_t)addr, &expect, desired, 0,
                                         __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
    *lo = (uint64_t)expect;
    *hi = (uint64_t)(expect >> 64);
    return ok;
#else
    while (!x2_cmpxchg16b_acquire()) {
    }
    uint64_t a = rd64(addr), b = rd64(addr + 8);
    int ok = a == *lo && b == *hi;
    if (ok) {
        wr64(addr, new_lo);
        wr64(addr + 8, new_hi);
    } else {
        *lo = a;
        *hi = b;
    }
    x2_cmpxchg16b_release();
    return ok;
#endif
}

#endif /* RECOMP_CPU64_H */
