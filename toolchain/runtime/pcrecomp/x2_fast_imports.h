/* Windows functions that games call tens of thousands of times a frame: the
 * build (tools/call_targets.py) lets a call through the import table go straight
 * to x2_import_<name>.  Same contract as x2_call (x2_call.h); each compares the
 * target with the import it stands for and leaves any other to x2_call. */
#ifndef X2_FAST_IMPORTS_H
#define X2_FAST_IMPORTS_H

#include "x2_call.h"

#define X2_FAST_IMPORT(name) \
    uint64_t x2_import_##name(CPU *c, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9, uint64_t target)

X2_FAST_IMPORT(EnterCriticalSection);
X2_FAST_IMPORT(LeaveCriticalSection);
X2_FAST_IMPORT(TlsGetValue);

/* 1 if target is an import bound to hle and no diagnostic wants to see the call. */
int x2_rt_import_direct(uint64_t target, void (*hle)(CPU *));

#endif
