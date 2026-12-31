/* Force-included when the Windows host is compiled without a program (tools/host_native.py): what a program's generated
 * code provides is then in a DLL that host/console/x2_shell.c loads, and these names stand for pointers into it. */
#pragma once
#define recomp_dispatch_table (*x2_shell_dispatch_table)
#define recomp_dispatch_count (*x2_shell_dispatch_count)
#define recomp_imports        (*x2_shell_imports)
#define x2_guest_image        (*x2_shell_guest_image)
#define x2_guest_image_len    (*x2_shell_guest_image_len)
#define x2_game               (*x2_shell_game)
