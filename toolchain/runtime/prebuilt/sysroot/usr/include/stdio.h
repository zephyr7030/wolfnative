#pragma once
#include <stddef.h>
#ifdef _WIN32
typedef struct _iobuf FILE;
FILE *__acrt_iob_func(unsigned);
#define stdout __acrt_iob_func(1)
#define stderr __acrt_iob_func(2)
/* host/console/x2_shell.c: inline in Microsoft's headers */
#define fprintf x2_shell_fprintf
#define printf x2_shell_printf
#else
typedef struct __sFILE FILE;
extern FILE *__stdoutp, *__stderrp;
#define stdout __stdoutp
#define stderr __stderrp
#endif
int fprintf(FILE *restrict, const char *restrict, ...) __attribute__((format(printf, 2, 3)));
int printf(const char *restrict, ...) __attribute__((format(printf, 1, 2)));
