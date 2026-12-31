/* Windows console host without a program (tools/host_native.py).  Usage: x2host.exe <program.dll> <host-workdir> <guest-module-path> [guest-args...]
 * The DLL holds one program's generated code and imports the runtime from this exe. */
#include "recomp_dispatch.h"

#include <stdarg.h>
#include <stdio.h>
#include <windows.h>

const recomp_entry_t recomp_dispatch_table[];
const uint32_t recomp_dispatch_count;
const hle_import_t recomp_imports[];
const unsigned char x2_guest_image[];
const size_t x2_guest_image_len;
const x2_game_info x2_game;

/* fprintf and printf of the C headers are inline and cannot be exported; runtime/prebuilt/sysroot maps generated code to these. */
int x2_shell_fprintf(FILE *f, const char *format, ...)
{
    va_list ap; va_start(ap, format);
    int n = vfprintf(f, format, ap);
    va_end(ap); return n;
}
int x2_shell_printf(const char *format, ...)
{
    va_list ap; va_start(ap, format);
    int n = vprintf(format, ap);
    va_end(ap); return n;
}

static const void *symbol(HMODULE program, const char *name)
{
    const void *p = (const void *)GetProcAddress(program, name);
    if (!p) { fprintf(stderr, "x2: the program lacks %s\n", name); exit(125); }
    return p;
}

int x2_console_main(int argc, char **argv);

int main(int argc, char **argv)
{
    if (argc < 4) { fprintf(stderr, "usage: %s <program.dll> <host-workdir> <guest-module-path> [guest-args...]\n", argv[0]); return 125; }
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    HMODULE program = LoadLibraryExA(argv[1], NULL, LOAD_WITH_ALTERED_SEARCH_PATH);
    if (!program) { fprintf(stderr, "x2: cannot load %s (error %lu)\n", argv[1], GetLastError()); return 125; }
    x2_shell_dispatch_table = symbol(program, "recomp_dispatch_table");
    x2_shell_dispatch_count = symbol(program, "recomp_dispatch_count");
    x2_shell_imports = symbol(program, "recomp_imports");
    x2_shell_guest_image = symbol(program, "x2_guest_image");
    x2_shell_guest_image_len = symbol(program, "x2_guest_image_len");
    x2_shell_game = symbol(program, "x2_game");
    return x2_console_main(argc - 1, argv + 1);
}
