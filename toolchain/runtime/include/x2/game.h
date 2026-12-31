/* What the prebuilt runtime (X2_PREBUILT, tools/ios_native.py) needs to know about one program.  In a build from source
 * the same facts are macros and the generated recomp_dispatch.h; here a table written per program carries them, so the
 * runtime can be compiled once, without the program. */
#ifndef X2_GAME_H
#define X2_GAME_H

#include "x2_pcrecomp.h"

typedef struct {
    const char *module;                       /* guest main module name (X2_GUEST_MODULE) */
    uint32_t import_count;                    /* entries of recomp_imports (HLE_COUNT) */
    uint32_t permissive;                      /* X2_PERMISSIVE_DEFAULT */
    uint32_t extra_count;                     /* X2_EXTRA_MODULES */
    const x2_aot_module *const *extra;
} x2_game_info;

extern const x2_game_info x2_game;

#endif
