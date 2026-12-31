/* How lifted functions are called (tools/regcall.py).
 *
 * rsp and the four argument registers of the Win64 ABI travel in host
 * registers and rax is the return value; the CPU record holds the rest.  On
 * entry the record's rsp, rcx, rdx, r8 and r9 are out of date, and after the
 * return its rax and rsp are: the caller knows both (rsp is back at its value
 * before the call). */
#ifndef X2_CALL_H
#define X2_CALL_H

#include <stdint.h>

typedef uint64_t x2_guest_fn(CPU *c, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9);
#define X2_GUEST_FN(name) x2_guest_fn name

/* An indirect call or jump from lifted code: any guest address, including
 * imports and host functions.  The target comes last so that the other
 * arguments are already in place for the function it finds. */
uint64_t x2_call(CPU *c, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9, uint64_t target);

/* An indirect jump out of a function whose callers take rsp from the record:
 * afterwards the record holds it, whatever the target was. */
uint64_t x2_jump(CPU *c, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9, uint64_t target);

#endif /* X2_CALL_H */
