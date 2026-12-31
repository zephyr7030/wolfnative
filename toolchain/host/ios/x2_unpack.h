#ifndef X2_UNPACK_H
#define X2_UNPACK_H

#include <stdint.h>

/* Extracts a zip of a program's data: stored, deflate and deflate64 (what Windows makes of large files), zip64, UTF-8 names.
 * The archive may hold the data itself or a folder with it: the level where the program's file or one of `names` lies becomes
 * dest.  Every file is checked (CRC) and gets its name only when complete; one that is there with the right size is kept, so an
 * interrupted run can be started again. */
enum {
    X2_UNPACK_OK, X2_UNPACK_INCOMPLETE, X2_UNPACK_DAMAGED, X2_UNPACK_ENCRYPTED, X2_UNPACK_METHOD, X2_UNPACK_FOREIGN,
    X2_UNPACK_SPACE, X2_UNPACK_WRITE, X2_UNPACK_READ
};
typedef struct {
    const char *program;            /* the program's file name, or NULL */
    const char *const *names;       /* what lies at the top level of the data */
    unsigned name_count;
    const char *const *exclude;     /* names of files and folders to leave out at any level, with * and ? */
    unsigned exclude_count;
    char *(*decode)(const char *bytes, uint32_t n);         /* a name that is not UTF-8 -> malloc'ed UTF-8, or NULL */
    uint64_t (*available)(const char *dest);                /* bytes free, or NULL */
    void (*progress)(void *context, uint64_t done, uint64_t total);
    void *context;
} x2_unpack_options;

int x2_unpack(const char *archive, const char *dest, const x2_unpack_options *options);

#endif
