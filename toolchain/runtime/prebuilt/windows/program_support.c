/* What the compiler expects from its own library in a program's DLL (tools/host_native.py): 128-bit division, and the marker
 * Microsoft's linker looks for in objects that use floating point. */
typedef unsigned __int128 u128;
typedef __int128 s128;
typedef unsigned long long u64;

int _fltused;

static u64 div_128_64(u64 high, u64 low, u64 d, u64 *rest)     /* high < d */
{
    u64 q;
    __asm__("divq %4" : "=a"(q), "=d"(*rest) : "a"(low), "d"(high), "r"(d) : "cc");
    return q;
}

static u128 divide(u128 a, u128 b, u128 *rest)
{
    u64 high = (u64)(a >> 64), low = (u64)a, r;
    if (!(u64)(b >> 64)) {
        u64 d = (u64)b, q_high = 0;
        if (high >= d) { q_high = high / d; high %= d; }       /* d == 0 faults here or below, as the operator would */
        u64 q_low = div_128_64(high, low, d, &r);
        *rest = r;
        return (u128)q_high << 64 | q_low;
    }
    u128 q = 0;
    if (a >= b) {
        int shift = __builtin_clzll((u64)(b >> 64)) - __builtin_clzll(high);
        for (b <<= shift; shift >= 0; shift--, b >>= 1) {
            q <<= 1;
            if (a >= b) { a -= b; q |= 1; }
        }
    }
    *rest = a;
    return q;
}

static u128 magnitude(s128 v) { return v < 0 ? -(u128)v : (u128)v; }

u128 __udivti3(u128 a, u128 b) { u128 r; return divide(a, b, &r); }
u128 __umodti3(u128 a, u128 b) { u128 r; divide(a, b, &r); return r; }
s128 __divti3(s128 a, s128 b) { u128 r, q = divide(magnitude(a), magnitude(b), &r); return (s128)((a < 0) != (b < 0) ? -q : q); }
s128 __modti3(s128 a, s128 b) { u128 r; divide(magnitude(a), magnitude(b), &r); return (s128)(a < 0 ? -r : r); }
