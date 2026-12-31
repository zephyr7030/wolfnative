/* X2_THREAD_COUNTS=1: instructions, cycles, time and energy of every thread,
 * split by core type, every two seconds to Documents/x2_threads.csv.
 *
 * Milliseconds per frame mix two things: how much work a thread did and how
 * fast its core ran.  The same scene has cost 1.8 times the CPU time minutes
 * apart (docs/reference/ios.md), so builds are compared by instructions, and
 * cycles / time gives the clock while the two core types show where a thread
 * ran.  The kernel keeps these counters for every thread anyway; reading them
 * costs one call per thread per sample, on this file's own low-priority
 * thread, and does not stop the threads it reads.
 *
 * Rows hold differences since the previous sample.  "process" rows come from
 * proc_pid_rusage and include threads that ended in between; its levels are
 * 0 (performance) and 1 (all others).
 * tools/thread_counts.py joins the file with x2_perf.csv. */
#import <Foundation/Foundation.h>
#include <dlfcn.h>
#include <errno.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/sysctl.h>
#include <unistd.h>

#include "x2_thread_counts.h"

extern uint64_t x2_win64_monotonic_ns(void);   /* the clock of x2_perf.csv */

/* bsd/sys/proc_info_private.h (xnu); not in the iOS SDK. */
enum { PIDTHREADCOUNTS = 34, MAX_LEVELS = 4, MAX_THREADS = 256 };
typedef struct { uint64_t instructions, cycles, user_mach, system_mach, energy_nj; } level_counts;
typedef struct { uint16_t len, reserved0; uint32_t reserved1; level_counts level[MAX_LEVELS]; } thread_counts;
typedef struct { uint64_t id; thread_counts counts; } known_thread;

static int (*g_pidinfo)(int, int, uint64_t, void *, int);
static int (*g_rusage)(int, int, void *);
static unsigned g_levels = 1;
static mach_timebase_info_data_t g_timebase;

static uint64_t to_ns(uint64_t mach) { return mach * g_timebase.numer / g_timebase.denom; }

/* 1 with the counters of thread `id`, 0 when the kernel does not give them. */
static int read_counts(uint64_t id, thread_counts *out)
{
    memset(out, 0, sizeof *out);
    int size = (int)(offsetof(thread_counts, level) + g_levels * sizeof(level_counts));
    return g_pidinfo && g_pidinfo(getpid(), PIDTHREADCOUNTS, id, out, size) > 0;
}

static uint64_t own_id(void) { uint64_t id = 0; pthread_threadid_np(NULL, &id); return id; }

/* ---- cost of ordered accesses ----
 * Lifted code reads with ldapr and writes with stlr where a native program
 * uses ldr and str (runtime/pcrecomp/x2_memory.h).  Independent accesses to
 * 4 KiB of cached memory: cycles per access, on the core type the QoS class
 * of the calling thread leads to. */
#define REP8(x) x(0) x(8) x(16) x(24) x(32) x(40) x(48) x(56)
#define KERNEL(name, body, bytes) \
    static void name(uint8_t *p, unsigned n) \
    { \
        for (unsigned i = 0; i < n; i++) { \
            uint8_t *q = p + (i * 64u & 4095u); \
            __asm__ volatile(body : : [q] "r"(q) : "x8", "x9", "v0", "v1", "memory", "cc"); \
        } \
    }
#define ADDR(o) "add x9, %[q], #" #o "\n"
#define B_LDR(o) ADDR(o) "ldr x8, [x9]\n"
#define B_LDAPR(o) ADDR(o) "ldapr x8, [x9]\n"
#define B_STR(o) ADDR(o) "str x8, [x9]\n"
#define B_STLR(o) ADDR(o) "stlr x8, [x9]\n"
KERNEL(run_ldr, "mov x8, #0\n" REP8(B_LDR), 8)
KERNEL(run_ldapr, "mov x8, #0\n" REP8(B_LDAPR), 8)
KERNEL(run_str, "mov x8, #0\n" REP8(B_STR), 8)
KERNEL(run_stlr, "mov x8, #0\n" REP8(B_STLR), 8)
/* One 16-byte SSE load or store: one q access against the two halves. */
#define B_LDRQ(o) ADDR(o) "ldr q0, [x9]\n"
#define B_STRQ(o) ADDR(o) "str q0, [x9]\n"
#define REPQ(x) x(0) x(16) x(32) x(48) x(0) x(16) x(32) x(48)
KERNEL(run_ldrq, REPQ(B_LDRQ), 16)
KERNEL(run_strq, REPQ(B_STRQ), 16)

static void *access_cost(void *label)
{
    static const struct { const char *name; void (*run)(uint8_t *, unsigned); } kernels[] = {
        { "ldr", run_ldr }, { "ldapr", run_ldapr }, { "ldr q", run_ldrq },
        { "str", run_str }, { "stlr", run_stlr }, { "str q", run_strq },
    };
    enum { LOOPS = 200000 };
    _Alignas(64) static _Thread_local uint8_t buffer[4096 + 64];
    char text[400];
    int at = snprintf(text, sizeof text, "x2 thread counts: cycles per access, %s:", (const char *)label);
    uint64_t id = own_id();
    for (unsigned k = 0; k < sizeof kernels / sizeof *kernels; k++) {
        thread_counts a, b;
        kernels[k].run(buffer, LOOPS / 4);      /* warm up: cache and clock */
        if (!read_counts(id, &a)) return NULL;
        kernels[k].run(buffer, LOOPS);
        if (!read_counts(id, &b)) return NULL;
        uint64_t cycles = 0;
        for (unsigned l = 0; l < g_levels; l++) cycles += b.level[l].cycles - a.level[l].cycles;
        at += snprintf(text + at, sizeof text - (size_t)at, " %s %.2f", kernels[k].name, cycles / (8.0 * LOOPS));
    }
    fprintf(stderr, "%s\n", text);
    return NULL;
}

static void measure_access_cost(qos_class_t qos, const char *label)
{
    pthread_t t;
    pthread_attr_t a;
    pthread_attr_init(&a);
    pthread_attr_set_qos_class_np(&a, qos, 0);
    if (!pthread_create(&t, &a, access_cost, (void *)label)) pthread_join(t, NULL);
    pthread_attr_destroy(&a);
}

/* ---- sampling ---- */
static void write_row(FILE *f, uint64_t now, const char *name, unsigned level, const level_counts *d,
                      int thermal, int low_power)
{
    fprintf(f, "%llu,%s,%u,%llu,%llu,%llu,%llu,%llu,%d,%d\n", (unsigned long long)now, name, level,
            (unsigned long long)d->instructions, (unsigned long long)d->cycles,
            (unsigned long long)to_ns(d->user_mach), (unsigned long long)to_ns(d->system_mach),
            (unsigned long long)d->energy_nj, thermal, low_power);
}

static level_counts minus(const level_counts *a, const level_counts *b)
{
    return (level_counts){ a->instructions - b->instructions, a->cycles - b->cycles, a->user_mach - b->user_mach,
                           a->system_mach - b->system_mach, a->energy_nj - b->energy_nj };
}

static void sample_process(FILE *f, uint64_t now, int first, int thermal, int low_power)
{
    static level_counts before[2];
    struct rusage_info_v6 r;
    if (!g_rusage || g_rusage(getpid(), RUSAGE_INFO_V6, &r)) return;
    level_counts p = { r.ri_pinstructions, r.ri_pcycles, r.ri_user_ptime, r.ri_system_ptime, r.ri_penergy_nj };
    level_counts all = { r.ri_instructions, r.ri_cycles, r.ri_user_time, r.ri_system_time, r.ri_energy_nj };
    level_counts now_counts[2] = { p, minus(&all, &p) };
    for (unsigned l = 0; l < 2; l++) {
        level_counts d = minus(&now_counts[l], &before[l]);
        before[l] = now_counts[l];
        if (!first) write_row(f, now, "process", l, &d, thermal, low_power);
    }
}

static void sample_threads(FILE *f, uint64_t now, int first, int thermal, int low_power)
{
    static known_thread known[2][MAX_THREADS];
    static unsigned count, side;
    known_thread *old = known[side], *cur = known[side ^ 1];
    unsigned n = 0, refused = 0;
    thread_act_array_t list;
    mach_msg_type_number_t total;
    if (task_threads(mach_task_self(), &list, &total) != KERN_SUCCESS) return;
    for (mach_msg_type_number_t i = 0; i < total; i++) {
        thread_identifier_info_data_t idi;
        thread_extended_info_data_t ext;
        mach_msg_type_number_t c1 = THREAD_IDENTIFIER_INFO_COUNT, c2 = THREAD_EXTENDED_INFO_COUNT;
        if (n < MAX_THREADS &&
            thread_info(list[i], THREAD_IDENTIFIER_INFO, (thread_info_t)&idi, &c1) == KERN_SUCCESS &&
            thread_info(list[i], THREAD_EXTENDED_INFO, (thread_info_t)&ext, &c2) == KERN_SUCCESS) {
            known_thread *t = &cur[n];
            t->id = idi.thread_id;
            if (!read_counts(t->id, &t->counts)) refused++;
            else {
                static const thread_counts zero;
                const thread_counts *was = &zero;
                for (unsigned k = 0; k < count; k++) if (old[k].id == t->id) { was = &old[k].counts; break; }
                char name[64];
                if (ext.pth_name[0]) snprintf(name, sizeof name, "%.48s", ext.pth_name);
                else snprintf(name, sizeof name, "?%llu", (unsigned long long)t->id);
                for (char *p = name; *p; p++) if (*p == ',' || *p == ' ') *p = '_';
                for (unsigned l = 0; l < g_levels && !first; l++) {
                    level_counts d = minus(&t->counts.level[l], &was->level[l]);
                    /* Skip rows under 0.2 ms of a two-second sample. */
                    if (to_ns(d.user_mach + d.system_mach) >= 200000) write_row(f, now, name, l, &d, thermal, low_power);
                }
                n++;
            }
        }
        mach_port_deallocate(mach_task_self(), list[i]);
    }
    vm_deallocate(mach_task_self(), (vm_address_t)list, total * sizeof *list);
    if (first && refused) fprintf(stderr, "x2 thread counts: %u of %u threads refused (errno %d)\n", refused, total, errno);
    count = n;
    side ^= 1;
}

static void *sample_main(void *path)
{
    pthread_setname_np("x2 thread counts");
    FILE *f = fopen(path, "w");
    if (!f) { perror("x2_threads.csv"); free(path); return NULL; }
    free(path);
    mach_timebase_info(&g_timebase);
    g_pidinfo = (int (*)(int, int, uint64_t, void *, int))dlsym(RTLD_DEFAULT, "proc_pidinfo");
    g_rusage = (int (*)(int, int, void *))dlsym(RTLD_DEFAULT, "proc_pid_rusage");
    uint32_t levels = 0;
    size_t size = sizeof levels;
    if (!sysctlbyname("hw.nperflevels", &levels, &size, NULL, 0) && levels) g_levels = levels;
    if (g_levels > MAX_LEVELS) g_levels = MAX_LEVELS;
    for (unsigned l = 0; l < g_levels; l++) {
        char key[48], name[64] = "?";
        uint32_t cores = 0;
        snprintf(key, sizeof key, "hw.perflevel%u.name", l);
        size = sizeof name - 1;
        sysctlbyname(key, name, &size, NULL, 0);
        snprintf(key, sizeof key, "hw.perflevel%u.physicalcpu", l);
        size = sizeof cores;
        sysctlbyname(key, &cores, &size, NULL, 0);
        fprintf(stderr, "x2 thread counts: level %u = %s, %u cores\n", l, name, cores);
    }
    thread_counts self;
    fprintf(stderr, "x2 thread counts: per-thread counters %s, process counters %s\n",
            read_counts(own_id(), &self) ? "available" : "unavailable", g_rusage ? "present" : "missing");
    measure_access_cost(QOS_CLASS_USER_INTERACTIVE, "user-interactive");
    measure_access_cost(QOS_CLASS_BACKGROUND, "background");
    fputs("ns,thread,level,instructions,cycles,user_ns,system_ns,energy_nj,thermal,low_power\n", f);
    for (int first = 1;; first = 0) {
        @autoreleasepool {
            NSProcessInfo *info = NSProcessInfo.processInfo;
            int thermal = (int)info.thermalState, low_power = info.lowPowerModeEnabled;
            uint64_t now = x2_win64_monotonic_ns();
            sample_threads(f, now, first, thermal, low_power);
            sample_process(f, now, first, thermal, low_power);
            fflush(f);
        }
        sleep(2);
    }
    return NULL;
}

void x2_thread_counts_start(NSString *documents)
{
    const char *on = getenv("X2_THREAD_COUNTS");
    if (!on || on[0] != '1') return;
    pthread_t t;
    pthread_attr_t a;
    pthread_attr_init(&a);
    pthread_attr_set_qos_class_np(&a, QOS_CLASS_UTILITY, 0);
    char *path = strdup([documents stringByAppendingPathComponent:@"x2_threads.csv"].fileSystemRepresentation);
    if (!pthread_create(&t, &a, sample_main, path)) pthread_detach(t);
    else free(path);
    pthread_attr_destroy(&a);
}
