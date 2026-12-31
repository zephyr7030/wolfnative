#pragma once
#ifdef _WIN32
/* x64 Windows: 16 registers of 16 bytes */
typedef struct __declspec(align(16)) { unsigned long long part[2]; } _JBTYPE;
typedef _JBTYPE jmp_buf[16];
int _setjmp(jmp_buf) __attribute__((returns_twice));
#define setjmp _setjmp
#else
/* arm64 Darwin: (14 + 8 + 2) * 2 ints */
typedef int jmp_buf[48];
int setjmp(jmp_buf) __attribute__((returns_twice));
int _setjmp(jmp_buf) __attribute__((returns_twice));
_Noreturn void _longjmp(jmp_buf, int);
#endif
_Noreturn void longjmp(jmp_buf, int);
