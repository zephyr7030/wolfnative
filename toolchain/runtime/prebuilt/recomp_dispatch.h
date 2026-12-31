/* Stands in for the generated recomp_dispatch.h when the runtime is compiled without a program (X2_PREBUILT).
 * Types and constants are those of the generated header (generate64.py, regcall.py); the table of each program checks them (tools/ios_native.py). */
#pragma once
#include "cpu64.h"
#include "x2_call.h"

typedef struct { uint64_t va; x2_guest_fn *fn; } recomp_entry_t;
extern const recomp_entry_t recomp_dispatch_table[];
extern const uint32_t recomp_dispatch_count;

#define HLE_BASE   0xE5E30000ull
#define HLE_STRIDE 8
#define HLE_COUNT  (x2_game.import_count)
#define HLE_SENTINEL(i) (HLE_BASE + (uint64_t)(i) * HLE_STRIDE)

typedef struct { uint64_t slot; const char *dll; const char *name; } hle_import_t;
extern const hle_import_t recomp_imports[];

#include "x2/game.h"
