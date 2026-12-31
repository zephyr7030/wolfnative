/* kernel32's thread subset. Handles are small integers, not host pointers.
 * Unsupported arguments (suspended creation, finite timeouts) stop with an error rather than behave differently in silence. */
#include "flight.h"
#include "win64.h"

#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>

#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach/mach.h>                  /* thread_suspend / thread_resume */
#endif
#endif

#ifdef _MSC_VER
#define LOAD_ACQ(p) InterlockedCompareExchange((volatile long *)(p), 0, 0)
#define STORE_REL(p, v) InterlockedExchange((volatile long *)(p), (long)(v))
#else
#define LOAD_ACQ(p) __atomic_load_n((p), __ATOMIC_ACQUIRE)
#define STORE_REL(p, v) __atomic_store_n((p), (v), __ATOMIC_RELEASE)
#endif

#define MAX_THREADS 256
#define HANDLE_BASE 0x1000u
#define STILL_ACTIVE 259u
#define GUEST_STACK (1u << 20)
#define HOST_STACK (16u << 20)

typedef struct {
    void *host;
    uint64_t start, param;
    volatile uint32_t exit_code;
    volatile int done;
    volatile long suspend;          /* suspensions ResumeThread has not yet undone */
    volatile int started;           /* past the CREATE_SUSPENDED wait */
    uint32_t tid;
    int priority;                   /* the SetThreadPriority value */
    CPU *volatile cpu;              /* the thread's guest CPU (for GetThreadContext), cleared before it ends */
} thread_rec;

static thread_rec g_threads[MAX_THREADS];
static volatile long g_nthreads;


/* ---- Host threads ---- */
typedef struct { x2_thread_fn fn; void *arg; } trampoline;

#ifdef _WIN32
static DWORD WINAPI host_entry(LPVOID p)
{
    trampoline t = *(trampoline *)p;
    free(p);
    t.fn(t.arg);
    return 0;
}

void *x2_host_thread_start(x2_thread_fn fn, void *arg, size_t stack_size)
{
    trampoline *t = malloc(sizeof *t);
    t->fn = fn;
    t->arg = arg;
    return CreateThread(NULL, stack_size, host_entry, t, STACK_SIZE_PARAM_IS_A_RESERVATION, NULL);
}

void x2_host_thread_join(void *t)
{
    WaitForSingleObject((HANDLE)t, INFINITE);
    CloseHandle((HANDLE)t);
}

void x2_host_frame_thread(void) {}

static long next_slot(void) { return InterlockedIncrement(&g_nthreads) - 1; }
#else
static void *host_entry(void *p)
{
    trampoline t = *(trampoline *)p;
    free(p);
    t.fn(t.arg);
    return NULL;
}

#ifdef __APPLE__
/* The QoS class of an ordinary guest thread.  X2_GUEST_QOS=ui|in|def|ut|bg
 * (default ui) decides which cores the game prefers: once the device limits
 * its power, a performance core runs at a third of its clock and spends about
 * twice the energy per instruction of an efficiency core that is no slower
 * (docs/reference/ios.md). */
static qos_class_t guest_qos(void)
{
    static qos_class_t q;
    if (!q) {
        const char *e = getenv("X2_GUEST_QOS");
        q = !e || !strcmp(e, "ui") ? QOS_CLASS_USER_INTERACTIVE : !strcmp(e, "in") ? QOS_CLASS_USER_INITIATED :
            !strcmp(e, "def") ? QOS_CLASS_DEFAULT : !strcmp(e, "ut") ? QOS_CLASS_UTILITY :
            !strcmp(e, "bg") ? QOS_CLASS_BACKGROUND : QOS_CLASS_USER_INTERACTIVE;
    }
    return q;
}
#endif

void *x2_host_thread_start(x2_thread_fn fn, void *arg, size_t stack_size)
{
    pthread_attr_t a;
    pthread_t th;
    trampoline *t = malloc(sizeof *t);
    t->fn = fn;
    t->arg = arg;
    pthread_attr_init(&a);
    pthread_attr_setstacksize(&a, stack_size);
#ifdef __APPLE__
    /* Guest threads run game code.  Without a QoS class the scheduler may
     * put them on efficiency cores at any time (a frame-time spread of
     * several ms between runs of the same build); the game lowers the ones
     * that do not matter through SetThreadPriority. */
    pthread_attr_set_qos_class_np(&a, guest_qos(), 0);
#endif
    int rc = pthread_create(&th, &a, host_entry, t);
    pthread_attr_destroy(&a);
    return rc ? NULL : (void *)th;
}

void x2_host_thread_join(void *t) { pthread_join((pthread_t)t, NULL); }

/* A thread that produces frames leaves its QoS class for round-robin
 * scheduling at a fixed priority (X2_FRAME_PRIORITY=<n>, default 47, the top
 * of the range games use; 0 keeps the QoS class).  A QoS thread's
 * priority decays while it keeps a core busy, and a decayed thread is a
 * candidate for the efficiency cores (inference; Apple's scheduling talk
 * confirms the decay, and that SCHED_RR threads do not have it). */
static _Thread_local int t_fixed_priority;
void x2_host_frame_thread(void)
{
#ifdef __APPLE__
    if (t_fixed_priority) return;
    static int prio = -1;
    if (prio < 0) { const char *e = getenv("X2_FRAME_PRIORITY"); prio = e ? atoi(e) : 47; }
    t_fixed_priority = 1;
    if (prio <= 0) return;
    struct sched_param p = { .sched_priority = prio };
    int rc = pthread_setschedparam(pthread_self(), SCHED_RR, &p);
    int policy = 0; struct sched_param now = {0};
    pthread_getschedparam(pthread_self(), &policy, &now);
    fprintf(stderr, "x2 win64: frame thread %u: fixed priority %d, rc %d, policy %d priority %d\n",
            x2_win64_thread_id(), prio, rc, policy, now.sched_priority);
    t_fixed_priority = rc ? 1 : 2;
#endif
}

static long next_slot(void) { return __atomic_fetch_add(&g_nthreads, 1, __ATOMIC_SEQ_CST); }
#endif

/* ---- Guest threads ---- */
#ifdef _MSC_VER
static __declspec(thread) jmp_buf *t_exit_jb;
static __declspec(thread) uint32_t t_exit_code;
#else
static _Thread_local jmp_buf *t_exit_jb;
static _Thread_local uint32_t t_exit_code;
#endif

/* ExitThread / FreeLibraryAndExitThread: unwind the guest call back to
 * guest_thread so the thread record, TLS and host stack are released.  The main
 * thread has no landing frame and exits the whole process, as Windows does when
 * the last thread exits. */
void x2_win64_exit_thread(CPU *c, uint32_t code)
{
    if (getenv("X2_TRACE_EXIT")) {
        fprintf(stderr, "x2 exitthread: code=%u landing=%p rsp=%#llx\n", code,
                (void *)t_exit_jb, (unsigned long long)c->rsp);
        for (int k = 0; k < 64; k++) {
            uint64_t v = rd64(c->rsp + 8ull * k);
            if (!x2_rt_module_base(v)) continue;
            fprintf(stderr, "  [%02d] %#llx\n", k, (unsigned long long)v);
        }
    }
    if (t_exit_jb) {
        t_exit_code = code;
        longjmp(*t_exit_jb, 1);
    }
    const x2_win64_process *p = x2_win64_proc();
    if (p && p->exit_process) p->exit_process(code);
#ifdef _WIN32
    ExitThread(code);
#else
    pthread_exit(NULL);
#endif
}

static void guest_thread(void *arg)
{
    thread_rec *r = arg;
#ifdef _MSC_VER
    while (InterlockedCompareExchange(&r->suspend, 0, 0) > 0) Sleep(1);
#else
    while (__atomic_load_n(&r->suspend, __ATOMIC_ACQUIRE) > 0) {
        struct timespec ts = {0, 1000000};
        nanosleep(&ts, NULL);
    }
#endif
    STORE_REL(&r->started, 1);
    /* Win32: the id CreateThread hands back is the one GetCurrentThreadId reports inside the thread. */
    x2_win64_set_thread_id(r->tid);
#ifdef __APPLE__
    {   /* host tools (per-thread CPU report, samplers, crash logs) name it by its guest id */
        char name[32];
        snprintf(name, sizeof name, "g%u", (unsigned)r->tid);
        pthread_setname_np(name);
    }
#endif
    CPU *c = calloc(1, sizeof *c);
    uint8_t *stack = malloc(GUEST_STACK);
    x2_rt_init_cpu(c, stack, GUEST_STACK);
    r->cpu = c;
    x2_win64_thread_attach(c, X2_DLL_THREAD_ATTACH);
    jmp_buf jb;
    t_exit_jb = &jb;
    t_exit_code = 0;
    uint32_t result;
    uint64_t a = r->param;
    if (setjmp(jb) == 0) result = (uint32_t)x2_guest_call(c, r->start, 1, &a);
    else result = t_exit_code;
    t_exit_jb = NULL;
    x2_win64_thread_detach(c);
    r->cpu = NULL;
    x2_rt_cpu_exit(c);
    free(stack);
    free(c);
    r->exit_code = result;
    STORE_REL(&r->done, 1);
}

static thread_rec *rec_of(uint64_t h)
{
    uint64_t i = (h - HANDLE_BASE) / 4;
    if (h < HANDLE_BASE || (h - HANDLE_BASE) % 4 || i >= (uint64_t)g_nthreads) return NULL;
    return &g_threads[i];
}

/* ---- Duplicates of thread handles made by DuplicateHandle ----
 *
 * When the Boehm GC registers a thread it calls
 *   DuplicateHandle(GetCurrentProcess(), GetCurrentThread(), ...)
 * and keeps the result as the handle for stopping the world later.  The pseudo handle -2 means "the caller",
 * so if it were returned as it is, the GC thread's SuspendThread/GetThreadContext would act on
 * itself; a real host thread handle must be made here.  Duplicates are registered by value; lookups
 * SuspendThread/GetThreadContext/ResumeThread/GetExitCodeThread/CloseHandle
 * try this table first, then the guest thread table. */
#define MAX_DUPS 128

typedef struct {
    volatile long used;              /* 0 free, -1 being filled, 1 valid */
    uint64_t value;
    void *host;
    CPU *cpu;                        /* that thread's guest CPU, for GetThreadContext */
} dup_rec;

static dup_rec g_dups[MAX_DUPS];

static CPU *dup_cpu(uint64_t v)
{
    for (int i = 0; i < MAX_DUPS; i++)
        if (LOAD_ACQ(&g_dups[i].used) == 1 && g_dups[i].value == v)
            return g_dups[i].cpu;
    return NULL;
}

static void *dup_find(uint64_t v)
{
    for (int i = 0; i < MAX_DUPS; i++) {
        if (LOAD_ACQ(&g_dups[i].used) == 1 && g_dups[i].value == v)
            return g_dups[i].host;
    }
    return NULL;
}

static int dup_add(void *host, CPU *cpu)
{
    for (int i = 0; i < MAX_DUPS; i++) {
#ifdef _MSC_VER
        if (InterlockedCompareExchange(&g_dups[i].used, -1, 0) == 0) {
#else
        long zero = 0;
        if (__atomic_compare_exchange_n(&g_dups[i].used, &zero, -1, 0,
                                        __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
#endif
            g_dups[i].value = (uint64_t)(uintptr_t)host;
            g_dups[i].host = host;
            g_dups[i].cpu = cpu;
            STORE_REL(&g_dups[i].used, 1);
            return 1;
        }
    }
    return 0;
}

static void *dup_take(uint64_t v)
{
    for (int i = 0; i < MAX_DUPS; i++) {
        if (LOAD_ACQ(&g_dups[i].used) == 1 && g_dups[i].value == v) {
            void *host = g_dups[i].host;
            STORE_REL(&g_dups[i].used, 0);
            return host;
        }
    }
    return NULL;
}

/* Guest handle / pseudo handle / duplicate -> the real host thread handle.  For anything else
 * *is_thread is 0 and the handle comes back unchanged (only for the error code of the failing path). */
static void *thread_host(uint64_t h, int *is_thread)
{
    *is_thread = 0;
    void *d = dup_find(h);
    if (d) { *is_thread = 1; return d; }
    thread_rec *r = rec_of(h);
    if (r && r->host) { *is_thread = 1; return r->host; }
#ifdef _WIN32
    if (h == (uint64_t)-2) { *is_thread = 1; return GetCurrentThread(); }
#else
    if (h == (uint64_t)-2) { *is_thread = 1; return (void *)pthread_self(); }
#endif
    return (void *)(uintptr_t)h;
}

/* The guest CPU of the thread a handle stands for: duplicates, guest thread table, pseudo handle -2 (the caller) */
static CPU *thread_cpu(uint64_t h)
{
    CPU *c = dup_cpu(h);
    if (c) return c;
    thread_rec *r = rec_of(h);
    if (r) return r->cpu;
    return h == (uint64_t)-2 ? x2_rt_current_cpu() : NULL;
}

uint64_t x2_win64_dup_thread(uint64_t src, int *is_thread)
{
    *is_thread = 0;
    CPU *cpu = thread_cpu(src);
#ifdef _WIN32
    void *host = thread_host(src, is_thread);
    if (!*is_thread) return 0;
    HANDLE h = NULL;
    if (!DuplicateHandle(GetCurrentProcess(), (HANDLE)host, GetCurrentProcess(),
                         &h, 0, FALSE, DUPLICATE_SAME_ACCESS)) {
        x2_win64_set_last_error((uint32_t)GetLastError());
        return 0;
    }
    if (!dup_add(h, cpu)) {
        CloseHandle(h);
        x2_win64_set_last_error(8);        /* ERROR_NOT_ENOUGH_MEMORY */
        return 0;
    }
    return (uint64_t)(uintptr_t)h;
#else
    /* POSIX: the host thread is a pthread_t, and a duplicate's value is that itself (opaque, like a new HANDLE on Windows).
     * This used to return 0, so on iOS every handle Boehm registered was invalid and the SuspendThread
     * that stops the world kept failing ("SuspendThread loop failed"). */
    void *host = thread_host(src, is_thread);
    if (!*is_thread) return 0;
    if (!dup_add(host, cpu)) {
        x2_win64_set_last_error(8);        /* ERROR_NOT_ENOUGH_MEMORY */
        return 0;
    }
    return (uint64_t)(uintptr_t)host;
#endif
}

static void unsupported(const char *what)
{
    fprintf(stderr, "x2 win64: unsupported %s\n", what);
    abort();
}

/* CreateThread(attr, stack, start, param, flags, *tid): arguments 5 and 6 are on the caller's stack */
static void h_CreateThread(CPU *c)
{
    uint32_t flags = (uint32_t)rd64(c->rsp + 0x28);
    uint64_t tid_ptr = rd64(c->rsp + 0x30);
    if (flags & ~0x10004u) unsupported("CreateThread flags");
    long i = next_slot();
    if (i >= MAX_THREADS) unsupported("more than 256 threads");
    thread_rec *r = &g_threads[i];
    r->start = c->r8;
    r->param = c->r9;
    r->tid = x2_win64_allocate_thread_id();
    r->suspend = (flags & 0x4) ? 1 : 0;
    r->host = x2_host_thread_start(guest_thread, r, HOST_STACK);
    if (!r->host) unsupported("host thread creation failed");
    if (tid_ptr) wr32(tid_ptr, r->tid);
    x2_hle_return(c, HANDLE_BASE + (uint64_t)i * 4);
}

/* CreateRemoteThreadEx(process, attr, stack, start, param, flags, attrs, *tid).
 * There is exactly one guest process, so this is CreateThread with the fifth
 * and later arguments read from the caller's stack. */
static void h_CreateRemoteThreadEx(CPU *c)
{
    uint32_t flags = (uint32_t)rd64(c->rsp + 0x30);
    uint64_t tid_ptr = rd64(c->rsp + 0x40);
    if (flags & ~0x10004u) unsupported("CreateRemoteThreadEx flags");
    long i = next_slot();
    if (i >= MAX_THREADS) unsupported("more than 256 threads");
    thread_rec *r = &g_threads[i];
    r->start = c->r9;
    r->param = rd64(c->rsp + 0x28);
    r->tid = x2_win64_allocate_thread_id();
    r->suspend = (flags & 0x4) ? 1 : 0;
    r->host = x2_host_thread_start(guest_thread, r, HOST_STACK);
    if (!r->host) unsupported("host thread creation failed");
    if (tid_ptr) wr32(tid_ptr, r->tid);
    x2_hle_return(c, HANDLE_BASE + (uint64_t)i * 4);
}

static void join(thread_rec *r)
{
    if (r->host) {
        x2_host_thread_join(r->host);
        r->host = NULL;
    }
}

/* A handle that is neither a modelled sync object nor a guest thread is what
 * Windows reports as WAIT_FAILED (ERROR_INVALID_HANDLE): the permissive import
 * layer can hand out 0 or -1 when an optional facility (CreatePipe,
 * CreateProcessW, ...) is absent, and the guest must see the error rather than
 * lose the process.  Logged once because it is still a real gap. */
static int g_bad_wait_logged;

static void wait_failed(CPU *c, uint64_t handle)
{
    if (!g_bad_wait_logged++) {
        fprintf(stderr, "x2 win64: wait on handle %#llx, which is no synchronization object or thread: WAIT_FAILED\n",
                (unsigned long long)handle);
    }
    x2_win64_set_last_error(6);            /* ERROR_INVALID_HANDLE */
    x2_hle_return(c, 0xffffffffu);
}

static void wait_single_entry(CPU *c)
{
    uint64_t result;
    if (x2_sync_wait_single(c->rcx, (uint32_t)c->rdx, &result)) {
        x2_hle_return(c, result);
        return;
    }
    thread_rec *r = rec_of(c->rcx);
    if (!r) {
        wait_failed(c, c->rcx);
        return;
    }
    if ((uint32_t)c->rdx != 0xffffffffu) unsupported("a wait with a finite timeout");
    join(r);
    x2_hle_return(c, 0);
}

static void h_WaitForSingleObject(CPU *c)
{
    uint64_t h = c->rcx;
    x2_sync_trace_pending(1, h);
    X2_FLIGHT('W', h);
    wait_single_entry(c);
    X2_FLIGHT('w', h);
    x2_sync_trace_pending(0, h);
}

/* WaitForSingleObjectEx: the fifth (alertable) argument does not change the
 * wait itself in this personality; APC delivery is not modelled. */
static void h_WaitForSingleObjectEx(CPU *c) { h_WaitForSingleObject(c); }

static void wait_multiple_entry(CPU *c);
static void h_WaitForMultipleObjects(CPU *c)
{
    uint64_t h = c->rcx ? rd64(c->rdx) : 0;
    x2_sync_trace_pending(1, h);
    X2_FLIGHT('W', h);
    wait_multiple_entry(c);
    X2_FLIGHT('w', h);
    x2_sync_trace_pending(0, h);
}

static void wait_multiple_entry(CPU *c)
{
    uint64_t result;
    if (x2_sync_wait_multiple((uint32_t)c->rcx, c->rdx, (int)(uint32_t)c->r8,
                              (uint32_t)c->r9, &result)) {
        x2_hle_return(c, result);
        return;
    }
    uint32_t n = (uint32_t)c->rcx;
    if (!(uint32_t)c->r8) {
        wait_failed(c, n ? rd64(c->rdx) : 0);
        return;
    }
    if ((uint32_t)c->r9 != 0xffffffffu) unsupported("a wait with a finite timeout");
    for (uint32_t i = 0; i < n; i++) {
        thread_rec *r = rec_of(rd64(c->rdx + 8ull * i));
        if (!r) { wait_failed(c, rd64(c->rdx + 8ull * i)); return; }
        join(r);
    }
    x2_hle_return(c, 0);
}

/* WaitForMultipleObjectsEx: same wait; the alertable flag is the fifth arg. */
static void h_WaitForMultipleObjectsEx(CPU *c) { h_WaitForMultipleObjects(c); }

static void h_GetExitCodeThread(CPU *c)
{
    thread_rec *r = rec_of(c->rcx);
    if (r) {
        wr32(c->rdx, LOAD_ACQ(&r->done) ? r->exit_code : STILL_ACTIVE);
        x2_hle_return(c, 1);
        return;
    }
#ifdef _WIN32
    void *d = dup_find(c->rcx);
    if (d) {
        DWORD code = 0;
        if (GetExitCodeThread((HANDLE)d, &code)) {
            wr32(c->rdx, code);
            x2_hle_return(c, 1);
            return;
        }
    }
#endif
    x2_win64_set_last_error(6);
    x2_hle_return(c, 0);
}

static void h_CloseHandle(CPU *c)
{
    void *d = dup_take(c->rcx);
    if (d) {
#ifdef _WIN32
        CloseHandle((HANDLE)d);
#endif
        x2_hle_return(c, 1);
        return;
    }
    x2_sync_close(c->rcx);
    x2_hle_return(c, 1);
}

/* Really suspends or resumes a host thread (one past CREATE_SUSPENDED, running guest code).
 * Returns the previous suspend count, or -1 with an error code.  Apple uses Mach's thread_suspend/
 * thread_resume (also counted); a platform without such a mechanism fails as Windows would. */
static long host_suspend(void *host, int resume)
{
#ifdef _WIN32
    DWORD hp = resume ? ResumeThread((HANDLE)host) : SuspendThread((HANDLE)host);
    if (hp == (DWORD)-1) { x2_win64_set_last_error((uint32_t)GetLastError()); return -1; }
    return (long)hp;
#elif defined(__APPLE__)
    thread_act_t t = pthread_mach_thread_np((pthread_t)host);
    struct thread_basic_info info;
    mach_msg_type_number_t n = THREAD_BASIC_INFO_COUNT;
    long prev = thread_info(t, THREAD_BASIC_INFO, (thread_info_t)&info, &n) == KERN_SUCCESS ? info.suspend_count : 0;
    if ((resume ? thread_resume(t) : thread_suspend(t)) != KERN_SUCCESS) { x2_win64_set_last_error(5); return -1; }
    return prev;
#else
    (void)host; (void)resume;
    x2_win64_set_last_error(50);            /* ERROR_NOT_SUPPORTED */
    return -1;
#endif
}

static void suspend_count_add(thread_rec *r, long d)
{
#ifdef _MSC_VER
    InterlockedExchangeAdd(&r->suspend, d);
#else
    __atomic_add_fetch(&r->suspend, d, __ATOMIC_ACQ_REL);
#endif
}

/* SuspendThread(h): returns the previous suspend count.  For a thread not yet past CREATE_SUSPENDED only the guest count
 * rises (it waits in guest_thread for zero); a running one is really suspended by the host.  Boehm pins
 * the other guest threads with it to stop the world and then takes RSP from GetThreadContext
 * (see win64.md). */
static void h_SuspendThread(CPU *c)
{
    int is_thread;
    void *host = thread_host(c->rcx, &is_thread);
    if (!is_thread) { x2_win64_set_last_error(6); x2_hle_return(c, 0xffffffffu); return; }
    thread_rec *r = rec_of(c->rcx);
    long prev = r ? LOAD_ACQ(&r->suspend) : 0;
    if (r && !LOAD_ACQ(&r->started)) {
        suspend_count_add(r, 1);
        x2_hle_return(c, (uint64_t)prev);
        return;
    }
    long hp = host_suspend(host, 0);
    if (hp < 0) { x2_hle_return(c, 0xffffffffu); return; }
    if (r) suspend_count_add(r, 1);
    x2_hle_return(c, (uint64_t)(uint32_t)(r ? prev : hp));
}

/* GetThreadContext(h, *ctx): guest registers live in the thread's guest CPU structure, not in host registers,
 * so the x64 CONTEXT is filled from there (ContextFlags @0x30, EFlags @0x44, Rax..R15 @0x78..0xF0, Rip @0xF8).
 * When the thread stops inside a translated function, the structure's rsp is from the last synchronization and above the real top,
 * and scanning from it would miss locals of the innermost frames; so Rsp is the lowest address of the guest stack and Boehm scans all of it (keeping
 * some garbage, never collecting too much).  Pointers only in host registers, not yet written back, are not seen (known risk, see win64.md).
 * The Windows host used to copy the host thread's context (Rsp in the host stack), and iOS had no implementation. */
static void h_GetThreadContext(CPU *c)
{
    int is_thread;
    (void)thread_host(c->rcx, &is_thread);
    CPU *t = is_thread ? thread_cpu(c->rcx) : NULL;
    if (!is_thread || !c->rdx || !t) {
        x2_win64_set_last_error(is_thread ? 87 : 6);
        x2_hle_return(c, 0);
        return;
    }
    uint64_t ctx = c->rdx, lo = 0, hi = 0;
    uint32_t flags = rd32(ctx + 0x30);
    uint64_t regs[16] = { t->rax, t->rcx, t->rdx, t->rbx, t->rsp, t->rbp, t->rsi, t->rdi,
                          t->r8, t->r9, t->r10, t->r11, t->r12, t->r13, t->r14, t->r15 };
    if (x2_rt_cpu_stack(t, &lo, &hi) && lo < regs[4]) regs[4] = (lo + 15) & ~15ull;
    for (int i = 0; i < 16; i++) wr64(ctx + 0x78 + 8ull * i, regs[i]);
    wr64(ctx + 0xF8, x2_where(t));
    wr32(ctx + 0x44, 0x202u);                /* EFlags: IF + reserved bit */
    wr32(ctx + 0x30, flags);
    x2_hle_return(c, 1);
}

/* ResumeThread(h): returns the previous suspend count.  A thread not yet past CREATE_SUSPENDED is controlled only by the guest count
 * (this used to exist only under _WIN32, so on iOS such threads never started; measured: Unity hung early with a black screen);
 * a running one uses the host's real suspend count. */
static void h_ResumeThread(CPU *c)
{
    int is_thread;
    void *host = thread_host(c->rcx, &is_thread);
    if (!is_thread) { x2_win64_set_last_error(6); x2_hle_return(c, 0xffffffffu); return; }
    thread_rec *r = rec_of(c->rcx);
    long prev = r ? LOAD_ACQ(&r->suspend) : 0;
    if (r && !LOAD_ACQ(&r->started)) {
        if (prev > 0) suspend_count_add(r, -1);
        x2_hle_return(c, (uint64_t)prev);
        return;
    }
    long hp = host_suspend(host, 1);
    if (hp < 0) { x2_hle_return(c, 0xffffffffu); return; }
    if (r && prev > 0) suspend_count_add(r, -1);
    x2_hle_return(c, (uint64_t)(uint32_t)(r ? prev : hp));
}

/* SetThreadPriority(h, priority) / GetThreadPriority(h).  The priority is
 * remembered per thread.  On Apple hosts a thread setting its own priority
 * also gets a QoS class: TIME_CRITICAL down to BELOW_NORMAL stay
 * user-interactive (performance cores), LOWEST is user-initiated, IDLE and
 * below utility.  Darwin only lets a thread change its own QoS, so a
 * priority set on another thread is only remembered. */
static _Thread_local int t_priority;
static void h_SetThreadPriority(CPU *c)
{
    uint64_t h = c->rcx;
    int prio = (int)(int32_t)(uint32_t)c->rdx;
    thread_rec *r = rec_of(h);
    int self = h == (uint64_t)-2 || (r && r->tid == x2_win64_thread_id());
    if (!self && !r) { x2_hle_return(c, 0); return; }
    if (r) r->priority = prio;
    if (self) {
        t_priority = prio;
#ifdef __APPLE__
        qos_class_t q = prio >= -1 ? QOS_CLASS_USER_INTERACTIVE : prio >= -2 ? QOS_CLASS_USER_INITIATED : QOS_CLASS_UTILITY;
        if (q > guest_qos()) q = guest_qos();
        /* Setting a QoS class would undo a fixed priority. */
        if (t_fixed_priority != 2) pthread_set_qos_class_self_np(q, 0);
#endif
    }
    x2_hle_return(c, 1);
}
static void h_GetThreadPriority(CPU *c)
{
    thread_rec *r = rec_of(c->rcx);
    x2_hle_return(c, (uint64_t)(uint32_t)(c->rcx == (uint64_t)-2 ? t_priority : r ? r->priority : 0));
}

/* GetThreadTimes: zero FILETIMEs; timing-sensitive callers only need success. */
static void h_GetThreadTimes(CPU *c)
{
    uint64_t user = x2_arg(c, 4);
    if (c->rdx) { wr32(c->rdx, 0); wr32(c->rdx + 4, 0); }
    if (c->r8)  { wr32(c->r8, 0);  wr32(c->r8 + 4, 0); }
    if (c->r9)  { wr32(c->r9, 0);  wr32(c->r9 + 4, 0); }
    if (user)   { wr32(user, 0);   wr32(user + 4, 0); }
    x2_hle_return(c, 1);
}

static void h_ExitThread(CPU *c) { x2_win64_exit_thread(c, (uint32_t)c->rcx); }
static void h_FreeLibraryAndExitThread(CPU *c) { x2_win64_exit_thread(c, (uint32_t)c->rdx); }

/* OpenThread(access, inherit, tid): affinity/priority calls only here. */
static void h_OpenThread(CPU *c)
{
    uint32_t tid = (uint32_t)c->r8;
    if (!tid) { x2_win64_set_last_error(87); x2_hle_return(c, 0); return; }
    for (long i = 0; i < g_nthreads; i++)
        if (g_threads[i].host && g_threads[i].tid == tid) {
            x2_hle_return(c, HANDLE_BASE + (uint64_t)i * 4);
            return;
        }
    x2_hle_return(c, 0x30000000ull + tid);
}

/* ---- vcruntime: C++ exceptions ---- */
extern int es3_eh_throw(CPU *c, uint64_t ret_pc, uint64_t obj, uint64_t throw_info);

static _Thread_local uint64_t g_cur_obj, g_cur_info;

static void h_CxxThrowException(CPU *c)
{
    uint64_t obj = c->rcx, info = c->rdx, ret = rd64(c->rsp);
    c->rsp += 8;
    if (!obj) {         /* throw; rethrows the current exception */
        obj = g_cur_obj;
        info = g_cur_info;
    }
    g_cur_obj = obj;
    g_cur_info = info;
    es3_eh_throw(c, ret, obj, info);
    fprintf(stderr, "x2 win64: uncaught C++ exception (thrown at %#llx)\n", (unsigned long long)ret);
    abort();
}

static void h_CxxFrameHandler3(CPU *c)
{
    (void)c;
    unsupported("a direct call to __CxxFrameHandler3 (only .xdata should refer to it)");
}

#ifndef _WIN32
/* Gives up the rest of the time slice.  Darwin's sched_yield also drops the
 * thread to the lowest priority for a while (up to 10 ms by Apple's account);
 * Sleep(0) and SwitchToThread leave the priority alone, and games spin on
 * them while they wait for a short lock. */
static void yield_slice(void)
{
#ifdef __APPLE__
    thread_switch(MACH_PORT_NULL, SWITCH_OPTION_NONE, 0);
#else
    sched_yield();
#endif
}
#endif

/* Sleep(ms): 0 only yields the time slice; INFINITE never returns */
static void h_Sleep(CPU *c)
{
    uint32_t ms = (uint32_t)c->rcx;
    X2_FLIGHT('Z', ms);
#ifdef _WIN32
    Sleep(ms);
#else
    if (!ms) yield_slice();
    else if (ms == 0xFFFFFFFFu) for (;;) pause();
    else {
        struct timespec ts = { ms / 1000, (long)(ms % 1000) * 1000000L };
        while (nanosleep(&ts, &ts) != 0) {}
    }
#endif
    X2_FLIGHT('z', ms);
    x2_hle_return(c, 0);
}

/* SleepEx(ms, alertable): no APC delivery, so alertable never wakes early; returns 0 (time is up) */
static void h_SleepEx(CPU *c) { h_Sleep(c); }

/* SwitchToThread(): gives up the time slice; nonzero means another thread really ran.  The host's yield does not say,
 * so return 1 for "switched" (callers use it only to decide between spinning and going on; both values are legal). */
static void h_SwitchToThread(CPU *c)
{
#ifdef _WIN32
    x2_hle_return(c, SwitchToThread() ? 1u : 0u);
#else
    yield_slice();
    x2_hle_return(c, 1);
#endif
}

/* ---- X2_HOST_PROFILE (Windows host): host-side sampling ----
 * The iOS version is host/ios/x2_host_profile.c.  Every 2 ms this suspends the main thread and each running guest thread in turn,
 * reads the host RIP, walks a few callers with RtlLookupFunctionEntry/RtlVirtualUnwind, resumes the thread and counts.
 * Translated code has one host function per guest function (L_<guest address>), so the host stack is the guest's call chain;
 * unlike X2_DUMP_AFTER, this shows where a thread really is now, not the rip of the last synchronization.
 * Every 5 seconds it writes x2_host_profile.txt in the host process's current directory:
 *   # thread <index> tid=<guest thread id> samples=<n>
 *   <count> +0x<RVA> <- +0x<RVA> ...       (RVA relative to host.exe; an address outside it is written ?0x<absolute address>)
 * tools/host_profile_win.py translates it with host.map and a PDB.  While a thread is suspended nothing allocates, locks or prints. */
#ifdef _WIN32
#define HS_THREADS 128
#define HS_SLOTS 4096
#define HS_DEPTH 8
typedef struct { uint64_t pc[HS_DEPTH], count; } hs_slot;
typedef struct { uint64_t samples, dropped; uint32_t tid; hs_slot *slots; } hs_thread;
static hs_thread *g_hs;
static HANDLE g_hs_main;
static int g_hs_depth = HS_DEPTH, g_hs_func;              /* X2_HOST_PROFILE_DEPTH: group by this many top frames (default 8) */

static int hs_unwind(HANDLE h, uint64_t *st)
{
    CONTEXT ctx;
    memset(&ctx, 0, sizeof ctx);
    ctx.ContextFlags = CONTEXT_CONTROL | CONTEXT_INTEGER;
    if (!GetThreadContext(h, &ctx)) return 0;
    int n = 0;
    __try {
        while (n < g_hs_depth) {
            DWORD64 base = 0;
            PRUNTIME_FUNCTION fe = RtlLookupFunctionEntry(ctx.Rip, &base, NULL);
            /* X2_HOST_PROFILE_FUNC=1: record the start of each frame's function instead of the exact address, merging samples of one function */
            st[n++] = g_hs_func && fe ? base + fe->BeginAddress : ctx.Rip;
            if (n >= g_hs_depth) break;
            if (!fe) {                                   /* leaf function: return address on top of the stack */
                ctx.Rip = *(DWORD64 *)(uintptr_t)ctx.Rsp;
                ctx.Rsp += 8;
            } else {
                PVOID hd = NULL;
                DWORD64 frame = 0;
                RtlVirtualUnwind(UNW_FLAG_NHANDLER, base, ctx.Rip, fe, &ctx, &hd, &frame, NULL);
            }
            if (!ctx.Rip) break;
        }
    } __except (EXCEPTION_EXECUTE_HANDLER) {
    }
    return n;
}

static void hs_record(int idx, uint32_t tid, const uint64_t *st, int n)
{
    hs_thread *t = &g_hs[idx];
    t->tid = tid;
    t->samples++;
    uint64_t key[HS_DEPTH] = {0};
    memcpy(key, st, (size_t)n * 8);
    uint64_t hsh = 1469598103934665603ull;
    for (int k = 0; k < HS_DEPTH; k++) hsh = (hsh ^ key[k]) * 1099511628211ull;
    for (int p = 0; p < HS_SLOTS; p++) {
        hs_slot *s = &t->slots[(hsh + (uint64_t)p) % HS_SLOTS];
        if (!s->count) { memcpy(s->pc, key, sizeof key); s->count = 1; return; }
        if (!memcmp(s->pc, key, sizeof key)) { s->count++; return; }
    }
    t->dropped++;
}

static int hs_cmp(const void *a, const void *b)
{
    const hs_slot *x = a, *y = b;
    return x->count < y->count ? 1 : x->count > y->count ? -1 : 0;
}

static void hs_write(void)
{
    FILE *f = fopen("x2_host_profile.txt", "w");
    if (!f) return;
    uint64_t img = (uint64_t)(uintptr_t)GetModuleHandleW(NULL), size = 0;
    IMAGE_NT_HEADERS *nt = (IMAGE_NT_HEADERS *)(uintptr_t)(img + ((IMAGE_DOS_HEADER *)(uintptr_t)img)->e_lfanew);
    size = nt->OptionalHeader.SizeOfImage;
    hs_slot *tmp = malloc(sizeof(hs_slot) * HS_SLOTS);
    for (int i = 0; i < HS_THREADS && tmp; i++) {
        hs_thread *t = &g_hs[i];
        if (!t->samples) continue;
        fprintf(f, "# thread %d tid=%u samples=%llu dropped=%llu\n", i, t->tid,
                (unsigned long long)t->samples, (unsigned long long)t->dropped);
        memcpy(tmp, t->slots, sizeof(hs_slot) * HS_SLOTS);
        qsort(tmp, HS_SLOTS, sizeof *tmp, hs_cmp);
        for (int k = 0; k < 40 && tmp[k].count; k++) {
            fprintf(f, "%llu", (unsigned long long)tmp[k].count);
            for (int d = 0; d < HS_DEPTH && tmp[k].pc[d]; d++) {
                uint64_t a = tmp[k].pc[d];
                if (a >= img && a - img < size) fprintf(f, "%s+0x%llx", d ? " <- " : " ", (unsigned long long)(a - img));
                else fprintf(f, "%s?0x%llx", d ? " <- " : " ", (unsigned long long)a);
            }
            fputc('\n', f);
        }
    }
    free(tmp);
    fclose(f);
}

static DWORD WINAPI hs_main(LPVOID unused)
{
    (void)unused;
    uint64_t next = GetTickCount64() + 5000;
    for (;;) {
        Sleep(2);
        uint64_t st[HS_DEPTH];
        int n = hs_unwind(g_hs_main, st);
        if (n) hs_record(0, 0, st, n);
        long count = LOAD_ACQ(&g_nthreads);
        for (long i = 0; i < count && i + 1 < HS_THREADS; i++) {
            thread_rec *r = &g_threads[i];
            if (!r->host || LOAD_ACQ(&r->done) || !LOAD_ACQ(&r->started)) continue;
            if (SuspendThread((HANDLE)r->host) == (DWORD)-1) continue;
            n = hs_unwind((HANDLE)r->host, st);
            ResumeThread((HANDLE)r->host);
            if (n) hs_record((int)i + 1, r->tid, st, n);
        }
        if (GetTickCount64() >= next) { hs_write(); next = GetTickCount64() + 5000; }
    }
    return 0;
}
#endif

/* Called on the guest main thread before the guest's entry (x2_win64_mark_entry): with X2_HOST_PROFILE=1 starts the Windows host's sampling thread. */
void x2_win64_host_sampler_start(void)
{
#ifdef _WIN32
    const char *e = getenv("X2_HOST_PROFILE");
    if (!e || e[0] != '1' || g_hs) return;
    const char *d = getenv("X2_HOST_PROFILE_DEPTH");
    if (d && atoi(d) >= 1 && atoi(d) <= HS_DEPTH) g_hs_depth = atoi(d);
    d = getenv("X2_HOST_PROFILE_FUNC");
    g_hs_func = d && d[0] == '1';
    g_hs = calloc(HS_THREADS, sizeof *g_hs);
    if (!g_hs) return;
    for (int i = 0; i < HS_THREADS; i++) g_hs[i].slots = calloc(HS_SLOTS, sizeof(hs_slot));
    if (!DuplicateHandle(GetCurrentProcess(), GetCurrentThread(), GetCurrentProcess(), &g_hs_main,
                         0, FALSE, DUPLICATE_SAME_ACCESS)) return;
    CreateThread(NULL, 0, hs_main, NULL, 0, NULL);
#endif
}

const x2_hle_entry x2_win64_hle[] = {
    { "kernel32.dll", "Sleep", h_Sleep },
    { "kernel32.dll", "SwitchToThread", h_SwitchToThread },
    { "kernel32.dll", "SleepEx", h_SleepEx },
    { "kernel32.dll", "CreateThread", h_CreateThread },
    { "kernel32.dll", "CreateRemoteThreadEx", h_CreateRemoteThreadEx },
    { "kernel32.dll", "WaitForSingleObject", h_WaitForSingleObject },
    { "kernel32.dll", "WaitForSingleObjectEx", h_WaitForSingleObjectEx },
    { "kernel32.dll", "WaitForMultipleObjects", h_WaitForMultipleObjects },
    { "kernel32.dll", "WaitForMultipleObjectsEx", h_WaitForMultipleObjectsEx },
    { "kernel32.dll", "GetExitCodeThread", h_GetExitCodeThread },
    { "kernel32.dll", "CloseHandle", h_CloseHandle },
    { "kernel32.dll", "SuspendThread", h_SuspendThread },
    { "kernel32.dll", "GetThreadContext", h_GetThreadContext },
    { "kernel32.dll", "ResumeThread", h_ResumeThread },
    { "kernel32.dll", "OpenThread", h_OpenThread },
    { "kernel32.dll", "ExitThread", h_ExitThread },
    { "kernel32.dll", "FreeLibraryAndExitThread", h_FreeLibraryAndExitThread },
    { "kernel32.dll", "SetThreadPriority", h_SetThreadPriority },
    { "kernel32.dll", "GetThreadPriority", h_GetThreadPriority },
    { "kernel32.dll", "GetThreadTimes", h_GetThreadTimes },
    { "vcruntime140.dll", "_CxxThrowException", h_CxxThrowException },
    { "vcruntime140.dll", "__CxxFrameHandler3", h_CxxFrameHandler3 },
    { 0, 0, 0 },
};

