/* The few POSIX names vkd3d uses, on the Windows C runtime. */
#pragma once
#include <io.h>
#include <process.h>
#include <string.h>
#include <stddef.h>
#ifndef _SSIZE_T_DEFINED
#define _SSIZE_T_DEFINED
typedef ptrdiff_t ssize_t;
#endif
#define strcasecmp _stricmp
#define strncasecmp _strnicmp
