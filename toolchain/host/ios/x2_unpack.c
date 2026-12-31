#include "x2_unpack.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#ifdef _WIN32                       /* tests/tools/unpack only */
#include <direct.h>
#define fseeko _fseeki64
#define ftello _ftelli64
#define mkdir(p, m) _mkdir(p)
#define stat _stat64
#endif

enum { INPUT = 1 << 18, WINDOW = 1 << 18, FAST = 10 };      /* the window also serves as output buffer; deflate64 reaches back 64 KiB */

typedef struct {
    char *name;                     /* UTF-8 with '/' */
    uint64_t packed, size, offset;
    uint32_t crc;
    uint16_t method, flags;
    int skip;
} entry;

typedef struct {
    FILE *in, *out;
    uint64_t left;                  /* packed bytes not read yet */
    uint8_t *input, *window;
    size_t at, have;
    uint64_t bits; unsigned nbits;
    uint64_t made, flushed, size;
    uint32_t crc;
    int error;
    const x2_unpack_options *o;
    uint64_t *done, total;
} stream;

static uint16_t le16(const uint8_t *p) { return (uint16_t)(p[0] | p[1] << 8); }
static uint32_t le32(const uint8_t *p) { return le16(p) | (uint32_t)le16(p + 2) << 16; }
static uint64_t le64(const uint8_t *p) { return le32(p) | (uint64_t)le32(p + 4) << 32; }
static int lower(int c) { return c >= 'A' && c <= 'Z' ? c + 32 : c; }

static uint32_t crc_update(uint32_t crc, const uint8_t *p, size_t n)
{
    static uint32_t t[8][256];
    if (!t[7][255]) {
        for (uint32_t i = 0; i < 256; i++) { uint32_t c = i; for (int k = 0; k < 8; k++) c = c >> 1 ^ (c & 1 ? 0xEDB88320u : 0); t[0][i] = c; }
        for (int k = 1; k < 8; k++) for (int i = 0; i < 256; i++) t[k][i] = t[k - 1][i] >> 8 ^ t[0][t[k - 1][i] & 255];
    }
    crc = ~crc;
    for (; n >= 8; p += 8, n -= 8) {
        uint32_t a = crc ^ le32(p), b = le32(p + 4);
        crc = t[7][a & 255] ^ t[6][a >> 8 & 255] ^ t[5][a >> 16 & 255] ^ t[4][a >> 24]
            ^ t[3][b & 255] ^ t[2][b >> 8 & 255] ^ t[1][b >> 16 & 255] ^ t[0][b >> 24];
    }
    while (n--) crc = crc >> 8 ^ t[0][(crc ^ *p++) & 255];
    return ~crc;
}

/* ---- output ---- */

static void fail(stream *s, int error) { if (!s->error) s->error = error; }

static void emit(stream *s, const uint8_t *p, size_t n)
{
    if (s->error || !n) return;
    s->crc = crc_update(s->crc, p, n);
    if (fwrite(p, 1, n, s->out) != n) { fail(s, errno == ENOSPC ? X2_UNPACK_SPACE : X2_UNPACK_WRITE); return; }
    *s->done += n;
    if (s->o->progress) s->o->progress(s->o->context, *s->done, s->total);
}
static void flush_window(stream *s)
{
    emit(s, s->window + (s->flushed & (WINDOW - 1)), (size_t)(s->made - s->flushed));
    s->flushed = s->made;
}
static inline void put(stream *s, uint8_t c)
{
    s->window[s->made++ & (WINDOW - 1)] = c;
    if (!(s->made & (WINDOW - 1))) flush_window(s);
}

/* ---- input ---- */

static int fill(stream *s)
{
    if (!s->left) return 0;
    s->have = fread(s->input, 1, s->left < INPUT ? (size_t)s->left : INPUT, s->in);
    s->at = 0;
    if (!s->have) { fail(s, X2_UNPACK_READ); return 0; }
    s->left -= s->have;
    return 1;
}
static inline void need(stream *s, unsigned n)
{
    while (s->nbits < n) {
        if (s->at == s->have && !fill(s)) { fail(s, X2_UNPACK_DAMAGED); s->nbits += 32; return; }   /* zeros; the caller sees the error */
        s->bits |= (uint64_t)s->input[s->at++] << s->nbits;
        s->nbits += 8;
    }
}
static inline uint32_t take(stream *s, unsigned n)
{
    if (!n) return 0;
    need(s, n);
    uint32_t v = (uint32_t)(s->bits & ((1ull << n) - 1));
    s->bits >>= n; s->nbits -= n;
    return v;
}

/* ---- inflate ---- */

typedef struct { uint16_t fast[1 << FAST], count[16], symbol[288]; } codes;     /* fast: symbol << 4 | length, 0 for a longer code */

static int make_codes(codes *c, const uint8_t *lengths, unsigned n)
{
    uint16_t offset[16], next[16];
    memset(c, 0, sizeof *c);
    for (unsigned i = 0; i < n; i++) c->count[lengths[i]]++;
    c->count[0] = 0;
    int left = 1;
    for (int i = 1; i < 16; i++) { left = (left << 1) - c->count[i]; if (left < 0) return 0; }
    offset[1] = 0; next[1] = 0;
    for (int i = 1; i < 15; i++) { offset[i + 1] = offset[i] + c->count[i]; next[i + 1] = (uint16_t)((next[i] + c->count[i]) << 1); }
    for (unsigned i = 0; i < n; i++) {
        unsigned len = lengths[i];
        if (!len) continue;
        c->symbol[offset[len]++] = (uint16_t)i;
        unsigned code = next[len]++, r = 0;
        if (len > FAST) continue;
        for (unsigned k = 0; k < len; k++) r |= (code >> k & 1) << (len - 1 - k);
        for (; r < 1 << FAST; r += 1u << len) c->fast[r] = (uint16_t)(i << 4 | len);
    }
    return 1;
}
static inline int symbol(stream *s, const codes *c)
{
    /* near the end of the data fewer bits than the longest code may be left */
    while (s->nbits < 15 && (s->at < s->have || fill(s))) { s->bits |= (uint64_t)s->input[s->at++] << s->nbits; s->nbits += 8; }
    uint16_t f = c->fast[s->bits & ((1 << FAST) - 1)];
    if (f && (f & 15) <= s->nbits) { s->bits >>= f & 15; s->nbits -= f & 15; return f >> 4; }
    int code = 0, first = 0, index = 0;
    for (unsigned len = 1; len < 16 && len <= s->nbits; len++) {
        code |= (int)(s->bits >> (len - 1) & 1);
        int count = c->count[len];
        if (code - count < first) { s->bits >>= len; s->nbits -= len; return c->symbol[index + (code - first)]; }
        index += count; first = (first + count) << 1; code <<= 1;
    }
    fail(s, X2_UNPACK_DAMAGED);
    return -1;
}

static void inflate_blocks(stream *s, int wide)
{
    static const uint16_t length_base[29] = { 3,4,5,6,7,8,9,10,11,13,15,17,19,23,27,31,35,43,51,59,67,83,99,115,131,163,195,227,258 };
    static const uint8_t length_bits[29] = { 0,0,0,0,0,0,0,0,1,1,1,1,2,2,2,2,3,3,3,3,4,4,4,4,5,5,5,5,0 };
    static const uint32_t distance_base[32] = { 1,2,3,4,5,7,9,13,17,25,33,49,65,97,129,193,257,385,513,769,1025,1537,2049,3073,4097,6145,
                                                8193,12289,16385,24577,32769,49153 };
    static const uint8_t distance_bits[32] = { 0,0,0,0,1,1,2,2,3,3,4,4,5,5,6,6,7,7,8,8,9,9,10,10,11,11,12,12,13,13,14,14 };
    static const uint8_t order[19] = { 16,17,18,0,8,7,9,6,10,5,11,4,12,3,13,2,14,1,15 };
    codes *lit = malloc(sizeof *lit), *dist = malloc(sizeof *dist);
    if (!lit || !dist) { fail(s, X2_UNPACK_READ); goto end; }
    for (int last = 0; !last && !s->error; ) {
        last = (int)take(s, 1);
        unsigned kind = take(s, 2);
        if (kind == 0) {
            take(s, s->nbits & 7);
            uint32_t n = take(s, 16), inverse = take(s, 16);
            if ((n ^ inverse) != 0xFFFF) { fail(s, X2_UNPACK_DAMAGED); break; }
            while (n-- && !s->error) put(s, (uint8_t)take(s, 8));
            continue;
        }
        uint8_t lengths[320] = { 0 };
        unsigned nlit = 288, ndist = 32;
        if (kind == 1) {
            for (int i = 0; i < 288; i++) lengths[i] = i < 144 ? 8 : i < 256 ? 9 : i < 280 ? 7 : 8;
            memset(lengths + 288, 5, 32);
        } else if (kind == 2) {
            uint8_t small[19] = { 0 };
            nlit = take(s, 5) + 257; ndist = take(s, 5) + 1;
            unsigned n = take(s, 4) + 4, i = 0;
            if (nlit > 288) { fail(s, X2_UNPACK_DAMAGED); break; }
            for (unsigned k = 0; k < n; k++) small[order[k]] = (uint8_t)take(s, 3);
            if (s->error || !make_codes(lit, small, 19)) { fail(s, X2_UNPACK_DAMAGED); break; }
            while (i < nlit + ndist && !s->error) {
                int v = symbol(s, lit);
                if (v < 0) break;
                if (v < 16) { lengths[i++] = (uint8_t)v; continue; }
                uint8_t fillwith = 0; unsigned repeat;
                if (v == 16) { if (!i) { fail(s, X2_UNPACK_DAMAGED); break; } fillwith = lengths[i - 1]; repeat = 3 + take(s, 2); }
                else repeat = v == 17 ? 3 + take(s, 3) : 11 + take(s, 7);
                if (i + repeat > nlit + ndist) { fail(s, X2_UNPACK_DAMAGED); break; }
                memset(lengths + i, fillwith, repeat); i += repeat;
            }
            if (s->error) break;
        } else { fail(s, X2_UNPACK_DAMAGED); break; }
        if (!make_codes(lit, lengths, nlit) || !make_codes(dist, lengths + nlit, ndist)) { fail(s, X2_UNPACK_DAMAGED); break; }
        while (!s->error) {
            int v = symbol(s, lit);
            if (v < 256) { if (v >= 0) put(s, (uint8_t)v); if (s->made > s->size) fail(s, X2_UNPACK_DAMAGED); continue; }
            if (v == 256) break;
            v -= 257;
            if (v > 28) { fail(s, X2_UNPACK_DAMAGED); break; }
            uint32_t n = wide && v == 28 ? 3 + take(s, 16) : length_base[v] + take(s, length_bits[v]);
            int d = symbol(s, dist);
            if (d < 0 || (d > 29 && !wide)) { fail(s, X2_UNPACK_DAMAGED); break; }
            uint64_t back = distance_base[d] + (uint64_t)take(s, distance_bits[d]);
            if (back > s->made || s->made + n > s->size) { fail(s, X2_UNPACK_DAMAGED); break; }
            while (n--) put(s, s->window[(s->made - back) & (WINDOW - 1)]);
        }
    }
    flush_window(s);
end:
    free(lit); free(dist);
}

/* ---- names ---- */

static int is_utf8(const uint8_t *p, size_t n)
{
    for (size_t i = 0; i < n; ) {
        unsigned c = p[i++], more = c < 0x80 ? 0 : c >= 0xC2 && c < 0xE0 ? 1 : c >= 0xE0 && c < 0xF0 ? 2 : c >= 0xF0 && c < 0xF5 ? 3 : 9;
        if (more == 9 || more > n - i) return 0;
        while (more--) if ((p[i++] & 0xC0) != 0x80) return 0;
    }
    return 1;
}
static int same(const char *a, const char *b, size_t n)      /* b has n bytes, a ends with them */
{
    size_t i = 0;
    for (; i < n; i++) if (lower((uint8_t)a[i]) != lower((uint8_t)b[i]) || !a[i]) return 0;
    return !a[i];
}
static int matches(const char *pattern, const char *s, size_t n)
{
    for (; *pattern; pattern++) {
        if (*pattern == '*') {
            for (size_t i = 0; i <= n; i++) if (matches(pattern + 1, s + i, n - i)) return 1;
            return 0;
        }
        if (!n || (*pattern != '?' && lower((uint8_t)*pattern) != lower((uint8_t)*s))) return 0;
        s++; n--;
    }
    return !n;
}
/* No "..", drive, or absolute path may lead out of dest. */
static int safe_name(char *name)
{
    for (char *p = name; *p; p++) { if (*p == '\\') *p = '/'; if (*p == ':') return 0; }
    for (const char *p = name; ; ) {
        size_t n = strcspn(p, "/");
        if ((n == 0 && p[n]) || (n == 1 && p[0] == '.') || (n == 2 && p[0] == '.' && p[1] == '.')) return 0;
        if (!p[n]) return *name != 0;
        p += n + 1;
        if (!*p) return 1;          /* a folder's entry */
    }
}
static int excluded(const x2_unpack_options *o, const char *rel)
{
    for (const char *p = rel; *p; ) {
        size_t n = strcspn(p, "/");
        for (unsigned i = 0; i < o->exclude_count; i++) if (matches(o->exclude[i], p, n)) return 1;
        p += n + (p[n] == '/');
    }
    return 0;
}
/* Length of the leading folders above the data, or -1 when nothing of it is in the archive. */
static long data_level(const entry *e, uint64_t count, const x2_unpack_options *o)
{
    long best = -1;
    for (uint64_t i = 0; i < count; i++) {
        if (e[i].skip) continue;
        for (const char *p = e[i].name; *p && (best < 0 || p - e[i].name < best); ) {
            size_t n = strcspn(p, "/");
            int hit = o->program && !p[n] && same(o->program, p, n);
            for (unsigned k = 0; !hit && k < o->name_count; k++) hit = same(o->names[k], p, n);
            if (hit) { best = (long)(p - e[i].name); break; }
            p += n + (p[n] == '/');
        }
    }
    return best < 0 && !o->name_count && !o->program ? 0 : best;
}

/* ---- archive ---- */

static int read_at(FILE *f, uint64_t at, void *p, size_t n) { return !fseeko(f, (int64_t)at, SEEK_SET) && fread(p, 1, n, f) == n; }

static int read_directory(FILE *f, entry **list, uint64_t *count, const x2_unpack_options *o)
{
    if (fseeko(f, 0, SEEK_END)) return X2_UNPACK_READ;
    uint64_t length = (uint64_t)ftello(f), tail = length < 65557 ? length : 65557;
    uint8_t *end = malloc((size_t)tail + 1), *dir = NULL, *p = NULL;
    if (!end || !read_at(f, length - tail, end, (size_t)tail)) { free(end); return X2_UNPACK_READ; }
    if (tail >= 22) for (uint8_t *q = end + tail - 22; ; q--) {
        if (le32(q) == 0x06054b50 && q + 22 + le16(q + 20) <= end + tail) { p = q; break; }
        if (q == end) break;
    }
    if (!p) { free(end); return X2_UNPACK_INCOMPLETE; }
    uint64_t n = le16(p + 10), size = le32(p + 12), at = le32(p + 16), place = length - tail + (uint64_t)(p - end);
    unsigned disk = le16(p + 4);
    free(end);
    uint8_t z[56];
    if ((n == 0xFFFF || size == 0xFFFFFFFFu || at == 0xFFFFFFFFu) && place >= 20 && read_at(f, place - 20, z, 20) && le32(z) == 0x07064b50) {
        if (!read_at(f, le64(z + 8), z, 56) || le32(z) != 0x06064b50) return X2_UNPACK_DAMAGED;
        n = le64(z + 32); size = le64(z + 40); at = le64(z + 48); disk = le32(z + 16);
    }
    if (disk) return X2_UNPACK_INCOMPLETE;              /* one part of several */
    if (at > length || size > length - at || size > 1u << 30 || n > size / 46) return X2_UNPACK_DAMAGED;
    int error = X2_UNPACK_OK;
    dir = malloc((size_t)size + 1);
    entry *e = calloc((size_t)n + 1, sizeof *e);
    if (!dir || !e || !read_at(f, at, dir, (size_t)size)) error = X2_UNPACK_READ;
    const uint8_t *q = dir, *stop = dir ? dir + size : NULL;
    *list = e;
    for (uint64_t i = 0; i < n && !error; i++) {
        if (stop - q < 46 || le32(q) != 0x02014b50) { error = X2_UNPACK_DAMAGED; break; }
        unsigned name = le16(q + 28), extra = le16(q + 30), comment = le16(q + 32);
        if ((size_t)(stop - q) < 46u + name + extra + comment) { error = X2_UNPACK_DAMAGED; break; }
        entry *t = &e[i];
        *count = i + 1;
        t->flags = le16(q + 8); t->method = le16(q + 10); t->crc = le32(q + 16);
        t->packed = le32(q + 20); t->size = le32(q + 24); t->offset = le32(q + 42);
        uint32_t mode = le32(q + 38) >> 16;
        const uint8_t *text = q + 46, *x = text + name, *xend = x + extra;
        while (xend - x >= 4) {
            unsigned id = le16(x), len = le16(x + 2);
            const uint8_t *v = x + 4, *vend = v + len;
            if (vend > xend) break;
            if (id == 1) {
                uint64_t *wide[3] = { &t->size, &t->packed, &t->offset };
                for (int k = 0; k < 3; k++) if (*wide[k] == 0xFFFFFFFFu && vend - v >= 8) { *wide[k] = le64(v); v += 8; }
            }
            x = vend;
        }
        if (is_utf8(text, name) || !o->decode) {
            t->name = malloc(name + 1u);
            if (t->name) { memcpy(t->name, text, name); t->name[name] = 0; }
        } else t->name = o->decode((const char *)text, name);
        if (!t->name || memchr(text, 0, name)) error = X2_UNPACK_DAMAGED;
        else t->skip = !safe_name(t->name) || t->name[strlen(t->name) - 1] == '/' || (mode & 0170000) == 0120000;     /* folders come with their files; no links */
        q = text + name + extra + comment;
    }
    free(dir);
    return error;
}

static int make_folders(char *path, size_t from)
{
    for (char *p = path + from; (p = strchr(p, '/')); p++) {
        *p = 0;
        int bad = mkdir(path, 0755) && errno != EEXIST;
        *p = '/';
        if (bad) return errno == ENOSPC ? X2_UNPACK_SPACE : X2_UNPACK_WRITE;
    }
    return X2_UNPACK_OK;
}

static int extract(stream *s, const entry *e, const char *path, const char *part)
{
    uint8_t h[30];
    if (!read_at(s->in, e->offset, h, 30)) return X2_UNPACK_DAMAGED;
    if (le32(h) != 0x04034b50 || fseeko(s->in, (int64_t)(e->offset + 30 + le16(h + 26) + le16(h + 28)), SEEK_SET)) return X2_UNPACK_DAMAGED;
    s->left = e->packed; s->size = e->size;
    s->at = s->have = 0; s->bits = 0; s->nbits = 0; s->made = s->flushed = 0; s->crc = 0; s->error = X2_UNPACK_OK;
    s->out = fopen(part, "wb");
    if (!s->out) return errno == ENOSPC ? X2_UNPACK_SPACE : X2_UNPACK_WRITE;
    if (e->method) inflate_blocks(s, e->method == 9);
    else while (!s->error && s->left) if (fill(s)) { s->made += s->have; emit(s, s->input, s->have); }
    if (fclose(s->out)) fail(s, errno == ENOSPC ? X2_UNPACK_SPACE : X2_UNPACK_WRITE);
    if (s->made != e->size || s->crc != e->crc) fail(s, X2_UNPACK_DAMAGED);
    if (!s->error) { remove(path); if (rename(part, path)) fail(s, X2_UNPACK_WRITE); }
    if (s->error) remove(part);
    return s->error;
}

int x2_unpack(const char *archive, const char *dest, const x2_unpack_options *o)
{
    FILE *f = fopen(archive, "rb");
    if (!f) return X2_UNPACK_READ;
    entry *list = NULL;
    uint64_t count = 0, done = 0, total = 0, rest = 0;
    int error = read_directory(f, &list, &count, o);
    long level = error ? 0 : data_level(list, count, o);
    if (!error && level < 0) error = X2_UNPACK_FOREIGN;
    char prefix[1024] = "";
    size_t base = strlen(dest), room = base + 32;
    if (!error && level > 0) for (uint64_t i = 0; i < count; i++) {      /* the folders themselves, from an entry that has the level */
        const x2_unpack_options one = *o;
        if (list[i].skip || data_level(&list[i], 1, &one) != level || level >= (long)sizeof prefix) continue;
        memcpy(prefix, list[i].name, (size_t)level); prefix[level] = 0;
        break;
    }
    for (uint64_t i = 0; i < count && !error; i++) {
        entry *e = &list[i];
        if (e->skip || strncmp(e->name, prefix, strlen(prefix)) || excluded(o, e->name + strlen(prefix))) { e->skip = 1; continue; }
        if (e->flags & 1) error = X2_UNPACK_ENCRYPTED;
        else if (e->method != 0 && e->method != 8 && e->method != 9) error = X2_UNPACK_METHOD;
        total += e->size;
        if (strlen(e->name) + base + 32 > room) room = strlen(e->name) + base + 32;
    }
    char *path = malloc(room), *part = malloc(room);
    stream s = { .in = f, .input = malloc(INPUT), .window = malloc(WINDOW), .o = o, .done = &done, .total = total };
    if (!error && (!path || !part || !s.input || !s.window)) error = X2_UNPACK_READ;
    for (uint64_t i = 0; i < count && !error; i++) {
        struct stat st;
        if (list[i].skip) continue;
        snprintf(path, room, "%s/%s", dest, list[i].name + strlen(prefix));
        if (!stat(path, &st) && (uint64_t)st.st_size == list[i].size) { done += list[i].size; list[i].skip = 1; }
        else rest += list[i].size;
    }
    if (!error && o->available && o->available(dest) < rest) error = X2_UNPACK_SPACE;
    if (!error && o->progress) o->progress(o->context, done, total);
    if (!error) snprintf(part, room, "%s/.x2_unpack", dest);
    for (uint64_t i = 0; i < count && !error; i++) {
        if (list[i].skip) continue;
        snprintf(path, room, "%s/%s", dest, list[i].name + strlen(prefix));
        error = make_folders(path, base + 1);
        if (!error) error = extract(&s, &list[i], path, part);
    }
    for (uint64_t i = 0; i < count; i++) free(list[i].name);
    free(list); free(path); free(part); free(s.input); free(s.window);
    fclose(f);
    return error;
}
