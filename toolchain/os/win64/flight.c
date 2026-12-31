/* Flight recorder: who waited for whom during a few frames.
 *
 * X2_FLIGHT=<present>[:<frames>] records, from that Present on, every wait,
 * wake-up, contended lock, sleep and Present of the guest threads with its time
 * and guest callers, then prints it once.  tools/flight.py follows the wake-ups
 * backwards from each Present: the chain it finds is what the frame took so
 * long for, which averages of busy time per thread cannot show.
 * X2_FLIGHT=<present>:slow:<ms> keeps only the last frames until one takes
 * longer than ms, and prints that one with those before it.
 *
 * ops: W/w wait begins/ends, S signal, R release, L/l contended lock, Z/z sleep,
 * P/p Present, C command buffer committed, G/g the GPU's start/end of it. */
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "win64.h"
#include "flight.h"
#include "x2_pcrecomp.h"

enum { EVENTS = 1 << 18, CALLERS = 8 };
typedef struct { uint64_t ns, h; uint32_t tid; char op; uint8_t n; uint32_t ret[CALLERS]; } event;
_Atomic int x2_flight_state = -1;               /* -1 not read, 0 off or done, 1 recording, 2 waiting for its frame */
static event *g_events;
static _Atomic uint32_t g_n;
static uint64_t g_first, g_frames = 4, g_present, g_slow_ns, g_last_ns;

void x2_flight_at(char op, uint64_t h, uint64_t ns)
{
    if (!g_events) return;
    uint32_t k = atomic_fetch_add(&g_n, 1);
    if (k >= EVENTS) return;
    event *e = &g_events[k];
    e->ns = ns; e->h = h; e->op = op; e->n = 0; e->tid = 0;
}

void x2_flight_add(char op, uint64_t h)
{
    uint32_t k = atomic_fetch_add(&g_n, 1);
    if (k >= EVENTS) return;
    event *e = &g_events[k];
    e->ns = x2_win64_monotonic_ns(); e->h = h; e->op = op; e->n = 0;
    e->tid = x2_win64_thread_id();
    CPU *c = x2_rt_current_cpu();
    if (!c || op == 'w' || op == 'l' || op == 'z' || op == 'p') return;
    /* return addresses near the top of the guest stack, as offsets in the module */
    for (int i = 0; i < 96 && e->n < CALLERS; i++) {
        uint64_t v;
        memcpy(&v, (const void *)(uintptr_t)(c->rsp + 8ull * (unsigned)i), 8);
        if (x2_rt_is_code(v)) e->ret[e->n++] = (uint32_t)(v - x2_rt_module_base(v));
    }
}

void x2_flight_present(int enter)
{
    int st = atomic_load(&x2_flight_state);
    if (st < 0) {
        const char *s = getenv("X2_FLIGHT");
        if (s) {
            g_first = strtoull(s, NULL, 0);
            if ((s = strchr(s, ':'))) {
                if (!strncmp(s, ":slow:", 6)) g_slow_ns = strtoull(s + 6, NULL, 0) * 1000000ull;
                else g_frames = strtoull(s + 1, NULL, 0);
            }
            g_events = calloc(EVENTS, sizeof *g_events);
        }
        atomic_store(&x2_flight_state, st = g_events ? 2 : 0);
    }
    if (!st && (!g_events || enter)) return;
    if (enter) {
        if (st == 1) x2_flight_add('P', g_present);
        return;
    }
    g_present++;
    if (st == 2 && g_present == g_first) atomic_store(&x2_flight_state, 1);
    else if (st == 1) {
        x2_flight_add('p', g_present);
        if (g_slow_ns) {
            uint64_t now = x2_win64_monotonic_ns();
            int slow = g_last_ns && now - g_last_ns > g_slow_ns;
            g_last_ns = now;
            if (slow) { g_first = g_present; g_frames = 0; atomic_store(&x2_flight_state, 0); }
            else if (atomic_load(&g_n) > EVENTS / 2) atomic_store(&g_n, 0);
        } else if (g_present >= g_first + g_frames) atomic_store(&x2_flight_state, 0);
    } else if (!st && g_present == g_first + g_frames + 60) {   /* late GPU times are in by now */
        uint32_t n = atomic_load(&g_n);
        if (n > EVENTS) n = EVENTS;
        uint64_t t0 = n ? g_events[0].ns : 0;
        fprintf(stderr, "x2 flight: %u events\n", n);
        for (uint32_t k = 0; k < n; k++) {
            event *e = &g_events[k];
            fprintf(stderr, "x2 flight: %.4f %u %c %llx", (double)(int64_t)(e->ns - t0) / 1e6, e->tid, e->op, (unsigned long long)e->h);
            for (int i = 0; i < e->n; i++) fprintf(stderr, " %x", e->ret[i]);
            fputc('\n', stderr);
        }
        free(g_events);
        g_events = NULL;
    }
}
