# Minimal C headers for generated code

Generated C needs a handful of C library functions and nothing from UIKit or Metal. These headers declare exactly those,
written here from the C standard and the arm64 Darwin ABI, so that a program can be compiled and linked against the
prebuilt runtime without an iPhoneOS SDK. `tools/ios_native.py` checks them against a real SDK when it builds the runtime
(the same unit must give the same object with both).
