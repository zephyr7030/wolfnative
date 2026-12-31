# 2026-11-22: the lifter's localize pass missed the new `xmm_hi[]`, silently losing 256-bit writes

## Symptom

No crash, no TODO and no compile error: writes to `xmm_hi[k]` landed only in the function's local `CPU _l` copy, and `X2_LIN`/`X2_SYNC`/`X2_RET` synchronize only the scalar fields and (optionally) `xmm[]` of that copy. So the upper half of a ymm register that crossed a call or a return was whatever the previous function left there, and 256-bit floating-point code got random wrong values at the 128-bit boundary.

Such an error shows up as picture or physics values slowly drifting rather than a crash on the spot, the hardest kind to locate.

## Cause (code reading + unit test)

`localize()` in `tools/lift64.py` rewrites each function body to

```c
CPU _l, *const c = &_l;
X2_LIN;                 /* load from gc the fields this function reads */
...
((gc->rax = _l.rax, ...), dispatch(gc, ...), X2_LIN);
```

For functions **without** "local SSE" it changes the vector registers back to the caller's record with a regular expression:

```python
body = re.sub(r"(?<!\w)c->xmm\[", "gc->xmm[", body)
```

The new field for the upper ymm halves is `xmm_hi[]`, which that expression does not match (`c->xmm_hi[` has `_hi` before the `[`), so `c->xmm_hi[k]` stayed in the local copy. `_stores()` picks only fields in `fields` to write back; `xmm_hi` is in `FIELDS`, but the function took the "no local SSE" branch, which uses `LOCAL_FIELDS` (all `xmm*` left out).

## Fix

One more rule in the same branch of `tools/lift64.py`:

```python
body = re.sub(r"(?<!\w)c->xmm_hi\[", "gc->xmm_hi[", body)
```

## Verification (measured)

Called `localize()` directly on a function body containing `c->xmm_hi[0]` and checked both branches:

- with `X2_SYNC` (vectors stay in `gc`): the output has `gc->xmm_hi[0].f32[0] = ...`, correctly in the caller's record;
- a pure leaf function (local SSE on): the lists of `X2_LIN` and `X2_RET` hold `_l.xmm_hi[0] = gc->xmm_hi[0]` and `gc->xmm_hi[0] = _l.xmm_hi[0]`, a complete round trip.

## Conclusion (for whoever comes next)

Every new vector-like field of `CPU` needs three places checked together: `FIELDS` in `tools/lift64.py`, the `X2_BITS`-style masks, and the `c->xmm` rewrite rule in `localize()`. Missing the third gives no error at all.

Found in: Unity game A (profile not published) (2026-11-22, while modeling AVX-256).
