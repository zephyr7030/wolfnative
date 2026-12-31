#pragma once
#define INFINITY __builtin_inff()
#define NAN __builtin_nanf("")
#define HUGE_VAL __builtin_huge_val()
#define isnan(x) __builtin_isnan(x)
#define isinf(x) __builtin_isinf(x)
#define isfinite(x) __builtin_isfinite(x)
#define signbit(x) __builtin_signbit(x)
#define X2_MATH1(name) double name(double); float name##f(float);
X2_MATH1(sqrt) X2_MATH1(floor) X2_MATH1(ceil) X2_MATH1(trunc) X2_MATH1(rint) X2_MATH1(nearbyint) X2_MATH1(round)
X2_MATH1(fabs) X2_MATH1(sin) X2_MATH1(cos) X2_MATH1(tan) X2_MATH1(atan) X2_MATH1(log2) X2_MATH1(exp2)
#undef X2_MATH1
#define X2_MATH2(name) double name(double, double); float name##f(float, float);
X2_MATH2(fmod) X2_MATH2(atan2) X2_MATH2(pow) X2_MATH2(remainder)
#undef X2_MATH2
double fma(double, double, double);
float fmaf(float, float, float);
double ldexp(double, int);
