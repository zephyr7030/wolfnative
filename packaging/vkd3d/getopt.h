/* Minimal getopt_long for vkd3d-compiler: short and long options, "--opt value" and "--opt=value".
 * Options must come before the input file name. */
#pragma once
struct option { const char *name; int has_arg; int *flag; int val; };
enum { no_argument, required_argument, optional_argument };
extern char *optarg;
extern int optind;
int getopt_long(int argc, char *const *argv, const char *shorts, const struct option *longs, int *index);
