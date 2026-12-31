/* Guest memory accesses for lifted code.
 *
 * The lifter emits ordinary guest loads/stores as rd8/rd16/rd32/rd64 and
 * wr8/wr16/wr32/wr64.  Two models, chosen per program at build time:
 *
 * Ordered (default).  Every access gets a compiler barrier and, on hosts with
 * a weak memory model, an acquire (load) / release (store) fence, giving x86's
 * load-load, store-store and load-store order.  On arm64 that is a dmb after
 * each load and before each store; the fences are also full compiler
 * barriers, so lifted register state (CPU fields) is stored and reloaded
 * around every guest access.
 *
 * TSO (X2_MEMORY_TSO).  x86's order exactly, without fences: a naturally
 * aligned load is a load-acquire (arm64 LDAPR, RCpc: a later load may not pass
 * it, but it may pass an earlier store-release to another address, which is
 * the one reordering x86 allows) and a naturally aligned store is a
 * store-release (STLR).  Misaligned accesses fall back to the ordered form.
 * This is how x86-on-arm64 translators that keep TSO emulate it.
 *
 * On Apple arm64 the TSO accessors test nothing (X2_MEMORY_FAULT): LDAPR/STLR
 * take any address inside one aligned 16-byte block, and the two cases they
 * cannot do -- crossing such a block, and address 0 -- fault.  The signal
 * handler (x2_rt_fixup_access, x2_pcrecomp.c) then performs the access and
 * continues, with the same result as the tested form but microseconds later.
 * Functions known to do either often use the tested form, the accessors with a
 * c at the end (tools/misaligned_sites.py).  The two tests and their cold
 * paths were a third of the instructions of a typical pointer-chasing loop.
 *
 * Relaxed (X2_MEMORY_RELAXED).  Accesses are C11 relaxed atomics: single
 * plain ldr/str, never merged, split, hoisted out of a loop or removed, so a
 * guest spin on a flag still sees the other thread's write; but the hardware
 * may reorder them against each other.  Locked instructions, xchg and the
 * Interlocked/critical-section/event paths remain full barriers.  This is the
 * trade most x86-on-ARM translators make by default; programs that publish
 * data to another thread through plain stores (no lock prefix, no OS sync)
 * need the ordered model.
 *
 * Unaligned accesses are byte-exact in both: arm64 ldr/str on normal memory
 * accept any alignment (relaxed atomics compile to them; LDXR/LDAR are never
 * used here).  Atomicity is not claimed for ordinary x86 accesses.
 *
 * MSVC on x86-64: _ReadWriteBarrier is the compiler barrier and the hardware
 * already orders loads and stores.  The locked read-modify-write path is
 * separate and uses CAS in the generated code.
 */
#ifndef X2_MEMORY_H
#define X2_MEMORY_H

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER) && !defined(__clang__)
#define X2_UNLIKELY(x) (x)
#else
#define X2_UNLIKELY(x) __builtin_expect(!!(x), 0)
#endif
#ifndef X2_LIKELY
#if defined(_MSC_VER) && !defined(__clang__)
#define X2_LIKELY(x) (x)
#else
#define X2_LIKELY(x) __builtin_expect(!!(x), 1)
#endif
#endif

/* Guest-rip of the thread currently executing lifted code; used by the NULL
 * access diagnostic below. */
extern uint64_t x2_rt_current_rip(void);
extern uint64_t x2_rt_current_rbp(void);
extern unsigned long x2_rt_current_tid(void);
extern uint64_t x2_rt_watch_addr;

/* Every guest access inlines to a few instructions: the diagnostics live out
 * of line (x2_pcrecomp.c), so neither their code nor their calls are copied
 * into each access, and the accessors are forced inline -- left to the
 * inliner, large lifted functions ran out of budget and called rd64/wr64 as
 * real functions. */
#if defined(_MSC_VER) && !defined(__clang__)
#define X2_MEM_INLINE static __forceinline
#define X2_MEM_COLD __declspec(noinline)
#else
#define X2_MEM_INLINE static inline __attribute__((always_inline))
/* preserve_all: the caller keeps every register across the call, so the cold
 * paths of the thousands of inlined accesses in a lifted function do not force
 * its live values into callee-saved registers or onto the stack. */
#define X2_MEM_COLD __attribute__((cold, noinline, preserve_all))
#endif
/* A guest access to address 0: logged with X2_TRACE_MEM; reads give 0. */
X2_MEM_COLD void x2_mem_null(const char *what);
/* X2_WATCH=<hex> reports 32/64-bit writes to one guest address.  The check
 * costs a load and a compare per store, so it exists only in builds with
 * -DX2_MEMORY_WATCH. */
X2_MEM_COLD void x2_watch_hit(uint64_t a, uint64_t v, int bytes);
#ifdef X2_MEMORY_WATCH
#define x2_watch_report(a, v, bytes) do { \
        if (X2_UNLIKELY(x2_rt_watch_addr != 0) && (a) == x2_rt_watch_addr) x2_watch_hit((a), (v), (bytes)); \
    } while (0)
#else
#define x2_watch_report(a, v, bytes) ((void)0)
#endif

#if defined(_MSC_VER) && !defined(__clang__)
#include <intrin.h>
#define X2_MEMORY_READ_FENCE()  _ReadWriteBarrier()
#define X2_MEMORY_WRITE_FENCE() _ReadWriteBarrier()
#elif defined(X2_MEMORY_RELAXED)
#define X2_MEMORY_READ_FENCE()  ((void)0)
#define X2_MEMORY_WRITE_FENCE() ((void)0)
#elif defined(X2_MEMORY_TSO)
#include <stdatomic.h>
#define X2_MEMORY_READ_FENCE()  atomic_thread_fence(memory_order_acquire)
#define X2_MEMORY_WRITE_FENCE() atomic_thread_fence(memory_order_release)
#else
#include <stdatomic.h>
#define X2_MEMORY_READ_FENCE()  atomic_thread_fence(memory_order_acquire)
#define X2_MEMORY_WRITE_FENCE() atomic_thread_fence(memory_order_release)
#endif

#define X2_NULL_READ(what) x2_mem_null(what)

#if defined(X2_MEMORY_TSO) && !(defined(_MSC_VER) && !defined(__clang__))
/* TSO accesses that are not naturally aligned (x2_pcrecomp.c): the ordered
 * form, out of line.  Inlined, the second path doubled every access and the
 * branches on alignment split the lifted code into many small blocks. */
X2_MEM_COLD uint16_t x2_rd16_misaligned(uint64_t a);
X2_MEM_COLD uint32_t x2_rd32_misaligned(uint64_t a);
X2_MEM_COLD uint64_t x2_rd64_misaligned(uint64_t a);
X2_MEM_COLD void x2_wr16_misaligned(uint64_t a, uint16_t v);
X2_MEM_COLD void x2_wr32_misaligned(uint64_t a, uint32_t v);
X2_MEM_COLD void x2_wr64_misaligned(uint64_t a, uint64_t v);
#endif

/* Reads of the image's read-only sections (X2_RO_LO..X2_RO_HI, the run of
 * non-writable sections that holds code and .rdata; the build passes it per
 * module, tools/x2build.py readonly_range) at an address known when compiling
 * -- rip-relative constants, jump tables, vtables in .rdata -- are plain
 * loads.  Nothing writes that memory after the loader, so ordering against
 * other threads is moot, and a plain load can be merged with its neighbour
 * (two halves of a 128-bit constant), reused or hoisted out of a loop, which
 * an acquire load cannot.  Accesses through a register stay ordered: their
 * address is not a compile-time constant.  -DX2_RO_ORDERED disables this. */
#if defined(X2_RO_LO) && defined(X2_RO_HI) && !defined(X2_RO_ORDERED) && defined(__clang__)
#define X2_RO_CONST(a) (__builtin_constant_p(a) && (a) >= (uint64_t)(X2_RO_LO) && (a) < (uint64_t)(X2_RO_HI))
#else
#define X2_RO_CONST(a) 0
#endif
#define X2_RO_READ(T, a) do { if (X2_RO_CONST(a)) { T v_; memcpy(&v_, (const void *)(uintptr_t)(a), sizeof v_); return v_; } } while (0)

#if defined(X2_MEMORY_TSO) && !defined(X2_MEMORY_RELAXED) && defined(__APPLE__) && defined(__aarch64__) && !defined(X2_ACCESS_TESTED)
#define X2_MEMORY_FAULT 1
/* A constant address 0 is a deliberate crash of the guest: keep the test there. */
#define X2_TEST_NULL(a) (__builtin_constant_p(a) && !(a))
#define X2_TEST_ALIGNED(a, mask) (1)
#else
#define X2_TEST_NULL(a) X2_UNLIKELY(!(a))
#define X2_TEST_ALIGNED(a, mask) X2_LIKELY(!((a) & (mask)))
#endif

X2_MEM_INLINE uint8_t rd8(uint64_t a)
{
    X2_RO_READ(uint8_t, a);
    if (X2_TEST_NULL(a)) { X2_NULL_READ("rd8"); return 0; }
#ifdef X2_MEMORY_RELAXED
    return __atomic_load_n((uint8_t *)(uintptr_t)a, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (1) return __atomic_load_n((uint8_t *)(uintptr_t)a, __ATOMIC_ACQUIRE);
#endif
    uint8_t v;
    memcpy(&v, (const void *)(uintptr_t)a, sizeof v);
    X2_MEMORY_READ_FENCE();
    return v;
#endif
}

X2_MEM_INLINE uint16_t rd16(uint64_t a)
{
    X2_RO_READ(uint16_t, a);
    if (X2_TEST_NULL(a)) { X2_NULL_READ("rd16"); return 0; }
#ifdef X2_MEMORY_RELAXED
    return __atomic_load_n((uint16_t *)(uintptr_t)a, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (X2_TEST_ALIGNED(a, 1)) return __atomic_load_n((uint16_t *)(uintptr_t)a, __ATOMIC_ACQUIRE);
    return x2_rd16_misaligned(a);
#endif
    uint16_t v;
    memcpy(&v, (const void *)(uintptr_t)a, sizeof v);
    X2_MEMORY_READ_FENCE();
    return v;
#endif
}

X2_MEM_INLINE uint32_t rd32(uint64_t a)
{
    X2_RO_READ(uint32_t, a);
    if (X2_TEST_NULL(a)) { X2_NULL_READ("rd32"); return 0; }
#ifdef X2_MEMORY_RELAXED
    return __atomic_load_n((uint32_t *)(uintptr_t)a, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (X2_TEST_ALIGNED(a, 3)) return __atomic_load_n((uint32_t *)(uintptr_t)a, __ATOMIC_ACQUIRE);
    return x2_rd32_misaligned(a);
#endif
    uint32_t v;
    memcpy(&v, (const void *)(uintptr_t)a, sizeof v);
    X2_MEMORY_READ_FENCE();
    return v;
#endif
}

X2_MEM_INLINE uint64_t rd64(uint64_t a)
{
    X2_RO_READ(uint64_t, a);
    if (X2_TEST_NULL(a)) { X2_NULL_READ("rd64"); return 0; }
#ifdef X2_MEMORY_RELAXED
    return __atomic_load_n((uint64_t *)(uintptr_t)a, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (X2_TEST_ALIGNED(a, 7)) return __atomic_load_n((uint64_t *)(uintptr_t)a, __ATOMIC_ACQUIRE);
    return x2_rd64_misaligned(a);
#endif
    uint64_t v;
    memcpy(&v, (const void *)(uintptr_t)a, sizeof v);
    X2_MEMORY_READ_FENCE();
    return v;
#endif
}

#define X2_NULL_WRITE(what) x2_mem_null(what)

X2_MEM_INLINE void wr8(uint64_t a, uint8_t v)
{
    if (X2_TEST_NULL(a)) { X2_NULL_WRITE("wr8"); return; }
#ifdef X2_MEMORY_RELAXED
    __atomic_store_n((uint8_t *)(uintptr_t)a, v, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (1) { __atomic_store_n((uint8_t *)(uintptr_t)a, v, __ATOMIC_RELEASE); return; }
#endif
    X2_MEMORY_WRITE_FENCE();
    memcpy((void *)(uintptr_t)a, &v, sizeof v);
#endif
}

X2_MEM_INLINE void wr16(uint64_t a, uint16_t v)
{
    if (X2_TEST_NULL(a)) { X2_NULL_WRITE("wr16"); return; }
#ifdef X2_MEMORY_RELAXED
    __atomic_store_n((uint16_t *)(uintptr_t)a, v, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (X2_TEST_ALIGNED(a, 1)) { __atomic_store_n((uint16_t *)(uintptr_t)a, v, __ATOMIC_RELEASE); return; }
    x2_wr16_misaligned(a, v); return;
#endif
    X2_MEMORY_WRITE_FENCE();
    memcpy((void *)(uintptr_t)a, &v, sizeof v);
#endif
}

X2_MEM_INLINE void wr32(uint64_t a, uint32_t v)
{
    if (X2_TEST_NULL(a)) { X2_NULL_WRITE("wr32"); return; }
    x2_watch_report(a, v, 32);
#ifdef X2_MEMORY_RELAXED
    __atomic_store_n((uint32_t *)(uintptr_t)a, v, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (X2_TEST_ALIGNED(a, 3)) { __atomic_store_n((uint32_t *)(uintptr_t)a, v, __ATOMIC_RELEASE); return; }
    x2_wr32_misaligned(a, v); return;
#endif
    X2_MEMORY_WRITE_FENCE();
    memcpy((void *)(uintptr_t)a, &v, sizeof v);
#endif
}

X2_MEM_INLINE void wr64(uint64_t a, uint64_t v)
{
    if (X2_TEST_NULL(a)) { X2_NULL_WRITE("wr64"); return; }
    x2_watch_report(a, v, 64);
#ifdef X2_MEMORY_RELAXED
    __atomic_store_n((uint64_t *)(uintptr_t)a, v, __ATOMIC_RELAXED);
#else
#ifdef X2_MEMORY_TSO
    if (X2_TEST_ALIGNED(a, 7)) { __atomic_store_n((uint64_t *)(uintptr_t)a, v, __ATOMIC_RELEASE); return; }
    x2_wr64_misaligned(a, v); return;
#endif
    X2_MEMORY_WRITE_FENCE();
    memcpy((void *)(uintptr_t)a, &v, sizeof v);
#endif
}

/* The n variants: the operand is a register plus a non-zero displacement, so
 * its address cannot be 0 through a null pointer (tools/lift64.py
 * nonnull_operands) and the test above is left out.  With the displacement
 * folded into LDAPUR/STLUR an access is three instructions instead of five. */
#if defined(X2_MEMORY_TSO) && !defined(X2_MEMORY_RELAXED) && defined(__clang__)
#define X2_NN_RD(T, bits) X2_MEM_INLINE T rd##bits##n(uint64_t a) \
    { if (X2_TEST_ALIGNED(a, sizeof(T) - 1)) return __atomic_load_n((T *)(uintptr_t)a, __ATOMIC_ACQUIRE); return x2_rd##bits##_misaligned(a); }
#define X2_NN_WR(T, bits, report) X2_MEM_INLINE void wr##bits##n(uint64_t a, T v) \
    { report; if (X2_TEST_ALIGNED(a, sizeof(T) - 1)) { __atomic_store_n((T *)(uintptr_t)a, v, __ATOMIC_RELEASE); return; } x2_wr##bits##_misaligned(a, v); }
X2_MEM_INLINE uint8_t rd8n(uint64_t a) { return __atomic_load_n((uint8_t *)(uintptr_t)a, __ATOMIC_ACQUIRE); }
X2_MEM_INLINE void wr8n(uint64_t a, uint8_t v) { __atomic_store_n((uint8_t *)(uintptr_t)a, v, __ATOMIC_RELEASE); }
X2_NN_RD(uint16_t, 16) X2_NN_RD(uint32_t, 32) X2_NN_RD(uint64_t, 64)
X2_NN_WR(uint16_t, 16, (void)0) X2_NN_WR(uint32_t, 32, x2_watch_report(a, v, 32)) X2_NN_WR(uint64_t, 64, x2_watch_report(a, v, 64))
#undef X2_NN_RD
#undef X2_NN_WR
#else
#define rd8n rd8
#define rd16n rd16
#define rd32n rd32
#define rd64n rd64
#define wr8n wr8
#define wr16n wr16
#define wr32n wr32
#define wr64n wr64
#endif

/* The c variants: with both tests, for functions that cross 16 bytes or read
 * address 0 often (tools/misaligned_sites.py puts them there). */
#ifdef X2_MEMORY_FAULT
#define X2_C_RD(T, bits) \
    X2_MEM_INLINE T rd##bits##c(uint64_t a) \
    { X2_RO_READ(T, a); if (X2_UNLIKELY(!a)) { x2_mem_null("rd" #bits); return 0; } \
      if (X2_LIKELY(!(a & (sizeof(T) - 1)))) return __atomic_load_n((T *)(uintptr_t)a, __ATOMIC_ACQUIRE); return x2_rd##bits##_misaligned(a); }
#define X2_C_WR(T, bits) \
    X2_MEM_INLINE void wr##bits##c(uint64_t a, T v) \
    { if (X2_UNLIKELY(!a)) { x2_mem_null("wr" #bits); return; } \
      if (X2_LIKELY(!(a & (sizeof(T) - 1)))) { __atomic_store_n((T *)(uintptr_t)a, v, __ATOMIC_RELEASE); return; } x2_wr##bits##_misaligned(a, v); }
X2_C_RD(uint16_t, 16) X2_C_RD(uint32_t, 32) X2_C_RD(uint64_t, 64)
X2_C_WR(uint16_t, 16) X2_C_WR(uint32_t, 32) X2_C_WR(uint64_t, 64)
X2_MEM_INLINE uint8_t rd8c(uint64_t a) { if (X2_UNLIKELY(!a)) { x2_mem_null("rd8"); return 0; } return rd8n(a); }
X2_MEM_INLINE void wr8c(uint64_t a, uint8_t v) { if (X2_UNLIKELY(!a)) { x2_mem_null("wr8"); return; } wr8n(a, v); }
#undef X2_C_RD
#undef X2_C_WR
#else
#define rd8c rd8
#define rd16c rd16
#define rd32c rd32
#define rd64c rd64
#define wr8c wr8
#define wr16c wr16
#define wr32c wr32
#define wr64c wr64
#endif
#define rd8nc rd8c
#define rd16nc rd16c
#define rd32nc rd32c
#define rd64nc rd64c
#define wr8nc wr8c
#define wr16nc wr16c
#define wr32nc wr32c
#define wr64nc wr64c

#endif /* X2_MEMORY_H */
