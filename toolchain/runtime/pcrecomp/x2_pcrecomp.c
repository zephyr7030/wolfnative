#include "x2_pcrecomp.h"
#include "x2/env.h"
#include "x2_eh.h"
#include "recomp_dispatch.h"

#include <stdio.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <windows.h>
#define host_tid() ((unsigned long)GetCurrentThreadId())
#else
#include <unistd.h>
#include <time.h>
#include <pthread.h>
#define host_tid() ((unsigned long)(uintptr_t)pthread_self())
#endif

int64_t g_image_delta;
extern uint64_t es3_eh_image_base;

/* eh64 uses this to restore the shadow call stack depth; there is no shadow call stack here */
int es3_cs_depth_get(void) { return 0; }
void es3_cs_depth_set(int d) { (void)d; }

typedef struct {
    const char *dll, *name;
    x2_hle_fn hle;
    uint64_t slot, owner;
} import_binding;

typedef struct {
    x2_image image;
    const x2_aot_module *code;      /* the main image uses this file's lookup */
} loaded_module;

static import_binding *g_bindings;
static const x2_hle_entry *const *g_tables;     /* HLE tables from when the main image loaded, for dynamic loading */
static uint32_t g_binding_count;

/* Guest-callable addresses of host functions (see the header). They do not overlap the import sentinel area. */
#define HOSTFN_BASE 0x00000000E6000000ull
#define HOSTFN_STRIDE 8u
#define HOSTFN_MAX 65536u
typedef struct { x2_hle_fn fn; const void *ctx; } host_callable;
static host_callable g_hostfn[HOSTFN_MAX];
static volatile long g_hostfn_count;
static _Thread_local const void *t_hostfn_ctx;

/* Set by the COM layer so dispatch can name vtable slots during bring-up. */
int (*x2_com_trace_hook)(const void *ctx, const char **iface, int *slot) = NULL;
static int com_trace_enabled(void)
{
    static int on = -1;
    if (on < 0) {
        const char *e = getenv("X2_TRACE_COM");
        on = e && *e && *e != '0';
    }
    return on;
}
#ifdef _WIN32
static SRWLOCK g_hostfn_lock = SRWLOCK_INIT;
#define hostfn_lock() AcquireSRWLockExclusive(&g_hostfn_lock)
#define hostfn_unlock() ReleaseSRWLockExclusive(&g_hostfn_lock)
#define hostfn_publish(n) InterlockedExchange(&g_hostfn_count, (n))
#define hostfn_count() InterlockedCompareExchange(&g_hostfn_count, 0, 0)
#else
#include <pthread.h>
static pthread_mutex_t g_hostfn_lock = PTHREAD_MUTEX_INITIALIZER;
#define hostfn_lock() pthread_mutex_lock(&g_hostfn_lock)
#define hostfn_unlock() pthread_mutex_unlock(&g_hostfn_lock)
#define hostfn_publish(n) __atomic_store_n(&g_hostfn_count, (n), __ATOMIC_RELEASE)
#define hostfn_count() __atomic_load_n(&g_hostfn_count, __ATOMIC_ACQUIRE)
#endif

uint64_t x2_rt_host_callable(x2_hle_fn fn, const void *ctx)
{
    hostfn_lock();
    long n = g_hostfn_count;
    for (long i = 0; i < n; i++)
        if (g_hostfn[i].fn == fn && g_hostfn[i].ctx == ctx) {
            hostfn_unlock();
            return HOSTFN_BASE + (uint64_t)i * HOSTFN_STRIDE;
        }
    if (n >= (long)HOSTFN_MAX) {
        hostfn_unlock();
        fprintf(stderr, "x2: host function addresses exhausted (%u)\n", HOSTFN_MAX);
        abort();
    }
    g_hostfn[n].fn = fn;
    g_hostfn[n].ctx = ctx;
    hostfn_publish(n + 1);                 /* write the slot before publishing the count */
    hostfn_unlock();
    return HOSTFN_BASE + (uint64_t)n * HOSTFN_STRIDE;
}

const void *x2_rt_host_ctx(void) { return t_hostfn_ctx; }

#ifdef _WIN32
static __declspec(thread) uint16_t t_fpu_cw = 0x027F;
#else
static _Thread_local uint16_t t_fpu_cw = 0x027F;
#endif
uint16_t x2_fpu_cw(void) { return t_fpu_cw; }
void x2_fpu_set_cw(uint16_t cw) { t_fpu_cw = cw; }

static loaded_module g_modules[64];
static uint32_t g_module_count;
static void rebind_guest_exports(void);

static void default_unresolved(CPU *c, uint64_t target)
{
    fprintf(stderr, "x2: no executable target %#llx (rip %#llx)\n",
            (unsigned long long)target, (unsigned long long)x2_where(c));
    abort();
}

void (*x2_unresolved_hook)(CPU *c, uint64_t target) = default_unresolved;

static int ieq(const char *a, const char *b)
{
    for (; *a && *b; a++, b++) {
        char x = *a >= 'A' && *a <= 'Z' ? *a + 32 : *a, y = *b >= 'A' && *b <= 'Z' ? *b + 32 : *b;
        if (x != y) return 0;
    }
    return *a == *b;
}

static void hle_missing(CPU *c, uint32_t i)
{
    const import_binding *b = &g_bindings[i];
    uint64_t base = x2_rt_module_handle(b->dll);
    uint64_t target = base ? x2_rt_export(base, b->name) : 0;
    if (target) {
        dispatch(c, target);       /* the DLL's ret consumes the original caller's return address */
        return;
    }
    fprintf(stderr, "x2: unimplemented import %s!%s (rip %#llx)\n", b->dll, b->name,
            (unsigned long long)x2_where(c));
    if (getenv("X2_PERMISSIVE")) {
        /* Bring-up mode: answer as a zero-returning stub instead of aborting.
         * The guest caller cleans its own stack, and x2_hle_return drops the
         * return address the import call pushed. */
        x2_hle_return(c, 0);
        return;
    }
    x2_unresolved_hook(c, HLE_SENTINEL(i));
}

static int bind_imports(const x2_image *im, const x2_aot_module *code, const x2_hle_entry *const *tables)
{
    uint32_t count = code ? code->import_count : HLE_COUNT;
    uint64_t total = (uint64_t)g_binding_count + count;
    if (total > UINT32_MAX || total > SIZE_MAX / sizeof *g_bindings) return -1;
    import_binding *grown = total ? realloc(g_bindings, (size_t)total * sizeof *grown) : g_bindings;
    if (total && !grown) return -1;
    g_bindings = grown;
    for (uint32_t i = 0; i < count; i++) {
        x2_guest_import imp;
        if (code) code->import_at(i, &imp);
        else {
            imp.slot = recomp_imports[i].slot;
            imp.dll = recomp_imports[i].dll;
            imp.name = recomp_imports[i].name;
        }
        uint64_t base = (uint64_t)(uintptr_t)im->base;
        if (imp.slot < base || imp.slot - base > im->size || im->size - (imp.slot - base) < 8) return -1;
        uint32_t index = g_binding_count + i;
        uint64_t sentinel = HLE_SENTINEL(index);
        memcpy((void *)(uintptr_t)imp.slot, &sentinel, 8);
        import_binding *binding = &g_bindings[index];
        binding->dll = imp.dll;
        binding->name = imp.name;
        binding->slot = imp.slot;
        binding->owner = base;
        binding->hle = NULL;
        for (const x2_hle_entry *const *t = tables; *t && !binding->hle; t++)
            for (const x2_hle_entry *e = *t; e->name; e++)
                if (ieq(e->dll, imp.dll) && strcmp(e->name, imp.name) == 0) {
                    binding->hle = e->fn;
                    break;
                }
        if (!binding->hle)
            for (const x2_hle_entry *const *t = tables; *t && !binding->hle; t++)
                for (const x2_hle_entry *e = *t; e->name; e++)
                    if (ieq(e->dll, imp.dll) && e->name[0] == '*' && e->name[1] == 0) {
                        binding->hle = e->fn;
                        break;
                    }
    }
    g_binding_count += count;
    return 0;
}

int x2_rt_load(const uint8_t *pe, size_t len, const x2_hle_entry *const *tables, x2_image *im)
{
    if (g_module_count) return -1;
    g_tables = tables;
    const char *watch = getenv("X2_WATCH");
    if (watch) x2_rt_watch_addr = strtoull(watch, NULL, 16);
#ifndef X2_MEMORY_WATCH
    if (watch) fprintf(stderr, "x2: X2_WATCH is ignored: this build has no write watch (-DX2_MEMORY_WATCH)\n");
#endif
    if (x2_pe64_map(pe, len, 1, im)) return -1;
    if (bind_imports(im, NULL, tables)) {
        x2_pe64_unmap(im);
        free(g_bindings);
        g_bindings = NULL;
        g_binding_count = 0;
        return -1;
    }
    g_modules[0] = (loaded_module){ *im, NULL };
    g_module_count = 1;
    rebind_guest_exports();
    g_image_delta = im->delta;
    es3_eh_image_base = (uint64_t)(uintptr_t)im->base;
    return 0;
}

int x2_rt_load_aot(const x2_aot_module *code, const x2_hle_entry *const *tables, x2_image *im)
{
    if (!g_module_count || g_module_count == 64 || !code || !code->lookup ||
        !code->name || (code->import_count && !code->import_at) || x2_rt_module_handle(code->name)) return -1;
    if (x2_pe64_map(code->pe, code->pe_len, 1, im)) return -1;
    if (bind_imports(im, code, tables)) { x2_pe64_unmap(im); return -1; }
    g_modules[g_module_count++] = (loaded_module){ *im, code };
    rebind_guest_exports();
    return 0;
}

void x2_rt_unload(x2_image *im)
{
    if (g_module_count && im->base == g_modules[0].image.base) {
        for (uint32_t i = g_module_count; i > 0; i--) x2_pe64_unmap(&g_modules[i - 1].image);
        im->base = NULL;
        g_module_count = g_binding_count = 0;
        free(g_bindings);
        g_bindings = NULL;
        return;
    }
    for (uint32_t i = 1; i < g_module_count; i++)
        if (im->base == g_modules[i].image.base) {
            memmove(&g_modules[i], &g_modules[i + 1], (g_module_count - i - 1) * sizeof *g_modules);
            g_module_count--;
            break;
        }
    x2_pe64_unmap(im);
    rebind_guest_exports();
}

static const char *basename_of(const char *name)
{
    const char *out = name;
    for (const char *p = name; *p; p++) if (*p == '/' || *p == '\\') out = p + 1;
    return out;
}

/* ---- Dynamic loading of DLLs implemented only by HLE ----
 * A DLL the game gets through LoadLibrary/GetProcAddress (xinput1_4.dll, for example) has no guest image. LoadLibrary
 * gets a pseudo handle (a registered host-callable address that stops if called), GetProcAddress the callable address of the HLE function. */
static struct { const char *dll; uint64_t handle; } g_hle_modules[32];
static uint32_t g_hle_module_count;

static void hle_module_called(CPU *c)
{
    (void)c;
    fprintf(stderr, "x2: an HLE module handle was called as a function\n");
    abort();
}

/* "xinput1_4" and "xinput1_4.dll" are equivalent, matching LoadLibrary's default extension */
static int dll_name_equal(const char *name, const char *dll)
{
    const char *base = basename_of(name);
    if (ieq(base, dll)) return 1;
    size_t n = strlen(base), m = strlen(dll);
    if (strchr(base, '.') || m != n + 4 || !ieq(dll + n, ".dll")) return 0;
    for (size_t i = 0; i < n; i++) {
        char x = base[i] >= 'A' && base[i] <= 'Z' ? base[i] + 32 : base[i];
        char y = dll[i] >= 'A' && dll[i] <= 'Z' ? dll[i] + 32 : dll[i];
        if (x != y) return 0;
    }
    return 1;
}

uint64_t x2_rt_hle_module(const char *name, int load)
{
    if (!name) return 0;
    hostfn_lock();
    uint64_t handle = 0;
    for (uint32_t i = 0; i < g_hle_module_count && !handle; i++)
        if (dll_name_equal(name, g_hle_modules[i].dll)) handle = g_hle_modules[i].handle;
    for (const x2_hle_entry *const *t = g_tables; load && !handle && t && *t; t++)
        for (const x2_hle_entry *e = *t; e->name && !handle; e++)
            if (dll_name_equal(name, e->dll) && g_hle_module_count < sizeof g_hle_modules / sizeof *g_hle_modules) {
                hostfn_unlock();
                handle = x2_rt_host_callable(hle_module_called, e->dll);
                hostfn_lock();
                g_hle_modules[g_hle_module_count].dll = e->dll;
                g_hle_modules[g_hle_module_count++].handle = handle;
            }
    hostfn_unlock();
    return handle;
}

uint64_t x2_rt_hle_export(uint64_t module, const char *name)
{
    const char *dll = NULL;
    hostfn_lock();
    for (uint32_t i = 0; i < g_hle_module_count; i++)
        if (g_hle_modules[i].handle == module) dll = g_hle_modules[i].dll;
    hostfn_unlock();
    if (!dll || !name || name[0] == '#') return 0;
    for (const x2_hle_entry *const *t = g_tables; t && *t; t++)
        for (const x2_hle_entry *e = *t; e->name; e++)
            if (ieq(e->dll, dll) && !strcmp(e->name, name)) return x2_rt_host_callable(e->fn, NULL);
    for (const x2_hle_entry *const *t = g_tables; t && *t; t++)
        for (const x2_hle_entry *e = *t; e->name; e++)
            if (ieq(e->dll, dll) && e->name[0] == '*' && e->name[1] == 0)
                return x2_rt_host_callable(e->fn, NULL);
    return 0;
}

uint32_t x2_rt_module_count(void) { return g_module_count; }
const x2_image *x2_rt_module_image(uint32_t index)
{
    return index < g_module_count ? &g_modules[index].image : NULL;
}

int x2_rt_module_depends(uint32_t from, uint32_t on)
{
    if (from >= g_module_count || !on || on >= g_module_count) return 0;
    const x2_aot_module *code = g_modules[from].code;
    uint32_t n = code ? code->import_count : HLE_COUNT;
    for (uint32_t i = 0; i < n; i++) {
        x2_guest_import imp;
        if (code) code->import_at(i, &imp);
        else imp.dll = recomp_imports[i].dll;
        if (ieq(basename_of(imp.dll), basename_of(g_modules[on].code->name))) return 1;
    }
    return 0;
}

uint64_t x2_rt_module_handle(const char *name)
{
    if (!name) return g_module_count ? (uint64_t)(uintptr_t)g_modules[0].image.base : 0;
    /* LoadLibrary's rule: a file name without an extension gets ".dll"; a trailing '.' means there really is none
     * (IL2CPP's P/Invoke loads the bare name from DllImport, e.g. "cri_ware_unity"). */
    const char *base = basename_of(name);
    char with_ext[260];
    if (!strchr(base, '.') && strlen(base) + 5 <= sizeof with_ext) {
        snprintf(with_ext, sizeof with_ext, "%s.dll", base);
        base = with_ext;
    }
    for (uint32_t i = 1; i < g_module_count; i++)
        if (ieq(base, basename_of(g_modules[i].code->name)))
            return (uint64_t)(uintptr_t)g_modules[i].image.base;
    return 0;
}

uint64_t x2_rt_module_base(uint64_t address)
{
    for (uint32_t i = 0; i < g_module_count; i++) {
        uint64_t base = (uint64_t)(uintptr_t)g_modules[i].image.base;
        if (address >= base && address - base < g_modules[i].image.size) return base;
    }
    return 0;
}

const char *x2_rt_module_name(uint64_t base)
{
    for (uint32_t i = 1; i < g_module_count; i++)
        if (base == (uint64_t)(uintptr_t)g_modules[i].image.base) return g_modules[i].code->name;
    return NULL;
}

static const uint8_t *image_range(const x2_image *im, uint64_t rva, uint64_t n)
{
    return rva <= im->size && n <= im->size - rva ? im->base + rva : NULL;
}

static uint32_t u32(const void *p) { uint32_t v; memcpy(&v, p, 4); return v; }
static uint16_t u16(const void *p) { uint16_t v; memcpy(&v, p, 2); return v; }

uint64_t x2_rt_export(uint64_t base, const char *name)
{
    const x2_image *im = NULL;
    for (uint32_t i = 0; i < g_module_count; i++)
        if (base == (uint64_t)(uintptr_t)g_modules[i].image.base) im = &g_modules[i].image;
    if (!im || !name) return 0;
    const uint8_t *opt = im->base + u32(im->base + 0x3c) + 24;
    uint32_t rva = u32(opt + 112), size = u32(opt + 116);
    const uint8_t *dir = image_range(im, rva, size);
    if (!rva || size < 40 || !dir) return 0;
    uint32_t first = u32(dir + 16), nf = u32(dir + 20), nn = u32(dir + 24);
    const uint8_t *funcs = image_range(im, u32(dir + 28), (uint64_t)nf * 4);
    const uint8_t *names = image_range(im, u32(dir + 32), (uint64_t)nn * 4);
    const uint8_t *ords = image_range(im, u32(dir + 36), (uint64_t)nn * 2);
    if (!funcs || !names || !ords) return 0;
    uint32_t index = nf;
    if (name[0] == '#') {
        char *end;
        unsigned long ordinal = strtoul(name + 1, &end, 10);
        if (!*end && ordinal >= first && (uint64_t)ordinal - first < nf) index = (uint32_t)ordinal - first;
    } else {
        for (uint32_t i = 0; i < nn; i++) {
            uint32_t nrva = u32(names + 4 * i);
            const uint8_t *s = image_range(im, nrva, 1);
            if (s && memchr(s, 0, im->size - nrva) && !strcmp((const char *)s, name)) {
                index = u16(ords + 2 * i);
                break;
            }
        }
    }
    if (index >= nf) return 0;
    uint32_t target = u32(funcs + 4 * index);
    if (!target || !image_range(im, target, 1)) return 0;
    if (target >= rva && (uint64_t)target - rva < size) {
        fprintf(stderr, "x2: forwarded export %s not supported yet\n", name);
        return 0;
    }
    return base + target;
}

static void rebind_guest_exports(void)
{
    /* A DLL's IAT can also point at exported data, so a function sentinel "resolved when called" cannot be used throughout.
     * Once the module is loaded the actual guest VA is written; only HLE keeps using the host dispatch table's sentinels. */
    for (uint32_t i = 0; i < g_binding_count; i++) {
        import_binding *b = &g_bindings[i];
        if (x2_rt_module_base(b->slot) != b->owner) continue;
        uint64_t target = 0, base = b->hle ? 0 : x2_rt_module_handle(b->dll);
        if (base) target = x2_rt_export(base, b->name);
        uint64_t value = target ? target : HLE_SENTINEL(i);
        if (target && getenv("X2_TRACE_PROC"))
            fprintf(stderr, "x2: rebind %s!%s base=%#llx hle=%p target=%#llx\n",
                    b->dll, b->name, (unsigned long long)base, (void *)b->hle,
                    (unsigned long long)target);
        memcpy((void *)(uintptr_t)b->slot, &value, 8);
    }
}

static x2_guest_fn *lookup(uint64_t va)
{
    uint32_t lo = 0, hi = recomp_dispatch_count;
    while (lo < hi) {
        uint32_t mid = (lo + hi) / 2;
        if (recomp_dispatch_table[mid].va < va) lo = mid + 1;
        else hi = mid;
    }
    return lo < recomp_dispatch_count && recomp_dispatch_table[lo].va == va ? recomp_dispatch_table[lo].fn : NULL;
}

/* Crash diagnostics: each thread's current CPU and its last 32 dispatch targets */
static _Thread_local CPU *t_cpu;
static _Thread_local uint64_t t_ring[32];
static _Thread_local unsigned t_ring_pos;
CPU *x2_rt_current_cpu(void) { return t_cpu; }
uint64_t x2_rt_watch_addr;   /* X2_WATCH=<hex>: report 32/64-bit writes to that guest address (needs -DX2_MEMORY_WATCH) */

/* X2_MISALIGNED_LOG=<file> (diagnostic, relative to $HOME/Documents): the code
 * locations whose guest accesses crossed a 16-byte boundary ("x", which one
 * LDAPR/STLR cannot do) or went to address 0 ("n"), with counts, rewritten
 * every 600 frames.  tools/misaligned_sites.py turns the offsets into guest
 * functions.  site_hit may not call anything (see the misaligned accessors). */
#if defined(__APPLE__) && defined(__aarch64__)
#define SITES (1u << 15)
static struct { uint64_t pc; uint32_t n; } g_sites[SITES];      /* pc: return address, bit 63 for address 0 */
static int g_sites_on;
static inline __attribute__((always_inline)) void site_hit(uint64_t pc)
{
    if (__builtin_expect(!g_sites_on, 1)) return;
    uint32_t h = (uint32_t)((pc * 0x9E3779B97F4A7C15ull) >> 49);
    for (int k = 0; k < 32; k++, h = (h + 1) & (SITES - 1)) {
        uint64_t was = __atomic_load_n(&g_sites[h].pc, __ATOMIC_RELAXED);
        if (!was && __atomic_compare_exchange_n(&g_sites[h].pc, &was, pc, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) was = pc;
        if (was == pc) { __atomic_fetch_add(&g_sites[h].n, 1, __ATOMIC_RELAXED); return; }
    }
}
#define SITE_HIT(flag) site_hit((uint64_t)(uintptr_t)__builtin_return_address(0) | (flag))
#include <mach-o/dyld.h>
void x2_rt_sites_report(uint64_t frame)
{
    static const char *file; static int init;
    if (!init) { init = 1; file = getenv("X2_MISALIGNED_LOG"); g_sites_on = file && *file; }
#ifdef X2_MEMORY_TSO
    extern uint64_t x2_rt_fixups(void);
    if (frame % 600 == 0) {
        static uint64_t seen;
        uint64_t n = x2_rt_fixups();
        if (n - seen > 600) fprintf(stderr, "x2 memory: access faults handled per frame %.1f (tools/misaligned_sites.py)\n", (double)(n - seen) / 600);
        seen = n;
    }
#endif
    if (!g_sites_on || frame % 600) return;
    char path[1200];
    const char *home = getenv("HOME");
    snprintf(path, sizeof path, "%s/Documents/%s", home ? home : ".", file);
    FILE *f = fopen(path, "w");
    if (!f) return;
    uint64_t base = (uint64_t)(uintptr_t)_dyld_get_image_header(0);
    for (uint32_t i = 0; i < SITES; i++) {
        uint64_t pc = g_sites[i].pc;
        if (pc) fprintf(f, "%c %llx %u\n", pc >> 63 ? 'n' : 'x', (unsigned long long)((pc & ~(1ull << 63)) - base), g_sites[i].n);
    }
    fclose(f);
}
#else
#define SITE_HIT(flag) ((void)0)
void x2_rt_sites_report(uint64_t frame) { (void)frame; }
#endif

void x2_mem_null(const char *what)
{
    SITE_HIT(1ull << 63);
    static int on = -1;
    if (on < 0) on = getenv("X2_TRACE_MEM") != NULL;
    if (on)
        fprintf(stderr, "x2 mem: %s(0) tid %lu rip %#llx rbp %#llx\n", what, x2_rt_current_tid(),
                (unsigned long long)x2_rt_current_rip(), (unsigned long long)x2_rt_current_rbp());
}

void x2_watch_hit(uint64_t a, uint64_t v, int bytes)
{
    fprintf(stderr, "x2 watch: write%d(%#llx) value=%#llx rip=%#llx\n", bytes,
            (unsigned long long)a, (unsigned long long)v, (unsigned long long)x2_rt_current_rip());
}

#if defined(X2_MEMORY_TSO) && !(defined(_MSC_VER) && !defined(__clang__))
/* Misaligned TSO accesses (x2_memory.h).  With FEAT_LSE2 an LDAPR/STLR that
 * stays inside one aligned 16-byte block may be misaligned and is still a
 * single-copy-atomic acquire/release -- closer to x86 (atomic within a cache
 * line) than the fallback, and one instruction.  The fallback, for hosts
 * without LSE2 and for accesses crossing 16 bytes, is a plain access between
 * fences (ordered, not atomic).  Game A makes about four million misaligned
 * 64-bit reads a second (PGO counts, 2026-11-18).  Inline assembly, because C
 * atomics assume natural alignment.
 *
 * These functions must not call anything: with preserve_all, a call on any
 * path, even one never taken, makes the function save and restore some sixty
 * registers (a kilobyte of traffic) every time.  So LSE2 is read before main,
 * not on first use. */
#if defined(__APPLE__) && defined(__aarch64__)
#include <sys/sysctl.h>
static int g_lse2;
__attribute__((constructor)) static void read_lse2(void)
{
    int v = 0; size_t n = sizeof v;
    g_lse2 = sysctlbyname("hw.optional.arm.FEAT_LSE2", &v, &n, NULL, 0) == 0 && v;
}
#define X2_LSE2_ACCESS(n, ld, st, reg) \
    static inline int lse2_rd##n(uint64_t a, uint##n##_t *v) { \
        if ((a & 15) + n / 8 > 16 || !g_lse2) return 0; \
        uint64_t r; __asm__ volatile(ld " %" reg "0, [%1]" : "=r"(r) : "r"(a) : "memory"); \
        *v = (uint##n##_t)r; return 1; } \
    static inline int lse2_wr##n(uint64_t a, uint##n##_t v) { \
        if ((a & 15) + n / 8 > 16 || !g_lse2) return 0; \
        __asm__ volatile(st " %" reg "0, [%1]" : : "r"((uint64_t)v), "r"(a) : "memory"); return 1; }
X2_LSE2_ACCESS(16, "ldaprh", "stlrh", "w")
X2_LSE2_ACCESS(32, "ldapr", "stlr", "w")
X2_LSE2_ACCESS(64, "ldapr", "stlr", "x")
#undef X2_LSE2_ACCESS
#else
#define lse2_rd16(a, v) 0
#define lse2_rd32(a, v) 0
#define lse2_rd64(a, v) 0
#define lse2_wr16(a, v) 0
#define lse2_wr32(a, v) 0
#define lse2_wr64(a, v) 0
#endif
#define X2_MISALIGNED(T, n) \
    T x2_rd##n##_misaligned(uint64_t a) { T v; if (lse2_rd##n(a, &v)) return v; SITE_HIT(0); \
                                          memcpy(&v, (const void *)(uintptr_t)a, sizeof v); \
                                          X2_MEMORY_READ_FENCE(); return v; } \
    void x2_wr##n##_misaligned(uint64_t a, T v) { if (lse2_wr##n(a, v)) return; SITE_HIT(0); X2_MEMORY_WRITE_FENCE(); \
                                                  memcpy((void *)(uintptr_t)a, &v, sizeof v); }
X2_MISALIGNED(uint16_t, 16)
X2_MISALIGNED(uint32_t, 32)
X2_MISALIGNED(uint64_t, 64)
#undef X2_MISALIGNED
#endif
uint64_t x2_rt_current_rip(void) { return x2_where(t_cpu); }
uint64_t x2_rt_current_rbp(void) { return t_cpu ? t_cpu->rbp : 0; }
unsigned long x2_rt_current_tid(void) { return host_tid(); }

static void crash_report(const char *why)
{
    CPU *c = t_cpu;
    fprintf(stderr, "x2 crash: %s\n", why);
    if (c) {
        fprintf(stderr, "  host tid %lu\n", host_tid());
        fprintf(stderr, "  guest rip %#llx  rsp %#llx\n", (unsigned long long)c->rip, (unsigned long long)c->rsp);
        fprintf(stderr, "  rax %#llx rcx %#llx rdx %#llx rbx %#llx\n  rsi %#llx rdi %#llx r8 %#llx r9 %#llx\n",
                (unsigned long long)c->rax, (unsigned long long)c->rcx, (unsigned long long)c->rdx,
                (unsigned long long)c->rbx, (unsigned long long)c->rsi, (unsigned long long)c->rdi,
                (unsigned long long)c->r8, (unsigned long long)c->r9);
    }
    fprintf(stderr, "  last dispatch targets (newest last):");
    for (unsigned i = 0; i < 32; i++) {
        uint64_t t = t_ring[(t_ring_pos + i) % 32];
        if (t) fprintf(stderr, " %#llx", (unsigned long long)t);
    }
    fprintf(stderr, "\n");
    /* show import stubs among them by name (each only once) */
    for (unsigned i = 0; i < 32; i++) {
        uint64_t t = t_ring[(t_ring_pos + i) % 32];
        if (t < HLE_BASE || t >= HLE_BASE + (uint64_t)g_binding_count * HLE_STRIDE ||
            (t - HLE_BASE) % HLE_STRIDE) continue;
        int dup = 0;
        for (unsigned j = 0; j < i; j++) dup |= t_ring[(t_ring_pos + j) % 32] == t;
        if (dup) continue;
        const import_binding *b = &g_bindings[(t - HLE_BASE) / HLE_STRIDE];
        fprintf(stderr, "    %#llx = %s!%s\n", (unsigned long long)t, b->dll, b->name);
    }
    if (c) {
        fprintf(stderr, "  guest stack:");
        for (unsigned k = 0; k < 64; k++) {
            uint64_t v = rd64(c->rsp + 8ull * k);
            if (x2_rt_module_base(v))
                fprintf(stderr, " [%u]%#llx", k, (unsigned long long)v);
        }
        fprintf(stderr, "\n");
    }
    fflush(stderr);
}

#ifdef _WIN32
static LONG CALLBACK on_veh(EXCEPTION_POINTERS *e)
{
    if (e->ExceptionRecord->ExceptionCode == 0xc0000005u && getenv("X2_VEH")) {
        fprintf(stderr, "x2 veh: rip=%p access=%llu addr=%p guest=%#llx\n",
                e->ExceptionRecord->ExceptionAddress,
                (unsigned long long)e->ExceptionRecord->ExceptionInformation[0],
                (void *)(uintptr_t)e->ExceptionRecord->ExceptionInformation[1],
                (unsigned long long)(t_cpu ? t_cpu->rip : 0));
        uint64_t base = (uint64_t)(uintptr_t)GetModuleHandleW(NULL);
        uint64_t sp = (uint64_t)e->ContextRecord->Rsp;
        fprintf(stderr, "  raw stack:");
        for (int i = 0; i < 40; i++) {
            uint64_t v;
            memcpy(&v, (const void *)(uintptr_t)(sp + 8ull * i), 8);
            if (v >= base && v < base + 0x2d000000ull)
                fprintf(stderr, " [%d]%#llx", i, (unsigned long long)(v - base));
        }
        fprintf(stderr, "\n");
    }
    return EXCEPTION_CONTINUE_SEARCH;
}

static LONG WINAPI on_crash(EXCEPTION_POINTERS *e)
{
    char why[96];
    snprintf(why, sizeof why, "exception %#lx at host address %p", e->ExceptionRecord->ExceptionCode,
             e->ExceptionRecord->ExceptionAddress);
    crash_report(why);
    {
        void *frames[32];
        USHORT n = RtlCaptureStackBackTrace(1, 32, frames, NULL);
        uint64_t base = (uint64_t)(uintptr_t)GetModuleHandleW(NULL);
        fprintf(stderr, "  host base %#llx fault %#llx access=%#llx/%#llx\n",
                (unsigned long long)base,
                (unsigned long long)(uintptr_t)e->ExceptionRecord->ExceptionAddress,
                (unsigned long long)e->ExceptionRecord->ExceptionInformation[0],
                (unsigned long long)e->ExceptionRecord->ExceptionInformation[1]);
        fprintf(stderr, "  host backtrace:");
        for (USHORT i = 0; i < n; i++)
            fprintf(stderr, " %#llx", (unsigned long long)(uintptr_t)frames[i]);
        fprintf(stderr, "\n");
        {
            /* At a crash t_cpu may point to an outer CPU and the guest rip is old; look up the lifted function
             * nearest to the host PC to find the guest code that really failed. */
            uint64_t pc = (uint64_t)(uintptr_t)e->ExceptionRecord->ExceptionAddress;
            uint32_t best = 0;
            uint64_t bestfn = 0;
            for (uint32_t i = 0; i < recomp_dispatch_count; i++) {
                uint64_t fn = (uint64_t)(uintptr_t)recomp_dispatch_table[i].fn;
                if (fn <= pc && fn >= bestfn) { bestfn = fn; best = i; }
            }
            if (bestfn)
                fprintf(stderr, "  nearest lifted: guest %#llx host %#llx +%#llx\n",
                        (unsigned long long)recomp_dispatch_table[best].va,
                        (unsigned long long)bestfn, (unsigned long long)(pc - bestfn));
        }
    }
    return EXCEPTION_CONTINUE_SEARCH;
}

/* MSVC's abort() raises SIGABRT and then __fastfail, bypassing the unhandled exception filter */
static void on_abort(int sig)
{
    (void)sig;
    crash_report("abort()");
}

void x2_rt_install_crash_handler(void)
{
    SetUnhandledExceptionFilter(on_crash);
    if (getenv("X2_VEH")) AddVectoredExceptionHandler(1, on_veh);
    signal(SIGABRT, on_abort);
}
#else
#include <dlfcn.h>
#include <execinfo.h>
/* Host frames of the crashing thread (an abort inside libc, the graphics
 * layer or an HLE function has no guest rip of its own). */
static void host_backtrace(void)
{
    void *frames[48];
    int n = backtrace(frames, 48);
    fprintf(stderr, "  host backtrace:\n");
    for (int i = 0; i < n; i++) {
        Dl_info info;
        if (dladdr(frames[i], &info) && info.dli_fname) {
            const char *slash = strrchr(info.dli_fname, '/');
            fprintf(stderr, "    %s+%#llx %s\n", slash ? slash + 1 : info.dli_fname,
                    (unsigned long long)((uintptr_t)frames[i] - (uintptr_t)info.dli_fbase),
                    info.dli_sname ? info.dli_sname : "-");
        } else fprintf(stderr, "    %p\n", frames[i]);
    }
    fflush(stderr);
}
#if defined(__APPLE__) && defined(__aarch64__) && defined(X2_MEMORY_TSO)
#include <sys/ucontext.h>
/* The faults the untested guest accessors take (x2_memory.h, X2_MEMORY_FAULT):
 * a load-acquire or store-release that crosses a 16-byte block, or goes to
 * address 0.  Decodes the instruction, does the access as the tested form
 * would (plain access and barrier; 0 for address 0) and steps over it.
 * Returns 0 for any other fault: that is a crash. */
static _Atomic uint64_t g_fixups;
static int fixup_access(ucontext_t *uc)
{
    __typeof__(uc->uc_mcontext->__ss) *r = &uc->uc_mcontext->__ss;
    uint32_t op = *(const uint32_t *)(uintptr_t)r->__pc, size = op >> 30, rn = op >> 5 & 31, rt = op & 31;
    int64_t imm = 0;
    int store, sign = 0;
    if ((op & 0x3ffffc00) == 0x38bfc000 || (op & 0x3ffffc00) == 0x08dffc00) store = 0;      /* LDAPR, LDAR */
    else if ((op & 0x3ffffc00) == 0x089ffc00) store = 1;                                    /* STLR */
    else if ((op & 0x3f200c00) == 0x19000000) {                                             /* STLUR, LDAPUR, LDAPURS* */
        uint32_t opc = op >> 22 & 3;
        store = opc == 0; sign = opc == 2 ? 64 : opc == 3 ? 32 : 0;
        imm = (int32_t)(op << 11) >> 23;
    } else return 0;
    uint64_t *x = r->__x;                       /* x0..x28, then fp, lr, sp follow in the structure */
#define REG(n) ((n) < 29 ? x[n] : (n) == 29 ? r->__fp : (n) == 30 ? r->__lr : r->__sp)
    uint64_t a = REG(rn) + (uint64_t)imm, v = 0;
    uint32_t bytes = 1u << size;
    if (a && (a & 15) + bytes <= 16) return 0;  /* not a case it could not do: the address is bad */
    if (store) {
        v = rt == 31 ? 0 : REG(rt);
        if (a) { atomic_thread_fence(memory_order_release); memcpy((void *)(uintptr_t)a, &v, bytes); }
    } else {
        if (a) { memcpy(&v, (const void *)(uintptr_t)a, bytes); atomic_thread_fence(memory_order_acquire); }
        if (sign) {
            unsigned s = 64 - 8 * bytes;
            v = (uint64_t)((int64_t)(v << s) >> s);
            if (sign == 32) v = (uint32_t)v;
        }
        if (rt < 29) x[rt] = v;
        else if (rt == 29) r->__fp = v;
        else if (rt == 30) r->__lr = v;
    }
#undef REG
    site_hit((r->__pc + 4) | (a ? 0 : 1ull << 63));
    r->__pc += 4;
    atomic_fetch_add_explicit(&g_fixups, 1, memory_order_relaxed);
    return 1;
}
/* Both cases once at startup, so that a system that delivers them differently shows at once. */
static void fixup_self_test(void)
{
    static uint8_t block[48] __attribute__((aligned(16)));
    uint64_t want = 0x1122334455667788ull, got = 1, zero = 1;
    uint8_t *p = block + 12;
    __asm__ volatile("stlr %0, [%1]" : : "r"(want), "r"(p) : "memory");
    __asm__ volatile(".arch_extension rcpc\nldapr %0, [%1]" : "=r"(got) : "r"(p) : "memory");
    __asm__ volatile("ldapr %0, [%1]" : "=r"(zero) : "r"((uint64_t)0) : "memory");
    int ok = got == want && !zero && !memcmp(p, &want, 8);
    fprintf(stderr, "x2 memory: access faults %s\n", ok ? "handled" : "NOT handled");
    if (!ok) abort();
}
uint64_t x2_rt_fixups(void) { return atomic_load_explicit(&g_fixups, memory_order_relaxed); }
#endif

static void on_signal(int sig, siginfo_t *si, void *uc)
{
#if defined(__APPLE__) && defined(__aarch64__) && defined(X2_MEMORY_TSO)
    if ((sig == SIGBUS || sig == SIGSEGV) && fixup_access(uc)) return;
#endif
    (void)uc;
    char why[96];
    snprintf(why, sizeof why, "signal %d, address %p", sig, si->si_addr);
    crash_report(why);
    host_backtrace();
    signal(sig, SIG_DFL);
    raise(sig);
}

void x2_rt_install_crash_handler(void)
{
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_signal;
    sa.sa_flags = SA_SIGINFO;
    sigaction(SIGSEGV, &sa, NULL);
    sigaction(SIGBUS, &sa, NULL);
    sigaction(SIGILL, &sa, NULL);
    sigaction(SIGABRT, &sa, NULL);
#if defined(__APPLE__) && defined(__aarch64__) && defined(X2_MEMORY_TSO)
    fixup_self_test();
#endif
}
#endif

/* Optional address probe: X2_PROBE=14012abd0,140f81420.  Every call to a
 * probed target is printed with its argument registers (X2_PROBE_QUIET=1
 * leaves the printing out), and the last rcx seen is kept for X2_PEEK's
 * "@<target>" base, so an object reached only through a caller's `this` can
 * still be watched. */
static uint64_t g_probe[32];
static volatile uint64_t g_probe_rcx[32];
static int g_nprobe = -1;
static int g_probe_quiet;
static int probe_hit(uint64_t target);
static int probe_index(uint64_t target)
{
    (void)probe_hit(0);
    for (int i = 0; i < g_nprobe; i++)
        if (g_probe[i] == target) return i;
    return -1;
}
uint64_t x2_rt_probe_rcx(uint64_t target)
{
    int i = probe_index(target);
    return i < 0 ? 0 : g_probe_rcx[i];
}

/* X2_PROBE_CALLERS=<n>: count the calls to each probed target by return
 * address (and, separately, by the low byte of rax at return: "<ret>/v<al>")
 * and print the counts every n frames (x2_rt_probe_report, called
 * from Present), then start over.  Comparing the windows shows which call
 * path stops calling a function when the program's behaviour changes. */
enum { PROBE_SLOTS = 512 };
static struct { uint64_t target, ret; uint32_t val, count; } g_callers[PROBE_SLOTS];
#define PROBE_CALL 0xFFFFFFFFu        /* val of a call count; otherwise the low byte of rax at return */
static int g_callers_every = -1;
#ifdef _WIN32
static SRWLOCK g_callers_lock = SRWLOCK_INIT;
#define callers_lock() AcquireSRWLockExclusive(&g_callers_lock)
#define callers_unlock() ReleaseSRWLockExclusive(&g_callers_lock)
#else
static pthread_mutex_t g_callers_lock = PTHREAD_MUTEX_INITIALIZER;
#define callers_lock() pthread_mutex_lock(&g_callers_lock)
#define callers_unlock() pthread_mutex_unlock(&g_callers_lock)
#endif
static void probe_count_caller(uint64_t target, uint64_t ret, uint32_t val)
{
    if (g_callers_every < 0) {
        const char *e = getenv("X2_PROBE_CALLERS");
        g_callers_every = e ? atoi(e) : 0;
    }
    if (g_callers_every <= 0) return;
    uint32_t h = (uint32_t)((ret ^ (target >> 4) ^ val) * 0x9E3779B1u) % PROBE_SLOTS;
    callers_lock();
    for (int k = 0; k < PROBE_SLOTS; k++) {
        uint32_t i = (h + k) % PROBE_SLOTS;
        if (g_callers[i].count && (g_callers[i].target != target || g_callers[i].ret != ret || g_callers[i].val != val)) continue;
        g_callers[i].target = target;
        g_callers[i].ret = ret;
        g_callers[i].val = val;
        g_callers[i].count++;
        break;
    }
    callers_unlock();
}
/* X2_CALL_HIST=<n> (with X2_PROBE set, so every call goes through
 * dispatch_slow): count calls per guest target, lock-free, and every n frames
 * append the non-zero counts to X2_CALL_HIST_LOG (relative to
 * $HOME/Documents unless absolute) as
 *   u64 frame, u32 entries, then entries x { u64 target, u32 count }
 * and clear the counts.  tools/call_hist.py lines the windows up with
 * x2_perf.csv and lists the functions whose call rate differs between two
 * states of the program -- a function called only in one of them points at
 * the code that switches. */
enum { HIST_SLOTS = 1 << 20 };
#if defined(_MSC_VER) && !defined(__clang__)
#define hist_load64(p) (*(volatile uint64_t *)(p))
#define hist_cas64(p, expect, v) ((uint64_t)_InterlockedCompareExchange64((volatile long long *)(p), (long long)(v), 0))
#define hist_add32(p) _InterlockedIncrement((volatile long *)(p))
#define hist_xchg32(p) ((uint32_t)_InterlockedExchange((volatile long *)(p), 0))
#else
#define hist_load64(p) __atomic_load_n((p), __ATOMIC_RELAXED)
#define hist_cas64(p, expect, v) (__atomic_compare_exchange_n((p), &(expect), (v), 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED) ? 0 : (expect))
#define hist_add32(p) __atomic_fetch_add((p), 1u, __ATOMIC_RELAXED)
#define hist_xchg32(p) __atomic_exchange_n((p), 0u, __ATOMIC_RELAXED)
#endif
static uint64_t *g_hist_key;
static uint32_t *g_hist_count;
static int g_hist_every = -1;
static FILE *g_hist_log;
static void call_hist_init(void)
{
    const char *e = getenv("X2_CALL_HIST");
    g_hist_every = e ? atoi(e) : 0;
    if (g_hist_every <= 0) return;
    const char *lp = getenv("X2_CALL_HIST_LOG");
    char path[1200];
    const char *home = getenv("HOME");
    if (!lp || !*lp) lp = "x2_calls.bin";
    if (lp[0] == '/' || !home) snprintf(path, sizeof path, "%s", lp);
    else snprintf(path, sizeof path, "%s/Documents/%s", home, lp);
    g_hist_key = calloc(HIST_SLOTS, sizeof *g_hist_key);
    g_hist_count = calloc(HIST_SLOTS, sizeof *g_hist_count);
    g_hist_log = fopen(path, "wb");
    if (!g_hist_key || !g_hist_count || !g_hist_log) {
        fprintf(stderr, "x2 call hist: cannot set up %s\n", path);
        g_hist_every = 0;
    }
}
static void call_hist_add(uint64_t target)
{
    uint32_t h = (uint32_t)((target * 0x9E3779B97F4A7C15ull) >> 44);
    for (uint32_t k = 0; k < 64; k++) {
        uint32_t i = (h + k) & (HIST_SLOTS - 1);
        uint64_t cur = hist_load64(&g_hist_key[i]);
        if (cur == 0) {
            uint64_t expect = 0;
            uint64_t prev = hist_cas64(&g_hist_key[i], expect, target);   /* 0: we claimed the slot */
            cur = prev ? prev : target;
        }
        if (cur == target) { hist_add32(&g_hist_count[i]); return; }
    }
}
static void call_hist_report(uint64_t frame)
{
    if (g_hist_every <= 0 || frame % (uint64_t)g_hist_every) return;
    uint32_t n = 0;
    for (uint32_t i = 0; i < HIST_SLOTS; i++) if (g_hist_count[i]) n++;
    fwrite(&frame, 8, 1, g_hist_log);
    fwrite(&n, 4, 1, g_hist_log);
    for (uint32_t i = 0; i < HIST_SLOTS; i++) {
        uint32_t c = hist_xchg32(&g_hist_count[i]);
        if (!c) continue;
        uint64_t t = hist_load64(&g_hist_key[i]);
        fwrite(&t, 8, 1, g_hist_log);
        fwrite(&c, 4, 1, g_hist_log);
        if (!--n) break;
    }
    /* n counted before the exchange: a call landing in between leaves the
     * record short by nothing but may add an entry we no longer write; pad so
     * the reader's count matches. */
    while (n--) { uint64_t z = 0; uint32_t zc = 0; fwrite(&z, 8, 1, g_hist_log); fwrite(&zc, 4, 1, g_hist_log); }
    fflush(g_hist_log);
}

void x2_rt_probe_report(uint64_t frame)
{
    call_hist_report(frame);
    if (g_callers_every <= 0 || frame % (uint64_t)g_callers_every) return;
    callers_lock();
    for (int t = 0; t < g_nprobe; t++) {
        char line[8192];
        int at = snprintf(line, sizeof line, "x2 callers: frame %llu target %#llx:",
                          (unsigned long long)frame, (unsigned long long)g_probe[t]);
        for (int i = 0; i < PROBE_SLOTS && at < (int)sizeof line - 40; i++)
            if (g_callers[i].count && g_callers[i].target == g_probe[t])
                at += g_callers[i].val == PROBE_CALL
                    ? snprintf(line + at, sizeof line - at, " %llx=%u",
                               (unsigned long long)g_callers[i].ret, g_callers[i].count)
                    : snprintf(line + at, sizeof line - at, " %llx/v%02x=%u",
                               (unsigned long long)g_callers[i].ret, g_callers[i].val, g_callers[i].count);
        fprintf(stderr, "%s\n", line);
    }
    memset(g_callers, 0, sizeof g_callers);
    callers_unlock();
}
static int probe_hit(uint64_t target)
{
    if (g_nprobe < 0) {
        g_nprobe = 0;
        const char *e = getenv("X2_PROBE");
        while (e && *e && g_nprobe < 32) {
            char *end;
            uint64_t v = strtoull(e, &end, 16);
            if (end != e) g_probe[g_nprobe++] = v;
            e = (*end == ',' || *end == ' ') ? end + 1 : end;
            if (*end == 0) break;
        }
        const char *q = getenv("X2_PROBE_QUIET");
        g_probe_quiet = q && q[0] == '1';
    }
    for (int i = 0; i < g_nprobe; i++)
        if (g_probe[i] == target) return 1;
    return 0;
}

/* Some switch tables jump into tiny return stubs that the lifter did not
 * include as separate functions.  Recognise the few exact encodings instead
 * of aborting: mov eax,imm32; ret / xor eax,eax; ret / ret. */
static int emulate_return_stub(CPU *c, uint64_t target)
{
    /* A call through a null or garbage function pointer must not sniff stale
     * bytes: only an address inside a loaded guest module can be a stub.  The
     * old code read target+1 unconditionally, so a call to 0 died with a host
     * access violation instead of the dispatcher's own message. */
    if (!target || !x2_rt_module_base(target)) return 0;
    uint8_t b0 = rd8(target), b1 = rd8(target + 1);
    if (b0 == 0xC3) {
        c->rsp += 8;
        return 1;
    }
    if (b0 == 0xB8 && rd8(target + 5) == 0xC3) {
        uint32_t v;
        memcpy(&v, (const void *)(uintptr_t)(target + 1), 4);
        c->rax = v;
        c->rsp += 8;
        return 1;
    }
    if ((b0 == 0x33 || b0 == 0x31) && b1 == 0xC0 && rd8(target + 2) == 0xC3) {
        c->rax = 0;
        c->rsp += 8;
        return 1;
    }
    return 0;
}

/* Linker-generated adjustor/jump thunks are not separate functions in the
 * catalog.  Follow the x64 forms MSVC's EH adjustors actually use:
 *   e9 rel32                      jmp func
 *   ff 25 rel32                   jmp qword ptr [rip+disp]
 *   48 8d 0d disp32               lea rcx,[rip+disp]
 *   48 8d 8? disp32               lea rcx,[reg+disp32]
 *   48 8b 8? disp32               mov rcx,[reg+disp32]
 *   48 8d/8b 4? disp8             same with a sign-extended byte displacement
 *   48 83 c1 imm8                 add rcx, imm8
 *   48 81 c1 imm32                add rcx, imm32
 * The last three groups can precede the jump; walk them (bounded) until a
 * transfer, leaving rcx as the adjustor intended. */
static uint64_t *thunk_reg(CPU *c, unsigned rm)
{
    switch (rm) {
    case 0: return &c->rax;
    case 1: return &c->rcx;
    case 2: return &c->rdx;
    case 3: return &c->rbx;
    case 6: return &c->rsi;
    case 7: return &c->rdi;
    default: return NULL;
    }
}

static int32_t thunk_i32(uint64_t p)
{
    int32_t v;
    memcpy(&v, (const void *)(uintptr_t)p, 4);
    return v;
}

static int follow_thunk(CPU *c, uint64_t t)
{
    for (int hop = 0; hop < 8; hop++) {
        uint8_t b0 = rd8(t), b1 = rd8(t + 1), b2 = rd8(t + 2);
        if (b0 == 0xe9) {
            dispatch_jmp(c, t + 5 + (int64_t)thunk_i32(t + 1));
            return 1;
        }
        if (b0 == 0xff && b1 == 0x25) {
            uint64_t slot = t + 6 + (int64_t)thunk_i32(t + 2);
            dispatch_jmp(c, rd64(slot));
            return 1;
        }
        if (b0 == 0x48 && b1 == 0x8d && b2 == 0x0d) {           /* lea rcx,[rip+d] */
            c->rcx = t + 7 + (int64_t)thunk_i32(t + 3);
            t += 7;
            continue;
        }
        if (b0 == 0x48 && (b1 == 0x8d || b1 == 0x8b) && (b2 & 0xf8) == 0x88) {
            unsigned rm = b2 & 7;                               /* mod=10, reg=rcx */
            uint64_t *r = rm == 4 ? NULL : thunk_reg(c, rm);
            if (!r) return 0;
            c->rcx = b1 == 0x8d ? *r + (int64_t)thunk_i32(t + 3)
                                : rd64(*r + (int64_t)thunk_i32(t + 3));
            t += 7;
            continue;
        }
        if (b0 == 0x48 && (b1 == 0x8d || b1 == 0x8b) && (b2 & 0xf8) == 0x48) {
            unsigned rm = b2 & 7;                               /* mod=01, reg=rcx */
            uint64_t *r = rm == 4 ? NULL : thunk_reg(c, rm);
            if (!r) return 0;
            int64_t d = (int8_t)rd8(t + 3);
            c->rcx = b1 == 0x8d ? *r + d : rd64(*r + d);
            t += 4;
            continue;
        }
        if (b0 == 0x48 && b1 == 0x83 && b2 == 0xc1) {           /* add rcx, imm8 */
            c->rcx += (int8_t)rd8(t + 3);
            t += 4;
            continue;
        }
        if (b0 == 0x48 && b1 == 0x81 && b2 == 0xc1) {           /* add rcx, imm32 */
            c->rcx += (int64_t)thunk_i32(t + 3);
            t += 7;
            continue;
        }
        return 0;
    }
    return 0;
}

/* Target cache for dispatch(): indirect calls (vtables, function pointers)
 * otherwise search the module list and a 360k-entry table on every call.
 * Only lifted functions are in it.
 * Buckets are filled once and never changed: a writer claims an empty bucket
 * (0 -> BUSY), stores the host function, then publishes the target with
 * release order; a reader that sees the target with acquire order also sees
 * the function.  Up to eight buckets are probed; a target that finds them all
 * taken by others keeps using the slow path. */
#define DCACHE_BITS 18
#define DCACHE_PROBES 8
#define DCACHE_BUSY 1ull
typedef struct { uint64_t target; x2_guest_fn *fn; } dcache_entry;
static dcache_entry g_dcache[1u << DCACHE_BITS];
#ifdef _MSC_VER   /* x86-64: volatile accesses are acquire/release under /volatile:ms */
#define DCACHE_LOAD(p)        (*(volatile uint64_t *)(p))
#define DCACHE_STORE(p, v)    (*(volatile uint64_t *)(p) = (v))
#define DCACHE_CLAIM(p)       (InterlockedCompareExchange64((volatile LONG64 *)(p), (LONG64)DCACHE_BUSY, 0) == 0)
#else
#define DCACHE_LOAD(p)        __atomic_load_n((p), __ATOMIC_ACQUIRE)
#define DCACHE_STORE(p, v)    __atomic_store_n((p), (v), __ATOMIC_RELEASE)
#define DCACHE_CLAIM(p)       ({ uint64_t _z = 0; __atomic_compare_exchange_n((p), &_z, DCACHE_BUSY, 0,                                                                           __ATOMIC_ACQUIRE, __ATOMIC_RELAXED); })
#endif

static inline uint32_t dcache_index(uint64_t target)
{
    return (uint32_t)((target >> 4) ^ (target >> (4 + DCACHE_BITS))) & ((1u << DCACHE_BITS) - 1);
}

static inline x2_guest_fn *dcache_get(uint64_t target)
{
    uint32_t i = dcache_index(target);
    for (int p = 0; p < DCACHE_PROBES; p++) {
        dcache_entry *e = &g_dcache[(i + p) & ((1u << DCACHE_BITS) - 1)];
        uint64_t t = DCACHE_LOAD(&e->target);
        if (t == target) return e->fn;
        if (!t) return NULL;
    }
    return NULL;
}

static void dcache_put(uint64_t target, x2_guest_fn *fn)
{
    uint32_t i = dcache_index(target);
    for (int p = 0; p < DCACHE_PROBES; p++) {
        dcache_entry *e = &g_dcache[(i + p) & ((1u << DCACHE_BITS) - 1)];
        uint64_t t = DCACHE_LOAD(&e->target);
        if (t == target) return;
        if (!t && DCACHE_CLAIM(&e->target)) {
            e->fn = fn;
            DCACHE_STORE(&e->target, target);
            return;
        }
    }
}

/* 1: dispatch() may answer from the cache on its own; 2: every dispatch goes
 * through dispatch_slow (X2_PROBE or X2_DISPATCH_RING set); 0: not decided. */
static int g_dispatch_fast;

#ifdef _MSC_VER
#define X2_DISPATCH_SLOW __declspec(noinline)
#define X2_LIKELY(x) (x)
#else
#define X2_DISPATCH_SLOW __attribute__((noinline))
#define X2_LIKELY(x) __builtin_expect(!!(x), 1)
#endif
static X2_DISPATCH_SLOW void dispatch_slow(CPU *c, uint64_t target);
static X2_DISPATCH_SLOW void dispatch_hostfn(CPU *c, uint64_t target);

/* rsp after lifted code entered with rsp == sp has returned.  A function leaves
 * it at sp + 8 and does not store it.  A piece of a function reached by a jump
 * (the shared epilogue behind a jump table) also drops the frame of the
 * function it belongs to, and stores the result in the record.  The record
 * tells them apart if it held sp before: calls made inside a function return
 * with rsp at most sp, an epilogue ends above it. */
static inline void settle_rsp(CPU *c, uint64_t sp)
{
    if (c->rsp <= sp) c->rsp = sp + 8;
}

/* Runs lifted code on the record: its arguments are read from there, and the
 * two registers it returns outside the record are put back (x2_call.h). */
static inline void run_lifted(CPU *c, x2_guest_fn *fn)
{
    uint64_t sp = c->rsp;
    c->rax = fn(c, sp, c->rcx, c->rdx, c->r8, c->r9);
    settle_rsp(c, sp);
}

/* X2_CALL_LOG=<file> (diagnostic, relative to $HOME/Documents): for every
 * indirect call the guest return address, which names the call site, with the
 * target and the number of calls, rewritten every 600 frames.
 * tools/call_targets.py makes the direct calls of the next build from it.
 * Every indirect call then takes the slow path. */
#ifndef _MSC_VER
#define CALL_PAIRS (1u << 17)
static struct { uint64_t ret, target; uint32_t n; } g_call_pairs[CALL_PAIRS];
static const char *g_call_log;
static void call_pair_hit(uint64_t ret, uint64_t target)
{
    uint32_t h = (uint32_t)(((ret ^ (target << 21)) * 0x9E3779B97F4A7C15ull) >> 47);
    for (int k = 0; k < 64; k++, h = (h + 1) & (CALL_PAIRS - 1)) {
        uint64_t was = __atomic_load_n(&g_call_pairs[h].ret, __ATOMIC_ACQUIRE);
        if (!was) {
            /* 1 while the target is being written */
            if (__atomic_compare_exchange_n(&g_call_pairs[h].ret, &was, 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_ACQUIRE)) {
                g_call_pairs[h].target = target;
                __atomic_store_n(&g_call_pairs[h].ret, ret, __ATOMIC_RELEASE);
                was = ret;
            }
        }
        while (was == 1) was = __atomic_load_n(&g_call_pairs[h].ret, __ATOMIC_ACQUIRE);
        if (was == ret && g_call_pairs[h].target == target) { __atomic_fetch_add(&g_call_pairs[h].n, 1, __ATOMIC_RELAXED); return; }
    }
}
void x2_rt_calls_report(uint64_t frame)
{
    if (!g_call_log || frame % 600) return;
    char path[1200];
    const char *home = getenv("HOME");
    snprintf(path, sizeof path, "%s/Documents/%s", home ? home : ".", g_call_log);
    FILE *f = fopen(path, "w");
    if (!f) return;
    for (uint32_t i = 0; i < CALL_PAIRS; i++)
        if (g_call_pairs[i].ret > 1)
            fprintf(f, "%llx %llx %u\n", (unsigned long long)g_call_pairs[i].ret, (unsigned long long)g_call_pairs[i].target, g_call_pairs[i].n);
    fclose(f);
}
#else
void x2_rt_calls_report(uint64_t frame) { (void)frame; }
#endif

/* Imports and host functions, which work on the record.  They are recognised
 * by their address, so the cache is not probed for them. */
static X2_DISPATCH_SLOW uint64_t call_host(CPU *c, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9,
                                           uint64_t target)
{
    c->rsp = sp; c->rcx = cx; c->rdx = dx; c->r8 = r8; c->r9 = r9;
    if (g_dispatch_fast == 1) {
        uint64_t i = (target - HLE_BASE) / HLE_STRIDE;
        if (target >= HOSTFN_BASE) { dispatch_hostfn(c, target); return c->rax; }
        /* t_cpu is already this thread's record (x2_guest_call). */
        if (i < g_binding_count && (target - HLE_BASE) % HLE_STRIDE == 0 && g_bindings[i].hle) {
            g_bindings[i].hle(c);
            return c->rax;
        }
    }
#ifndef _MSC_VER
    else if (g_call_log) call_pair_hit(rd64(sp), target);
#endif
    dispatch_slow(c, target);
    return c->rax;
}

int x2_rt_import_direct(uint64_t target, void (*hle)(CPU *))
{
    uint64_t i = (target - HLE_BASE) / HLE_STRIDE;
    return g_dispatch_fast == 1 && target >= HLE_BASE && i < g_binding_count &&
           (target - HLE_BASE) % HLE_STRIDE == 0 && g_bindings[i].hle == hle;
}

/* The hot path: a lifted entry already in the cache, nothing else.  No
 * thread-local variable may appear in this function -- on iOS each access is a
 * tlv_get_addr call, and the compiler hoists the address computation to the
 * entry even when the write is conditional (docs/failures/
 * 2026-11-17-dispatch-tls.md).  t_cpu and the diagnostic target ring are kept
 * by dispatch_slow, which the first call of every lifted entry still takes, so
 * t_cpu is this thread's record there and at a crash; X2_DISPATCH_RING=1 sends
 * every call through it, so the ring then lists lifted entries too. */
uint64_t x2_call(CPU *c, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9, uint64_t target)
{
    if (X2_LIKELY(g_dispatch_fast == 1) && X2_LIKELY(target - HLE_BASE >= HOSTFN_BASE + (uint64_t)HOSTFN_MAX * HOSTFN_STRIDE - HLE_BASE)) {
        x2_guest_fn *fn = dcache_get(target);
        if (fn) return fn(c, sp, cx, dx, r8, r9);
    }
    return call_host(c, sp, cx, dx, r8, r9, target);
}

/* An indirect jump out of a function whose callers read rsp from the record. */
uint64_t x2_jump(CPU *c, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9, uint64_t target)
{
    c->rsp = sp;
    uint64_t rax = x2_call(c, sp, cx, dx, r8, r9, target);
    settle_rsp(c, sp);
    return rax;
}

/* The same for callers that work on the record: the runtime, and lifted
 * functions with a landing frame. */
void dispatch(CPU *c, uint64_t target)
{
    uint64_t sp = c->rsp;
    c->rax = x2_call(c, sp, c->rcx, c->rdx, c->r8, c->r9, target);
    c->rsp = sp + 8;
}

/* A registered host function: its context is visible to it through
 * x2_rt_host_ctx() while it runs. */
/* The call with its diagnostics (X2_TRACE_COM, X2_TRACE_HOSTFN), apart from
 * dispatch_hostfn: every D3D and HLE callback goes through there. */
static X2_DISPATCH_SLOW void hostfn_traced(CPU *c, const host_callable *h)
{
    const void *saved = t_hostfn_ctx;
    int tr = 0;
    const char *iface = NULL;
    int slot = 0;
    if (x2_com_trace_hook && com_trace_enabled() &&
        x2_com_trace_hook(h->ctx, &iface, &slot)) {
        tr = 1;
        fprintf(stderr, "x2 COM: %s[%d] rip=%#llx this=%#llx a1=%#llx a2=%#llx",
                iface, slot, (unsigned long long)x2_where(c), (unsigned long long)c->rcx,
                (unsigned long long)c->rdx, (unsigned long long)c->r8);
    }
    t_hostfn_ctx = h->ctx;
    uint64_t sp_before = c->rsp;
    h->fn(c);
    X2_ENV_ONCE(trace_hostfn, "X2_TRACE_HOSTFN");
    if (trace_hostfn) {
        const char *dll = "?", *hn = "?";
        for (const x2_hle_entry *const *t = g_tables; t && *t; t++)
            for (const x2_hle_entry *e = *t; e->name; e++)
                if (e->fn == h->fn) { dll = e->dll; hn = e->name; goto shown; }
    shown:
        fprintf(stderr, "  hostfn %s!%s rsp %#llx -> %#llx\n", dll, hn,
                (unsigned long long)sp_before, (unsigned long long)c->rsp);
    }
    t_hostfn_ctx = saved;
    if (tr) fprintf(stderr, " -> %#llx\n", (unsigned long long)c->rax);
}
static X2_DISPATCH_SLOW void dispatch_hostfn(CPU *c, uint64_t target)
{
    if ((target - HOSTFN_BASE) % HOSTFN_STRIDE != 0 ||
        (target - HOSTFN_BASE) / HOSTFN_STRIDE >= (uint64_t)hostfn_count()) {
        dispatch_slow(c, target);       /* not a registered host function */
        return;
    }
    t_cpu = c;
    const host_callable *h = &g_hostfn[(target - HOSTFN_BASE) / HOSTFN_STRIDE];
    static int trace = -1;
    if (trace) {
        if (trace < 0) trace = com_trace_enabled() || getenv("X2_TRACE_HOSTFN") != NULL;
        if (trace) { hostfn_traced(c, h); return; }
    }
    const void **ctx = &t_hostfn_ctx, *saved = *ctx;
    *ctx = h->ctx;
    h->fn(c);
    *ctx = saved;
}

static X2_DISPATCH_SLOW void dispatch_slow(CPU *c, uint64_t target)
{
    t_cpu = c;
    t_ring[t_ring_pos++ % 32] = target;
    if (g_dispatch_fast == 0) {
        (void)probe_hit(0);                     /* reads X2_PROBE */
        const char *ring = getenv("X2_DISPATCH_RING");
        int log = 0;
#ifndef _MSC_VER
        const char *file = getenv("X2_CALL_LOG");
        if (file && *file) { g_call_log = file; log = 1; }
#endif
        g_dispatch_fast = g_nprobe == 0 && !(ring && ring[0] == '1') && !log ? 1 : 2;
    }
    if (g_hist_every < 0) call_hist_init();
    if (g_hist_every > 0) call_hist_add(target);
    if (g_nprobe != 0 && probe_hit(target)) {
        g_probe_rcx[probe_index(target)] = c->rcx;
        probe_count_caller(target, rd64(c->rsp), PROBE_CALL);
        if (!g_probe_quiet)
            fprintf(stderr, "x2 probe: tid=%lu target %#llx from %#llx rcx=%#llx rdx=%#llx r8=%#llx r9=%#llx rsp=%#llx\n",
                    host_tid(), (unsigned long long)target, (unsigned long long)x2_where(c),
                    (unsigned long long)c->rcx, (unsigned long long)c->rdx,
                    (unsigned long long)c->r8, (unsigned long long)c->r9,
                    (unsigned long long)c->rsp);
    }
    if (g_nprobe == 0) {
        x2_guest_fn *cached = dcache_get(target);
        if (cached) { run_lifted(c, cached); return; }
    }
    if (target >= HLE_BASE && target < HLE_BASE + (uint64_t)g_binding_count * HLE_STRIDE &&
        (target - HLE_BASE) % HLE_STRIDE == 0) {
        uint32_t i = (uint32_t)((target - HLE_BASE) / HLE_STRIDE);
        if (g_bindings[i].hle) g_bindings[i].hle(c);
        else hle_missing(c, i);
        return;
    }
    if (target >= HOSTFN_BASE && (target - HOSTFN_BASE) % HOSTFN_STRIDE == 0 &&
        (target - HOSTFN_BASE) / HOSTFN_STRIDE < (uint64_t)hostfn_count()) {
        dispatch_hostfn(c, target);
        return;
    }
    /* Direct calls give link-time addresses, indirect calls run-time addresses; with delta fixed at 0 they are the same */
    x2_guest_fn *fn = NULL;
    for (uint32_t i = 0; i < g_module_count; i++) {
        const loaded_module *m = &g_modules[i];
        uint64_t base = (uint64_t)(uintptr_t)m->image.base;
        if (target >= base && target - base < m->image.size) {
            fn = m->code ? m->code->lookup(target) : lookup(target);
            break;
        }
    }
    if (fn) {
        dcache_put(target, fn);
        int ph = g_nprobe != 0 && probe_hit(target);
        uint64_t ret = ph ? rd64(c->rsp) : 0;
        run_lifted(c, fn);
        if (ph) probe_count_caller(target, ret, (uint8_t)c->rax);
        if (ph && !g_probe_quiet)
            fprintf(stderr, "x2 probe: tid=%lu target %#llx returned %#llx\n",
                    host_tid(), (unsigned long long)target, (unsigned long long)c->rax);
    } else if (emulate_return_stub(c, target)) {
        static int shown;
        if (shown++ < 16)
            fprintf(stderr, "x2: emulated return stub %#llx (returning to %#llx)\n",
                    (unsigned long long)target, (unsigned long long)c->rax);
    } else if (follow_thunk(c, target)) {
        static int shown;
        if (shown++ < 8)
            fprintf(stderr, "x2: followed linker thunk %#llx\n", (unsigned long long)target);
    } else if (!x2_eh_nonlocal_jump(c, target)) {
        x2_unresolved_hook(c, target);
    }
}

void x2_bad_tail_jump(CPU *c, uint64_t target, uint64_t at)
{
    char why[160];
    snprintf(why, sizeof why, "indirect jmp at %#llx was taken as a tail call by the lifter, but its actual target %#llx is inside this function"
             " (the is_tail_jump decision in tools/lift64.py does not hold)",
             (unsigned long long)at, (unsigned long long)target);
    t_cpu = c;
    crash_report(why);
    abort();
}

/* Tail jump: the callee's ret pops the caller's return address; the target may also be this function's shared ending (settle_rsp) */
void dispatch_jmp(CPU *c, uint64_t target)
{
    c->rax = x2_jump(c, c->rsp, c->rcx, c->rdx, c->r8, c->r9, target);
}

#define X2_RET_SENTINEL 0x00000000E5E3FFF0ull

uint64_t x2_guest_call(CPU *c, uint64_t fn, int argc, const uint64_t *args)
{
    uint64_t *regs[4] = { &c->rcx, &c->rdx, &c->r8, &c->r9 };
    for (int i = 0; i < argc && i < 4; i++) *regs[i] = args[i];
    uint64_t sp = c->rsp;
    c->rsp = ((sp - 32) & ~(uint64_t)15);  /* shadow space + 16-byte alignment; after pushing the return address the entry has rsp = 8 (mod 16) */
    push64(c, X2_RET_SENTINEL);
    CPU *outer = t_cpu;
    t_cpu = c;                  /* dispatch() does not set it on its fast path */
    dispatch(c, fn);
    t_cpu = outer ? outer : c;
    c->rsp = sp;
    return c->rax;
}

/* ---- X2_PROFILE=1: sampling by guest function ----
 * Needs lifting again with X2_LIFT_RIP=1: generated code then updates c->rip at every basic block and after calls, which it does not by default.  About every millisecond the sampling thread reads, for all registered guest threads, the
 * counts it against the generated function of the main image it lies in (the nearest entry not above rip), and prints the top functions every 10 seconds.
 * Time spent in HLE or host code counts against the guest function that made the call. */
enum { PROFILE_CPUS = 64 };
static CPU *g_profile_cpus[PROFILE_CPUS];
static uint32_t *g_profile_counts;   /* [thread slot][function] */
static uint64_t g_profile_thread_samples[PROFILE_CPUS];
#ifdef _WIN32
static SRWLOCK g_profile_lock = SRWLOCK_INIT;
#define profile_lock() AcquireSRWLockExclusive(&g_profile_lock)
#define profile_unlock() ReleaseSRWLockExclusive(&g_profile_lock)
#else
static pthread_mutex_t g_profile_lock = PTHREAD_MUTEX_INITIALIZER;
#define profile_lock() pthread_mutex_lock(&g_profile_lock)
#define profile_unlock() pthread_mutex_unlock(&g_profile_lock)
#endif

/* Per thread: an idle thread shows one wait wrapper near 100%. */
static void profile_report(void)
{
    for (int t = 0; t < PROFILE_CPUS; t++) {
        uint64_t samples = g_profile_thread_samples[t];
        if (!samples) continue;
        uint32_t *counts = g_profile_counts + (size_t)t * recomp_dispatch_count;
        char line[1024]; int n = snprintf(line, sizeof line, "x2 profile: thread %d samples=%llu", t, (unsigned long long)samples);
        uint64_t inside = 0;
        for (uint32_t i = 0; i < recomp_dispatch_count; i++) inside += counts[i];
        n += snprintf(line + n, sizeof line - n, " outside=%.0f%%", 100.0 * (samples - inside) / samples);
        for (int rank = 0; rank < 12 && n < (int)sizeof line - 40; rank++) {
            uint32_t best = 0, index = 0;
            for (uint32_t i = 0; i < recomp_dispatch_count; i++) if (counts[i] > best) { best = counts[i]; index = i; }
            if (!best) break;
            n += snprintf(line + n, sizeof line - n, " %#llx:%.0f%%", (unsigned long long)recomp_dispatch_table[index].va, 100.0 * best / samples);
            counts[index] = 0;
        }
        fprintf(stderr, "%s\n", line);
        memset(counts, 0, (size_t)recomp_dispatch_count * 4);
        g_profile_thread_samples[t] = 0;
    }
}

static void profile_loop(void)
{
    uint64_t samples = 0, last = 0;
    for (;;) {
#ifdef _WIN32
        Sleep(1);
#else
        struct timespec t = { 0, 1000000 };
        nanosleep(&t, NULL);
#endif
        profile_lock();
        for (int i = 0; i < PROFILE_CPUS; i++) {
            if (!g_profile_cpus[i]) continue;
            uint64_t rip = *(volatile uint64_t *)&g_profile_cpus[i]->rip;
            uint32_t lo = 0, hi = recomp_dispatch_count;
            while (lo < hi) { uint32_t mid = (lo + hi) / 2; if (recomp_dispatch_table[mid].va <= rip) lo = mid + 1; else hi = mid; }
            samples++; g_profile_thread_samples[i]++;
            if (lo && rip - recomp_dispatch_table[lo - 1].va < 0x100000) g_profile_counts[(size_t)i * recomp_dispatch_count + lo - 1]++;
        }
        profile_unlock();
        if (samples - last >= 20000) {
            profile_lock(); profile_report(); profile_unlock();
            last = samples;
        }
    }
}
#ifdef _WIN32
static DWORD WINAPI profile_thread(void *unused) { (void)unused; profile_loop(); return 0; }
#else
static void *profile_thread(void *unused) { (void)unused; profile_loop(); return NULL; }
#endif

int x2_rt_is_code(uint64_t v)
{
    return recomp_dispatch_count && v >= recomp_dispatch_table[0].va && v < recomp_dispatch_table[recomp_dispatch_count - 1].va;
}

/* The top of a guest stack: words that point into lifted code are named. */
void x2_dump_guest_stack(const CPU *c, int words)
{
    for (int k = 0; k < words; k++) {
        uint64_t v = 0;
        memcpy(&v, (const void *)(uintptr_t)(c->rsp + 8ull * k), 8);
        if (!x2_rt_module_base(v)) {
            if (v) fprintf(stderr, "  [%02d] %#llx\n", k, (unsigned long long)v);
            continue;
        }
        uint32_t lo = 0, hi = recomp_dispatch_count;
        while (lo < hi) {
            uint32_t mid = (lo + hi) / 2;
            if (recomp_dispatch_table[mid].va <= v) lo = mid + 1; else hi = mid;
        }
        fprintf(stderr, "  [%02d] %#llx in %#llx\n", k, (unsigned long long)v,
                lo ? (unsigned long long)recomp_dispatch_table[lo - 1].va : 0ull);
    }
}

/* Debug aid: X2_DUMP_AFTER=<seconds> dumps each guest thread's recent stack
 * return addresses once, so a hang can be attributed to a call chain. */
static void stack_dump_once(void)
{
    const char *env = getenv("X2_DUMP_AFTER");
    int seconds = env ? atoi(env) : 0;
    if (seconds <= 0) return;
#ifdef _WIN32
    Sleep((DWORD)seconds * 1000);
#else
    sleep((unsigned)seconds);
#endif
    profile_lock();
    for (int i = 0; i < PROFILE_CPUS; i++) {
        CPU *c = g_profile_cpus[i];
        if (!c || c->rsp < 0x10000) continue;
        fprintf(stderr, "x2 dump: thread %d rip %#llx rsp %#llx\n", i,
                (unsigned long long)x2_where(c), (unsigned long long)c->rsp);
        x2_dump_guest_stack(c, 48);
    }
    profile_unlock();
    fflush(stderr);
}
#ifdef _WIN32
static DWORD WINAPI dump_thread(void *unused) { (void)unused; stack_dump_once(); return 0; }
#else
static void *dump_thread(void *unused) { (void)unused; stack_dump_once(); return NULL; }
#endif

static void profile_register(CPU *c)
{
    static int state;   /* 0 unchecked, 1 on, -1 off; the first guest thread registers before it starts */
    static int dump_started;
    if (!state) {
        const char *env = getenv("X2_PROFILE");
        state = env && env[0] == '1' && (g_profile_counts = calloc((size_t)PROFILE_CPUS * recomp_dispatch_count, 4)) ? 1 : -1;
#ifdef _WIN32
        if (state > 0 && !CreateThread(NULL, 0, profile_thread, NULL, 0, NULL)) state = -1;
#else
        pthread_t t;
        if (state > 0 && pthread_create(&t, NULL, profile_thread, NULL)) state = -1;
        else if (state > 0) pthread_detach(t);
#endif
    }
    if (!dump_started && getenv("X2_DUMP_AFTER")) {
        dump_started = 1;
#ifdef _WIN32
        CreateThread(NULL, 0, dump_thread, NULL, 0, NULL);
#else
        pthread_t t;
        if (!pthread_create(&t, NULL, dump_thread, NULL)) pthread_detach(t);
#endif
    }
    if (state < 0 && !getenv("X2_DUMP_AFTER")) return;
    profile_lock();
    for (int i = 0; i < PROFILE_CPUS; i++) if (!g_profile_cpus[i]) { g_profile_cpus[i] = c; break; }
    profile_unlock();
}

/* Stack range of each guest CPU (GetThreadContext reports the stack's end to the GC with it).  Registered in x2_rt_init_cpu,
 * cleared when the thread ends (x2_rt_cpu_exit); when the table is full nothing is registered and queries return 0. */
#define STACK_RECS 512
static struct { CPU *volatile cpu; uint64_t lo, hi; } g_stack_recs[STACK_RECS];

void x2_rt_cpu_exit(CPU *c)
{
    for (int i = 0; i < STACK_RECS; i++) {
        CPU *expect = c;
        __atomic_compare_exchange_n(&g_stack_recs[i].cpu, &expect, NULL, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE);
    }
    profile_lock();
    for (int i = 0; i < PROFILE_CPUS; i++) if (g_profile_cpus[i] == c) g_profile_cpus[i] = NULL;
    profile_unlock();
}

static void stack_rec_set(CPU *c, uint64_t lo, uint64_t hi)
{
    for (int i = 0; i < STACK_RECS; i++)            /* an old record of the same address (reused CPU structure) is overwritten */
        if (__atomic_load_n(&g_stack_recs[i].cpu, __ATOMIC_ACQUIRE) == c) {
            g_stack_recs[i].lo = lo;
            g_stack_recs[i].hi = hi;
            return;
        }
    for (int i = 0; i < STACK_RECS; i++) {
        CPU *expect = NULL;
        if (__atomic_compare_exchange_n(&g_stack_recs[i].cpu, &expect, c, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            g_stack_recs[i].lo = lo;
            g_stack_recs[i].hi = hi;
            return;
        }
    }
}

int x2_rt_cpu_stack(CPU *c, uint64_t *lo, uint64_t *hi)
{
    for (int i = 0; i < STACK_RECS; i++)
        if (__atomic_load_n(&g_stack_recs[i].cpu, __ATOMIC_ACQUIRE) == c) {
            *lo = g_stack_recs[i].lo;
            *hi = g_stack_recs[i].hi;
            return 1;
        }
    return 0;
}

void x2_rt_init_cpu(CPU *c, uint8_t *stack, size_t stack_size)
{
    memset(c, 0, sizeof *c);
    c->mxcsr = 0x1f80;
    c->rsp = ((uint64_t)(uintptr_t)(stack + stack_size) - 64) & ~(uint64_t)15;
    stack_rec_set(c, (uint64_t)(uintptr_t)stack, (uint64_t)(uintptr_t)(stack + stack_size));
    profile_register(c);
}

/* X2_PEEK (diagnostic): watch guest memory once per frame.  Entries are
 * comma separated, each a base address, any number of dereference steps and a
 * length:
 *   <hex addr>:<hex len>                     bytes at addr
 *   <hex addr>*+<hex off>:<hex len>          bytes at (qword at addr) + off
 *   <hex addr>*+<off1>*+<off2>:<hex len>     one more level: (qword at that) + off2
 *   @<hex fn>+<hex off>[*+<off>...]:<hex len>  base is rcx of the last call to
 *                                            guest function fn, which must be
 *                                            listed in X2_PROBE
 * Without X2_PEEK_LOG, a line of 32-bit words is printed whenever an entry's
 * bytes change (at most 0x100 bytes per entry), so a game object can be
 * followed field by field without a rebuild.
 * With X2_PEEK_LOG=<file> (relative to $HOME/Documents unless absolute), every
 * frame appends a binary record instead, entries up to 0x10000 bytes:
 *   u64 frame, u64 monotonic ns (the clock of x2_perf.csv's present_ns), then
 *   per entry: u64 resolved address (0 if a pointer on the way was unreadable)
 *   and len bytes (zero when unreadable).
 * tools/peek_corr.py lines the records up with x2_perf.csv and ranks the words
 * whose value follows a per-frame quantity such as the draw count.
 * Called from Present; reads go through the kernel so a
 * pointer that is not mapped yet prints nothing instead of faulting. */
#ifdef __APPLE__
#include <mach/mach.h>
#include <mach/vm_map.h>
#endif
static int peek_read(uint64_t addr, void *out, size_t len)
{
    if (addr < 0x10000 || addr >= 0x800000000000ull) return 0;
#ifdef __APPLE__
    vm_size_t got = 0;
    return vm_read_overwrite(mach_task_self(), (vm_address_t)addr, len, (vm_address_t)(uintptr_t)out, &got) == KERN_SUCCESS && got == len;
#else
    memcpy(out, (const void *)(uintptr_t)addr, len);
    return 1;
#endif
}

/* X2_GUEST_SCRIPT (diagnostic): timed steps on guest state, separated by ';':
 *   <t> call <hex fn> [integer args, at most 4]
 *   <t>[-<t2>] write <hex addr>[*+<hex off>]... <u8|u32|f32> <value>...
 * t is seconds since guest entry, the clock of X2_INPUT_SCRIPT; a write with t2
 * repeats every frame until then.  Addresses belong to one build of a game, so
 * scripts live in that game's profile.  Runs in Present, on the thread that
 * presents: a called function must be safe there (e.g. one that only files a
 * request the game's main loop picks up). */
#ifdef _WIN32
#define strtok_r strtok_s
#endif
static int script_write(uint64_t addr, void *data, size_t len)
{
    uint8_t old[64];
    if (len > sizeof old || !peek_read(addr, old, len)) return 0;
#ifdef __APPLE__
    return vm_write(mach_task_self(), (vm_address_t)addr, (vm_offset_t)(uintptr_t)data, (mach_msg_type_number_t)len) == KERN_SUCCESS;
#else
    memcpy((void *)(uintptr_t)addr, data, len);
    return 1;
#endif
}

void x2_rt_script(CPU *c, double t)
{
    enum { MAXS = 64, MAXD = 6, MAXV = 8 };
    static struct {
        double from, to; int call, told, done, nderef, n, size;
        uint64_t addr, off[MAXD], arg[4]; uint32_t value[MAXV];
    } steps[MAXS];
    static int n = -1;
    if (!n) return;
    if (n < 0) {
        n = 0;
        const char *e = getenv("X2_GUEST_SCRIPT");
        while (e && *e && n < MAXS) {
            char text[256], *save = NULL, *end;
            size_t len = strcspn(e, ";");
            snprintf(text, sizeof text, "%.*s", (int)len, e);
            e += len + (e[len] == ';');
            char *when = strtok_r(text, " ", &save), *what = strtok_r(NULL, " ", &save), *where = strtok_r(NULL, " ", &save);
            if (!when) continue;
            memset(&steps[n], 0, sizeof steps[n]);
            steps[n].from = steps[n].to = strtod(when, &end);
            if (*end == '-') steps[n].to = strtod(end + 1, &end);
            int ok = what && where && !*end;
            if (ok) steps[n].addr = strtoull(where, &end, 16);
            if (ok && !strcmp(what, "call")) {
                steps[n].call = 1;
                ok = !*end;
                for (char *v; ok && (v = strtok_r(NULL, " ", &save)); ) {
                    if (steps[n].n == 4) ok = 0;
                    else steps[n].arg[steps[n].n++] = (uint64_t)strtoll(v, NULL, 0);
                }
            } else if (ok && !strcmp(what, "write")) {
                while (*end == '*' && steps[n].nderef < MAXD) {
                    end++;
                    steps[n].off[steps[n].nderef++] = *end == '+' ? strtoull(end + 1, &end, 16) : 0;
                }
                char *type = strtok_r(NULL, " ", &save);
                ok = !*end && type && (!strcmp(type, "u8") || !strcmp(type, "u32") || !strcmp(type, "f32"));
                steps[n].size = ok && type[1] == '8' ? 1 : 4;
                for (char *v; ok && (v = strtok_r(NULL, " ", &save)); ) {
                    if (steps[n].n == MAXV) { ok = 0; break; }
                    if (type[0] == 'f') { float f = strtof(v, NULL); memcpy(&steps[n].value[steps[n].n++], &f, 4); }
                    else steps[n].value[steps[n].n++] = (uint32_t)strtoul(v, NULL, 0);
                }
                ok = ok && steps[n].n;
            } else ok = 0;
            if (ok) n++;
            else fprintf(stderr, "x2 guest script: bad step at \"%s\"\n", when);
        }
        if (n) fprintf(stderr, "x2 guest script: %d steps\n", n);
    }
    for (int i = 0; i < n; i++) {
        if (steps[i].done || t < steps[i].from) continue;
        if (steps[i].call) {
            steps[i].done = 1;
            fprintf(stderr, "x2 guest script: t=%.1f call %#llx\n", t, (unsigned long long)steps[i].addr);
            x2_guest_call(c, steps[i].addr, steps[i].n, steps[i].arg);
            continue;
        }
        if (t >= steps[i].to) steps[i].done = 1;
        uint64_t a = steps[i].addr;
        int ok = 1;
        for (int d = 0; d < steps[i].nderef && ok; d++) {
            uint64_t q;
            if (!peek_read(a, &q, 8) || !q) ok = 0;
            else a = q + steps[i].off[d];
        }
        uint8_t data[4 * MAXV];
        for (int k = 0; k < steps[i].n; k++) memcpy(data + k * steps[i].size, &steps[i].value[k], steps[i].size);
        if (ok) ok = script_write(a, data, (size_t)(steps[i].n * steps[i].size));
        if (!steps[i].told) {
            steps[i].told = 1;
            fprintf(stderr, "x2 guest script: t=%.1f write %#llx %s\n", t, (unsigned long long)a, ok ? "ok" : "failed");
        }
    }
}

void x2_rt_peek(uint64_t frame, uint64_t now_ns)
{
    enum { MAXP = 8, MAXD = 4, TEXTLEN = 256, LOGLEN = 0x10000 };
    static struct { uint64_t addr, base_off; uint64_t off[MAXD]; int nderef, at; uint32_t len; uint8_t *last; int seen; } p[MAXP];
    static int n = -1;
    static FILE *log;
    static uint8_t *buf;
    if (n < 0) {
        n = 0;
        const char *lp = getenv("X2_PEEK_LOG");
        if (lp && *lp) {
            char path[1200];
            const char *home = getenv("HOME");
            if (lp[0] == '/' || !home) snprintf(path, sizeof path, "%s", lp);
            else snprintf(path, sizeof path, "%s/Documents/%s", home, lp);
            log = fopen(path, "wb");
            if (!log) fprintf(stderr, "x2 peek: cannot open %s\n", path);
        }
        uint32_t maxlen = log ? LOGLEN : TEXTLEN;
        const char *e = getenv("X2_PEEK");
        while (e && *e && n < MAXP) {
            char *end;
            p[n].at = *e == '@';
            p[n].addr = strtoull(e + p[n].at, &end, 16);
            p[n].base_off = 0;
            if (p[n].at && *end == '+') p[n].base_off = strtoull(end + 1, &end, 16);
            p[n].nderef = 0;
            while (*end == '*' && p[n].nderef < MAXD) {
                end++;
                p[n].off[p[n].nderef] = *end == '+' ? strtoull(end + 1, &end, 16) : 0;
                p[n].nderef++;
            }
            p[n].len = *end == ':' ? (uint32_t)strtoul(end + 1, &end, 16) : 8;
            if (p[n].len > maxlen) p[n].len = maxlen;
            p[n].len &= ~3u;
            if (p[n].len) {
                p[n].last = log ? NULL : calloc(1, p[n].len);
                n++;
            }
            while (*end && *end != ',') end++;
            e = *end ? end + 1 : end;
        }
        if (log) buf = malloc(LOGLEN);
        if (log && (!buf || !n)) { fclose(log); log = NULL; }
    }
    if (log) {
        uint64_t head[2] = { frame, now_ns };
        fwrite(head, sizeof head, 1, log);
    }
    for (int i = 0; i < n; i++) {
        uint64_t a = p[i].addr;
        int ok = 1;
        if (p[i].at) {                          /* this of the last call to a probed function */
            a = x2_rt_probe_rcx(p[i].addr);
            if (!a) ok = 0;
            else a += p[i].base_off;
        }
        for (int d = 0; d < p[i].nderef && ok; d++) {
            uint64_t q;
            if (!peek_read(a, &q, 8) || !q) ok = 0;
            else a = q + p[i].off[d];
        }
        if (log) {
            uint64_t where = ok ? a : 0;
            if (!ok || !peek_read(a, buf, p[i].len)) { memset(buf, 0, p[i].len); where = 0; }
            fwrite(&where, 8, 1, log);
            fwrite(buf, p[i].len, 1, log);
            continue;
        }
        if (!ok) continue;
        uint8_t now[TEXTLEN];
        if (!peek_read(a, now, p[i].len)) continue;
        if (p[i].seen && !memcmp(now, p[i].last, p[i].len)) continue;
        memcpy(p[i].last, now, p[i].len); p[i].seen = 1;
        char line[TEXTLEN * 3 + 128]; int at = snprintf(line, sizeof line, "x2 peek: frame %llu #%d %#llx:", (unsigned long long)frame, i, (unsigned long long)a);
        for (uint32_t k = 0; k < p[i].len && at < (int)sizeof line - 12; k += 4) {
            uint32_t w; memcpy(&w, now + k, 4);
            at += snprintf(line + at, sizeof line - at, "%s%08x", k % 16 ? " " : " |", w);
        }
        fprintf(stderr, "%s\n", line);
    }
    if (log && (frame & 63) == 0) fflush(log);
}
