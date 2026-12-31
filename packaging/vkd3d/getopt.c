#include "getopt.h"
#include <stdio.h>
#include <string.h>

char *optarg;
int optind = 1;
static int g_pos;   /* position inside a group of short options */

static int need_value(int argc, char *const *argv, const char *name)
{
    if (optind < argc) { optarg = argv[optind++]; return 1; }
    fprintf(stderr, "option '%s' needs a value\n", name);
    return 0;
}

int getopt_long(int argc, char *const *argv, const char *shorts, const struct option *longs, int *index)
{
    optarg = NULL;
    if (!g_pos) {
        if (optind >= argc || argv[optind][0] != '-' || !argv[optind][1]) return -1;
        if (!strcmp(argv[optind], "--")) { optind++; return -1; }
        if (argv[optind][1] == '-') {
            const char *arg = argv[optind++], *name = arg + 2, *eq = strchr(name, '=');
            size_t n = eq ? (size_t)(eq - name) : strlen(name);
            for (int i = 0; longs[i].name; i++) {
                if (strlen(longs[i].name) != n || strncmp(longs[i].name, name, n)) continue;
                if (index) *index = i;
                if (eq) {
                    if (longs[i].has_arg == no_argument) { fprintf(stderr, "option '%s' takes no value\n", arg); return '?'; }
                    optarg = (char *)eq + 1;
                } else if (longs[i].has_arg == required_argument && !need_value(argc, argv, arg)) return '?';
                if (longs[i].flag) { *longs[i].flag = longs[i].val; return 0; }
                return longs[i].val;
            }
            fprintf(stderr, "unknown option '%s'\n", arg);
            return '?';
        }
        g_pos = 1;
    }
    const char *arg = argv[optind];
    int c = (unsigned char)arg[g_pos++];
    const char *spec = c == ':' ? NULL : strchr(shorts, c);
    int last = !arg[g_pos];
    if (!spec) {
        fprintf(stderr, "unknown option '-%c'\n", c);
        if (last) { optind++; g_pos = 0; }
        return '?';
    }
    if (spec[1] == ':') {
        optind++;
        if (!last) optarg = (char *)arg + g_pos;
        g_pos = 0;
        char name[3] = { '-', (char)c, 0 };
        if (last && !need_value(argc, argv, name)) return '?';
    } else if (last) { optind++; g_pos = 0; }
    return c;
}
