/*
 * eh64.c - see eh64.h.
 *
 * Two halves. The first is an ordinary x64 virtual unwind, run over GUEST
 * registers and the GUEST stack using the original image's .pdata/.xdata: the
 * lifter pushes real return addresses and executes the original prologues, so
 * the frames the unwind data describes are the frames that are really there.
 * The second reads the FuncInfo behind __CxxFrameHandler3 to decide which of
 * those frames catches.
 *
 * Everything is read out of the loaded guest image, so no table has to be
 * generated alongside the lifted code and none can go stale against it.
 */

#include "cpu64.h"

#include <stdio.h>
#include <string.h>

uint64_t es3_eh_image_base;     /* set by the loader */
int      g_eh_trace;

extern void dispatch(CPU *c, uint64_t target);
extern int  es3_cs_depth_get(void);
extern void es3_cs_depth_set(int d);

#if defined(_MSC_VER)
#define X2_TLS __declspec(thread)
#else
#define X2_TLS _Thread_local
#endif

static X2_TLS es3_ehframe_t *eh_top;

/* x2ios: a catch funclet that is running. A throw from inside it (including a rethrow)
 * unwinds out of the funclet into nothing - its return address is 0 - so the search
 * continues from the parent frame as it was when the catch was entered, at the catch
 * block's state (catchHigh), which only an enclosing try covers. */
typedef struct eh_catchctx {
    struct eh_catchctx *prev;
    CPU cpu;
    uint64_t pc;
    uint64_t funclet;   /* the catch funclet that is running */
    int state;
} eh_catchctx_t;

static X2_TLS eh_catchctx_t *ctx_top;

void es3_eh_push(es3_ehframe_t *f, uint64_t func, jmp_buf *jb)
{
    f->prev = eh_top;
    f->jb = jb;
    f->func = func;
    f->resume = 0;
    f->cs_depth = es3_cs_depth_get();
    f->ctx = ctx_top;
    eh_top = f;
}

void es3_eh_pop(es3_ehframe_t *f) { eh_top = f->prev; }

/* ---- image access ---------------------------------------------------------
 * RVAs, because every pointer in unwind and EH data is one. */
static X2_TLS uint64_t t_eh_base;
static X2_TLS uint32_t t_eh_size;

static uint64_t eh_base(void) { return t_eh_base ? t_eh_base : es3_eh_image_base; }

static uint32_t eh_size(void)
{
    uint32_t pe, size;
    if (t_eh_size) return t_eh_size;
    memcpy(&pe, (const void *)(uintptr_t)(eh_base() + 0x3c), 4);
    memcpy(&size, (const void *)(uintptr_t)(eh_base() + pe + 0x18 + 56), 4);
    t_eh_size = size;
    return size;
}

extern uint64_t x2_rt_module_base(uint64_t address);

static uint8_t *img(uint32_t rva)
{
    return (uint8_t *)(eh_base() + rva);
}

static uint32_t ru32(uint32_t rva)
{
    uint32_t v;
    if (rva > eh_size() || eh_size() - rva < 4) return 0;
    memcpy(&v, img(rva), 4);
    return v;
}

static uint16_t ru16(uint32_t rva)
{
    uint16_t v;
    if (rva > eh_size() || eh_size() - rva < 2) return 0;
    memcpy(&v, img(rva), 2);
    return v;
}

static int32_t ri32(uint32_t rva)
{
    int32_t v;
    if (rva > eh_size() || eh_size() - rva < 4) return 0;
    memcpy(&v, img(rva), 4);
    return v;
}

typedef struct { uint32_t begin, end, unwind; } rfunc_t;

/* EH data is per module, but the engine used to be pinned to the main image
 * (set by the loader).  A C++ throw from GameAssembly/UnityPlayer then looked
 * uncaught because pdata_find() searched the exe's .pdata.  Select the image
 * from the throw's ThrowInfo (or the frame's PC for non-local jumps).  The
 * state is TLS: guest threads throw independently. */
static X2_TLS rfunc_t *pdata;
static X2_TLS uint32_t pdata_n;

static void eh_init(void)
{
    uint32_t pe, dd;
    if (pdata || !eh_base()) return;
    pe = ru32(0x3c);
    /* OptionalHeader at pe+0x18, data directories 0x70 into it, exception is
     * entry 3. */
    dd = pe + 0x18 + 0x70 + 3 * 8;
    pdata = (rfunc_t *)img(ru32(dd));
    pdata_n = ru32(dd + 4) / 12;
}

static void eh_set_image(uint64_t base)
{
    if (base && base != eh_base()) {
        t_eh_base = base;
        t_eh_size = 0;
        pdata = 0;
        pdata_n = 0;
    }
    eh_init();
}

static rfunc_t *pdata_find(uint32_t rva)
{
    int lo = 0, hi = (int)pdata_n - 1;
    while (lo <= hi) {
        int m = (lo + hi) / 2;
        if (rva < pdata[m].begin) hi = m - 1;
        else if (rva >= pdata[m].end) lo = m + 1;
        else return &pdata[m];
    }
    return 0;
}

/* ---- virtual unwind -------------------------------------------------------
 * Unwinds one guest frame: restores the non-volatile registers it saved, pops
 * the return address, and leaves *pc and c->rsp describing its caller.
 *
 * The non-volatiles matter as much as rsp does. The lifted body executed the
 * `push rbx` and never reached the matching `pop`, so a frame that catches
 * without this resumes with a callee's value in its own register - which does
 * not fault, and is wrong in a way nothing reports.
 */
static uint64_t *gpr(CPU *c, int n) { return &((uint64_t *)c)[n]; }

/* Where this frame's locals are measured from: rsp once the prologue has run,
 * which is what rsp already is at a call site in the body - unless the function
 * keeps a frame register, and then it is that. Every EH offset (the catch
 * object, the unwind help slot) is relative to this. */
static uint64_t frame_establisher(CPU *c, const rfunc_t *rf)
{
    uint32_t u;
    uint8_t fr, freg, foff, ncodes;

    if (!rf) return c->rsp;
    u = rf->unwind;
    for (;;) {
        uint8_t ver_flags = *img(u);
        ncodes = *img(u + 2);
        fr = *img(u + 3);
        freg = fr & 0xf;
        foff = fr >> 4;
        if (freg) return *gpr(c, freg) - (uint64_t)foff * 16;
        if (!(ver_flags & 0x20)) break;                 /* UNW_FLAG_CHAININFO */
        u = ru32(u + 4 + (((uint32_t)ncodes + 1) & ~1u) * 2 + 8);
    }
    return c->rsp;
}

static int unwind_one(CPU *c, uint64_t *pc, uint64_t *establisher)
{
    uint32_t rva = (uint32_t)(*pc - eh_base());
    rfunc_t *rf = pdata_find(rva);
    uint32_t u, off;
    uint64_t frame_base;

    if (!rf) {                          /* leaf: only a return address */
        if (establisher) *establisher = c->rsp;
        *pc = rd64(c->rsp);
        c->rsp += 8;
        return *pc != 0;
    }
    u = rf->unwind;
    off = rva - rf->begin;
    frame_base = c->rsp;

    for (;;) {
        uint8_t ver_flags = *img(u);
        uint8_t ncodes = *img(u + 2);
        uint8_t fr = *img(u + 3);
        uint8_t freg = fr & 0xf, foff = fr >> 4;
        uint32_t codes = u + 4;
        int i;

        /* A frame register pins the establisher frame independently of how far
         * into the prologue we are, which is what the EH offsets are relative
         * to. */
        if (freg) frame_base = *gpr(c, freg) - (uint64_t)foff * 16;

        for (i = 0; i < ncodes; ) {
            uint8_t coff = *img(codes + i * 2);
            uint8_t opinfo = *img(codes + i * 2 + 1);
            uint8_t op = opinfo & 0xf, info = opinfo >> 4;
            int slots = 1;
            int apply = coff <= off;

            switch (op) {
            case 0:                                     /* PUSH_NONVOL */
                if (apply) {
                    *gpr(c, info) = rd64(c->rsp);
                    c->rsp += 8;
                }
                break;
            case 1:                                     /* ALLOC_LARGE */
                if (info == 0) {
                    slots = 2;
                    if (apply) c->rsp += (uint64_t)ru16(codes + (i + 1) * 2) * 8;
                } else {
                    slots = 3;
                    if (apply) c->rsp += ru32(codes + (i + 1) * 2);
                }
                break;
            case 2:                                     /* ALLOC_SMALL */
                if (apply) c->rsp += (uint64_t)info * 8 + 8;
                break;
            case 3:                                     /* SET_FPREG */
                if (apply) c->rsp = *gpr(c, freg) - (uint64_t)foff * 16;
                break;
            case 4:                                     /* SAVE_NONVOL */
                slots = 2;
                if (apply)
                    *gpr(c, info) =
                        rd64(frame_base + (uint64_t)ru16(codes + (i + 1) * 2) * 8);
                break;
            case 5:                                     /* SAVE_NONVOL_FAR */
                slots = 3;
                if (apply)
                    *gpr(c, info) = rd64(frame_base + ru32(codes + (i + 1) * 2));
                break;
            case 8:                                     /* SAVE_XMM128 */
                slots = 2;
                if (apply)
                    rd128(frame_base + (uint64_t)ru16(codes + (i + 1) * 2) * 16, &c->xmm[info]);
                break;
            case 9:                                     /* SAVE_XMM128_FAR */
                slots = 3;
                if (apply) rd128(frame_base + ru32(codes + (i + 1) * 2), &c->xmm[info]);
                break;
            default: break;                             /* PUSH_MACHFRAME */
            }
            i += slots;
        }
        if (ver_flags & 0x20) {                         /* UNW_FLAG_CHAININFO */
            uint32_t chain = u + 4 + (((uint32_t)ncodes + 1) & ~1u) * 2;
            u = ru32(chain + 8);
            off = 0xffffffffu;                          /* parent codes all apply */
            continue;
        }
        break;
    }
    if (establisher) *establisher = c->rsp;
    *pc = rd64(c->rsp);
    c->rsp += 8;
    return *pc != 0;
}

/* ---- __CxxFrameHandler3 data ---------------------------------------------- */
typedef struct {
    uint32_t magic;
    int32_t  max_state;
    int32_t  unwind_map;
    int32_t  n_try;
    int32_t  try_map;
    int32_t  n_ip;
    int32_t  ip_map;
    int32_t  unwind_help;
} funcinfo_t;

static int funcinfo_at(uint32_t unwind, funcinfo_t *fi)
{
    uint8_t ver_flags, ncodes;
    uint32_t hd, rva;

    if (!unwind) return 0;
    ver_flags = *img(unwind);
    /* x2ios: UHANDLER too - a function with destructors but no try has only the
     * unwind handler, and its unwind map is exactly what has to run. */
    if (!(ver_flags & 0x18)) return 0;                  /* no UNW_FLAG_EHANDLER / UHANDLER */
    ncodes = *img(unwind + 2);
    hd = unwind + 4 + (((uint32_t)ncodes + 1) & ~1u) * 2;
    rva = ru32(hd + 4);                                 /* language-specific data */
    if (!rva) return 0;
    memcpy(fi, img(rva), sizeof *fi);
    /* 0x1993052x are the MSVC revisions. Anything else is a different
     * personality routine - __C_specific_handler's scope table, say - and is
     * not ours to interpret. */
    if ((fi->magic & 0xfffffff0u) != 0x19930520u) return 0;
    return 1;
}

static int state_at(const funcinfo_t *fi, uint32_t rva)
{
    int i, st = -1;
    for (i = 0; i < fi->n_ip; i++) {
        if ((uint32_t)ri32(fi->ip_map + 8 * i) > rva) break;
        st = ri32(fi->ip_map + 8 * i + 4);
    }
    return st;
}

static const char *td_name(uint32_t td)
{
    return td ? (const char *)img(td + 16) : 0;
}

/* ThrowInfo and everything reachable from it live in the module that threw;
 * catch type descriptors live in the module of the frame being examined. */
static X2_TLS uint64_t t_throw_base;

static uint64_t throw_base(void) { return t_throw_base ? t_throw_base : eh_base(); }

static uint32_t ru32_at(uint64_t base, uint32_t rva)
{
    uint32_t v;
    memcpy(&v, (const void *)(uintptr_t)(base + rva), 4);
    return v;
}

static int32_t ri32_at(uint64_t base, uint32_t rva)
{
    int32_t v;
    memcpy(&v, (const void *)(uintptr_t)(base + rva), 4);
    return v;
}

static const char *td_name_at(uint64_t base, uint32_t td)
{
    return td ? (const char *)(uintptr_t)(base + td + 16) : 0;
}

/* Does this catch accept the thrown type? ti is the ThrowInfo the guest handed
 * to _CxxThrowException; catch_td is in the current (frame) image. */
static int catch_matches(uint32_t catch_td, uint32_t ti, uint32_t *size)
{
    uint32_t cta, n, i;
    const char *want;
    uint64_t tb = throw_base();

    if (!catch_td) { *size = 8; return 1; }             /* catch(...) */
    want = td_name(catch_td);
    cta = (uint32_t)ri32_at(tb, ti + 0x0c);
    if (!cta || !want) return 0;
    n = ru32_at(tb, cta);
    for (i = 0; i < n && i < 64; i++) {
        uint32_t ct = ru32_at(tb, cta + 4 + 4 * i);
        const char *have = td_name_at(tb, (uint32_t)ri32_at(tb, ct + 4));
        if (have && !strcmp(have, want)) {
            *size = ru32_at(tb, ct + 0x14);
            return 1;
        }
    }
    return 0;
}

/* ---- the throw ------------------------------------------------------------
 * x2ios: two phases, as on Windows. The search runs on a copy of the guest state
 * and changes nothing; only once a frame is known to catch are the frames below
 * it unwound for real - their unwind-map actions (destructors) run - followed by
 * the catching frame down to the try block, and then the catch funclet. */
typedef struct {
    uint32_t handler, obj_off, obj_size, adjectives;
    int try_lo, catch_high;
    uint32_t cont;                  /* FH4 metadata continuation (module RVA), 0 = use funclet's rax */
} eh_hit_t;

static int find_catch(const funcinfo_t *fi, int st, uint32_t ti, eh_hit_t *h)
{
    int t, best_low = -1, found = 0;
    for (t = 0; t < fi->n_try; t++) {
        int32_t lo = ri32(fi->try_map + 20 * t);
        int32_t hi = ri32(fi->try_map + 20 * t + 4);
        int32_t ch = ri32(fi->try_map + 20 * t + 8);
        int32_t nc = ri32(fi->try_map + 20 * t + 12);
        uint32_t ha = (uint32_t)ri32(fi->try_map + 20 * t + 16);
        int k;
        if (st < lo || st > hi || lo <= best_low) continue;
        for (k = 0; k < nc; k++) {
            uint32_t td = (uint32_t)ri32(ha + 20 * k + 4);
            uint32_t sz = 8;
            if (!catch_matches(td, ti, &sz)) continue;
            best_low = lo;
            h->adjectives = ru32(ha + 20 * k);
            h->handler = (uint32_t)ri32(ha + 20 * k + 12);
            h->obj_off = (uint32_t)ri32(ha + 20 * k + 8);
            h->obj_size = sz;
            h->try_lo = lo;
            h->catch_high = ch;
            h->cont = 0;
            found = 1;
            break;
        }
    }
    return found;
}

/* Run the unwind-map actions from state `from` down to (not including) `to`.
 * Actions are guest funclets that reach the frame's locals through rdx. */
static void run_unwind(CPU *c, const funcinfo_t *fi, int from, int to,
                       uint64_t establisher, uint64_t fsp)
{
    CPU save = *c;
    int st = from, guard = 0;
    while (st > to && st >= 0 && st < fi->max_state && guard++ < 4096) {
        int32_t next = ri32(fi->unwind_map + 8 * st);
        uint32_t action = (uint32_t)ri32(fi->unwind_map + 8 * st + 4);
        if (action) {
            if (g_eh_trace)
                fprintf(stderr, "[eh]   unwind state %d action %#llx frame %#llx\n", st,
                        (unsigned long long)(eh_base() + action),
                        (unsigned long long)establisher);
            c->rcx = 0;
            c->rdx = establisher;
            c->rsp = fsp;
            push64(c, 0);
            dispatch(c, eh_base() + action);
            *c = save;
        }
        st = next;
    }
    *c = save;
}

/* ---- __CxxFrameHandler4 (compressed FuncInfo4) --------------------------
 * MSVC 2019+ encodes the same information as FH3 in a variable-length,
 * unaligned record (see the FH4 format notes in docs/reference/cpu.md).
 * Only the pieces the search needs are decoded: IP-to-state, try blocks,
 * handler maps and unwind actions. */
typedef struct {
    uint8_t header;
    uint32_t unwind_map, try_map, ip_map, frame;
} funcinfo4_t;

static uint32_t comp(uint32_t *pp)
{
    uint32_t p = *pp, sz = eh_size();
    uint8_t b;
    uint32_t n, shift, v = 0;
    if (p >= sz) { *pp = sz; return 0; }
    b = *img(p);
    if (!(b & 1)) { n = 1; shift = 1; }
    else if ((b & 3) == 1) { n = 2; shift = 2; }
    else if ((b & 7) == 3) { n = 3; shift = 3; }
    else if ((b & 0xf) == 7) { n = 4; shift = 4; }
    else {
        if (p + 5 > sz) { *pp = sz; return 0; }
        *pp = p + 5;
        return ru32(p + 1);
    }
    if (p + n > sz) { *pp = sz; return 0; }
    for (uint32_t i = 0; i < n; i++) v |= (uint32_t)*img(p + i) << (8 * i);
    *pp = p + n;
    return v >> shift;
}

static int funcinfo4_at(uint32_t unwind, uint32_t fn_rva, funcinfo4_t *fi)
{
    uint8_t ver_flags, ncodes, h;
    uint32_t hd, rva, p;

    if (!unwind) return 0;
    ver_flags = *img(unwind);
    if (!(ver_flags & 0x18)) return 0;
    ncodes = *img(unwind + 2);
    hd = unwind + 4 + (((uint32_t)ncodes + 1) & ~1u) * 2;
    rva = ru32(hd + 4);
    if (!rva) return 0;
    if ((ru32(rva) & 0xfffffff0u) == 0x19930520u) return 0;   /* FH3 */
    h = *img(rva);
    if ((h & 0x80) || !(h & 0x10)) return 0;                  /* reserved / no try map */
    memset(fi, 0, sizeof *fi);
    fi->header = h;
    p = rva + 1;
    if (h & 0x04) (void)comp(&p);                             /* BBT flags */
    if (h & 0x08) { fi->unwind_map = ru32(p); p += 4; }
    fi->try_map = ru32(p);
    p += 4;
    if (h & 0x02) {                                            /* separated code */
        uint32_t seg = ru32(p), q, n;
        p += 4;
        if (seg) {
            q = seg;
            n = comp(&q);
            for (uint32_t i = 0; i < n && i < 4096; i++) {
                uint32_t start = ru32(q), map = ru32(q + 4);
                q += 8;
                if (start == fn_rva) { fi->ip_map = map; break; }
            }
        }
    } else {
        fi->ip_map = ru32(p);
        p += 4;
    }
    if (h & 0x01) fi->frame = comp(&p);
    if (!fi->try_map || fi->try_map >= eh_size()) return 0;
    if (fi->unwind_map >= eh_size() || fi->ip_map >= eh_size()) return 0;
    {   /* one structural sanity check so a __C_specific_handler LSDA is not
         * mistaken for FH4: sane state ranges and an in-image handler array */
        uint32_t q = fi->try_map, n = comp(&q);
        uint32_t lo, hi, ch, ha, hq, nh;
        if (n == 0 || n > 1024) return 0;
        lo = comp(&q); hi = comp(&q); ch = comp(&q);
        ha = ru32(q);
        if (lo > hi || hi > ch || !ha || ha >= eh_size()) return 0;
        hq = ha;
        nh = comp(&hq);
        if (nh == 0 || nh > 256) return 0;
    }
    return 1;
}

static int state4_at(const funcinfo4_t *fi, uint32_t pc_rva, uint32_t fn_rva)
{
    uint32_t p, n, prev = 0;
    int st = -1;
    if (!fi->ip_map) return -1;
    p = fi->ip_map;
    n = comp(&p);
    for (uint32_t i = 0; i < n && i < 65536; i++) {
        uint32_t d = comp(&p), s = comp(&p);
        uint32_t ip = fn_rva + prev + d;
        if (ip > pc_rva) break;
        st = (int)s - 1;
        prev = ip - fn_rva;
    }
    return st;
}

static int find_catch4(const funcinfo4_t *fi, int st, uint32_t fn_rva,
                       uint32_t ti, eh_hit_t *h)
{
    uint32_t p = fi->try_map, n, t;
    int best_low = -1, found = 0;

    n = comp(&p);
    for (t = 0; t < n && t < 65536; t++) {
        uint32_t lo = comp(&p), hi = comp(&p), ch = comp(&p);
        uint32_t ha = ru32(p);
        uint32_t q, nh, k;
        p += 4;
        if (st < (int)lo || st > (int)hi || (int)lo <= best_low || !ha) continue;
        q = ha;
        nh = comp(&q);
        for (k = 0; k < nh && k < 65536; k++) {
            uint8_t hh = *img(q++);
            uint32_t adj = 0, td = 0, obj = 0, size = 8, handler, cont, cval = 0;
            if (hh & 1) adj = comp(&q);
            if (hh & 2) { td = ru32(q); q += 4; }
            if (hh & 4) obj = comp(&q);
            handler = ru32(q);
            q += 4;
            cont = (hh >> 4) & 3;
            if (cont) {
                if (hh & 8) {
                    cval = ru32(q);
                    q += 4;
                    for (uint32_t x = 1; x < cont; x++) q += 4;
                } else {
                    cval = comp(&q);
                    for (uint32_t x = 1; x < cont; x++) (void)comp(&q);
                }
            }
            if (!catch_matches(td, ti, &size)) continue;
            best_low = (int)lo;
            h->adjectives = adj;
            h->handler = handler;
            h->obj_off = obj;
            h->obj_size = size;
            h->try_lo = (int)lo;
            h->catch_high = (int)ch;
            h->cont = cval ? ((hh & 8) ? cval : fn_rva + cval) : 0;
            found = 1;
            break;
        }
    }
    return found;
}

typedef struct { uint32_t next, action, object; uint8_t type; } uw4_t;

/* Decode unwind-map entry `idx`; the map is a chain where each entry stores
 * the byte distance back to the previous one. */
static int uw4_entry(const funcinfo4_t *fi, uint32_t idx, uw4_t *e, uint32_t *start)
{
    uint32_t p, n;
    if (!fi->unwind_map) return 0;
    p = fi->unwind_map;
    n = comp(&p);
    if (idx >= n || idx > 65536) return 0;
    for (uint32_t i = 0; i <= idx; i++) {
        uint32_t s = p, v = comp(&p);
        e->type = (uint8_t)(v & 3);
        e->next = v >> 2;
        e->action = 0;
        e->object = 0;
        if (e->type == 1 || e->type == 2) {
            e->action = ru32(p);
            p += 4;
            e->object = comp(&p);
        } else if (e->type == 3) {
            e->action = ru32(p);
            p += 4;
        }
        if (i == idx) { if (start) *start = s; return 1; }
    }
    return 0;
}

static int uw4_state_at_offset(const funcinfo4_t *fi, uint32_t off)
{
    uint32_t p, n, i;
    if (!fi->unwind_map) return -1;
    p = fi->unwind_map;
    n = comp(&p);
    for (i = 0; i < n && i < 65536; i++) {
        uint32_t s = p, v = comp(&p);
        uint8_t type = (uint8_t)(v & 3);
        if (type == 1 || type == 2) { p += 4; (void)comp(&p); }
        else if (type == 3) p += 4;
        if (s == off) return (int)i;
        if (s > off) break;
    }
    return -1;
}

static void run_unwind4(CPU *c, const funcinfo4_t *fi, int from, int to,
                        uint64_t establisher, uint64_t fsp)
{
    CPU save = *c;
    int st = from, guard = 0;

    while (st > to && st >= 0 && guard++ < 65536) {
        uw4_t e;
        uint32_t start = 0;
        if (!uw4_entry(fi, (uint32_t)st, &e, &start)) break;
        if (e.action) {
            if (g_eh_trace)
                fprintf(stderr, "[eh]   FH4 unwind state %d type %u action %#llx object %#x\n",
                        st, e.type, (unsigned long long)(eh_base() + e.action), e.object);
            c->rsp = fsp;
            push64(c, 0);
            if (e.type == 1) c->rcx = establisher + e.object;
            else if (e.type == 2) c->rcx = rd64(establisher + e.object);
            else { c->rcx = 0; c->rdx = establisher; }
            dispatch(c, eh_base() + e.action);
            *c = save;
        }
        if (!e.next) { st = -1; break; }
        st = uw4_state_at_offset(fi, start - e.next);
    }
    *c = save;
}

/* Walk guest frames from *ppc. Stops at the first frame that catches and leaves
 * c describing it; with `exec`, frames passed on the way are unwound for real. */
static int eh_search(CPU *c, uint64_t *ppc, uint32_t ti, int exec, uint64_t fsp,
                     eh_hit_t *h, uint64_t *pest, uint64_t *pfn, int *pst,
                     uint64_t *pbase)
{
    uint64_t pc = *ppc, establisher = 0;
    int forced = -2, depth;
    eh_catchctx_t *ctx = ctx_top;

    for (depth = 0; depth < 512 && pc; depth++) {
        /* Frames cross module boundaries (IL2CPP throws, UnityPlayer catches):
         * switch the unwind/FuncInfo image to the module that owns this PC. */
        uint64_t frame_mod = x2_rt_module_base(pc);
        if (frame_mod) eh_set_image(frame_mod);
        if (!pdata) return 0;
        uint32_t rva = (uint32_t)(pc - eh_base());
        rfunc_t *rf = pdata_find(rva);
        funcinfo_t fi;

        if (g_eh_trace)
            fprintf(stderr, "[eh]   %s frame %2d pc %#llx fn %#llx\n", exec ? "unwind" : "search",
                    depth, (unsigned long long)pc,
                    (unsigned long long)(rf ? eh_base() + rf->begin : 0));
        /* The running catch funclet shares its parent's FuncInfo, but it is not a
         * frame of its own as far as catching goes: step out of it into the parent.
         * (Destructors of locals inside the catch block are not run - limitation.) */
        int in_funclet = ctx && rf && eh_base() + rf->begin == ctx->funclet;
        if (rf && !in_funclet) {
            funcinfo4_t fi4;
            if (funcinfo_at(rf->unwind, &fi)) {
                int st = forced != -2 ? forced : state_at(&fi, rva - 1);
                establisher = frame_establisher(c, rf);
                if (find_catch(&fi, st, ti, h)) {
                    *ppc = pc;
                    *pest = establisher;
                    *pfn = eh_base() + rf->begin;
                    *pst = st;
                    if (pbase) *pbase = eh_base();
                    if (exec) run_unwind(c, &fi, st, h->try_lo, establisher, fsp);
                    return 1;
                }
                if (exec) run_unwind(c, &fi, st, -1, establisher, fsp);
            } else if (funcinfo4_at(rf->unwind, rf->begin, &fi4)) {
                int st = forced != -2 ? forced : state4_at(&fi4, rva - 1, rf->begin);
                establisher = frame_establisher(c, rf);
                if (find_catch4(&fi4, st, rf->begin, ti, h)) {
                    *ppc = pc;
                    *pest = establisher;
                    *pfn = eh_base() + rf->begin;
                    *pst = st;
                    if (pbase) *pbase = eh_base();
                    if (exec) run_unwind4(c, &fi4, st, h->try_lo, establisher, fsp);
                    return 1;
                }
                if (exec) run_unwind4(c, &fi4, st, -1, establisher, fsp);
            }
        }
        forced = -2;
        if (!unwind_one(c, &pc, &establisher)) {
            if (!ctx) break;
            /* out of a catch funclet: carry on in its parent */
            *c = ctx->cpu;
            pc = ctx->pc;
            forced = ctx->state;
            ctx = ctx->prev;
        }
    }
    return 0;
}

int es3_eh_throw(CPU *c, uint64_t ret_pc, uint64_t obj, uint64_t throw_info)
{
    uint32_t ti;
    uint64_t pc, establisher, fn, fsp, cont, catch_base = 0;
    eh_hit_t h;
    int st;
    CPU probe;
    es3_ehframe_t *f;
    eh_catchctx_t cx;

    if (!obj || !throw_info || !ret_pc) return 0;
    /* ThrowInfo, its type names and the thrower's FuncInfo live in the throwing
     * module; the catching frame may be in another one (eh_search switches per
     * frame).  Keep the throw image separately for catch_matches. */
    uint64_t base = x2_rt_module_base(throw_info);
    if (!base) base = x2_rt_module_base(ret_pc);
    if (!base) return 0;
    t_throw_base = base;
    eh_set_image(base);
    if (!pdata) return 0;
    ti = (uint32_t)(throw_info - base);
    /* Funclets run below everything that is live: the thrown object sits in the
     * thrower's frame, which is the deepest guest frame there is. */
    fsp = (c->rsp - 0x400) & ~(uint64_t)15;
    if (g_eh_trace)
        fprintf(stderr, "[eh] throw obj %#llx ti %#llx from %#llx, rsp %#llx\n",
                (unsigned long long)obj, (unsigned long long)throw_info,
                (unsigned long long)ret_pc, (unsigned long long)c->rsp);

    probe = *c;
    pc = ret_pc;
    if (!eh_search(&probe, &pc, ti, 0, fsp, &h, &establisher, &fn, &st, &catch_base)) {
        if (g_eh_trace) fprintf(stderr, "[eh] no guest frame caught the throw\n");
        return 0;
    }
    for (f = eh_top; f; f = f->prev)
        if (f->func == fn) break;
    if (!f) {
        fprintf(stderr, "[eh] %#llx catches at state %d but has no landing pad - not lifted with EH?\n",
                (unsigned long long)fn, st);
        return 0;
    }

    pc = ret_pc;
    eh_search(c, &pc, ti, 1, fsp, &h, &establisher, &fn, &st, &catch_base);

    /* The catch parameter is a local of the catching frame: a reference gets the
     * object's address, a value gets a copy (no copy constructor is run). */
    if (h.obj_off) {
        if (h.adjectives & 0x8)
            memcpy((void *)(uintptr_t)(establisher + h.obj_off), &obj, 8);
        else
            memcpy((void *)(uintptr_t)(establisher + h.obj_off), (void *)(uintptr_t)obj,
                   h.obj_size < 256 ? h.obj_size : 256);
    }
    if (g_eh_trace)
        fprintf(stderr, "[eh] catch in %#llx state %d funclet %#llx frame %#llx\n",
                (unsigned long long)fn, st, (unsigned long long)(catch_base + h.handler),
                (unsigned long long)establisher);

    cx.prev = ctx_top;
    cx.cpu = *c;
    cx.pc = pc;
    cx.state = h.catch_high;
    cx.funclet = catch_base + h.handler;
    ctx_top = &cx;
    c->rdx = establisher;
    c->rcx = 0;
    c->rsp = fsp;
    push64(c, 0);
    dispatch(c, catch_base + h.handler);
    /* FH4 stores the continuation in the handler map; its catch funclets
     * typically return 0 when they take the catch.  FH3 returns it in rax. */
    cont = h.cont ? catch_base + h.cont : c->rax;
    ctx_top = cx.prev;

    *c = cx.cpu;
    c->rsp = establisher;
    c->rip = cont;
    f->resume = cont;
    es3_cs_depth_set(f->cs_depth);
    eh_top = f;
    ctx_top = (eh_catchctx_t *)f->ctx;
    longjmp(*f->jb, 1);
}
