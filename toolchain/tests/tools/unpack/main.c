/* x2_unpack <archive> <dest> <program> <names, comma separated> <excluded, comma separated>; see run.py */
#include "../../../host/ios/x2_unpack.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint64_t g_done, g_total;
static void progress(void *c, uint64_t done, uint64_t total) { (void)c; g_done = done; g_total = total; }
static unsigned split(char *text, const char **out)
{
    unsigned n = 0;
    for (char *p = strtok(text, ","); p && n < 32; p = strtok(NULL, ",")) out[n++] = p;
    return n;
}
int main(int argc, char **argv)
{
    const char *names[32], *exclude[32];
    if (argc != 6) return 99;
    x2_unpack_options o = { .program = *argv[3] ? argv[3] : NULL, .names = names, .exclude = exclude, .progress = progress };
    o.name_count = split(argv[4], names);
    o.exclude_count = split(argv[5], exclude);
    int r = x2_unpack(argv[1], argv[2], &o);
    if (!r && g_done != g_total) return 98;
    return r;
}
