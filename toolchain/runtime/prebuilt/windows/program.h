/* Force-included when a program's generated code is compiled into a DLL for that host.  Variables of the host are reached
 * through the import table; written as the import table's own symbol, the declarations in the shared headers need no change. */
#pragma once
#define x2_rt_watch_addr   (*__imp_x2_rt_watch_addr)
#define g_image_delta      (*__imp_g_image_delta)
#define x2_unresolved_hook (*__imp_x2_unresolved_hook)
