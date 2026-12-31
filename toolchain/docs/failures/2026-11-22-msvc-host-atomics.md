# 2026-11-22: the Windows host build broken by Clang-only atomic builtins

## Observation

Rebuilding the host by the README's `host-windows` procedure (`py profiles/<name>/build.py host`): after the module objects (about 210,000 lifted functions) had compiled, the host sources failed to compile before linking:

```text
<repo>\graphics\d3d11.c(2091): error C2065: "__ATOMIC_ACQUIRE": undeclared identifier
<repo>\graphics\d3d11.c(2100): error C2065: "__ATOMIC_RELEASE": undeclared identifier
<repo>\graphics\d3d11.c(2107): error C2065: "__ATOMIC_RELAXED": undeclared identifier
<repo>\graphics\d3d11.c(2142): error C2065: "__ATOMIC_RELAXED": undeclared identifier
<repo>\graphics\d3d11.c(2148): error C2065: "__ATOMIC_RELAXED": undeclared identifier
<repo>\graphics\d3d11.c(2173): error C2065: "__ATOMIC_RELAXED": undeclared identifier
<repo>\graphics\d3d11.c(2654): error C2065: "__ATOMIC_ACQUIRE": undeclared identifier
failed: cl exit code 2
```

## Cause (measured, static check)

Nine files in `graphics/`, `os/win64/` and `runtime/pcrecomp/` use GCC/Clang's `__atomic_*` builtins and `__ATOMIC_*` constants directly (`d3d11.c` 11 places, `x2_com.c` 13, `files.c` 9, `x2_pcrecomp.c` 9, `kernel32.c` 6, `x2_perf.c` 4, `kernel32_base.c` 2, `teb.c` 1, `x2_memory.h` 16). `x2_memory.h` has a separate branch for `_MSC_VER && !__clang__`; the others do not, and MSVC's `cl` does not know these names.

The Windows host is the project's only "native oracle" (README, `docs/architecture.md`). With this path broken, `build/game-a/host.exe` stayed at the old build of 2026-11-16 (see the repository state in the handoff). The same code is fine under WSL/Clang, so the iOS side never showed the problem.

## What was done (2026-11-22, same day; to be verified)

Direction 1 in its **smallest form**: `host_build` in `tools/x2build.py` compiles only the **runtime sources** (`os/win64`, `graphics`, `audio`, `runtime`, `host/console`) with `clang-cl`; generated code still uses `cl` (`/Od` + `/MP8` in parallel, and `x2_memory.h` has an MSVC branch), and `cl` still calls `link.exe` at the end. Both sides share the MSVC ABI and CRT, so their COFF objects can be linked together.

Basis: `host-windows` in `CMakePresets.json` already names `clang-cl` as the host compiler, and the `#if defined(_MSC_VER) && !defined(__clang__)` branch in `x2_memory.h` shows that "clang on Windows" is a supported combination. A trial compile of `graphics/d3d11.c` with clang-cl passed (only 20 warnings).

If the mixed link causes trouble, fall back to clang-cl for everything (the 601 units of generated code then compile serially and take longer).

## Candidate directions before the fix (kept for reference)

1. **Switch the host compiler to clang-cl**: `host-windows` in `CMakePresets.json` already says `clang-cl` (LLVM 22.1.8 here), but `host_build`/`host_module_objects` in `tools/x2build.py` hard-code `cl`. The change is in `x2build.py` (compiler name, `/Fo` directory, `/MP`); clang-cl accepts the `__declspec` and `/Od` semantics of the generated code. Risk: the host exe's ABI and debug information change, so the usable scripts in `tests/abi` must be rerun.
2. **Add an atomics compatibility header**: a new `runtime/include/x2_atomic.h` implementing `__atomic_load_n`/`store_n`/`exchange_n`/`fetch_add`/`fetch_sub`/`add_fetch`/`sub_fetch`/`compare_exchange_n`/`thread_fence` with `_Interlocked*` when `_MSC_VER && !__clang__` and leaving `__atomic_*` otherwise, included by the nine files. MSVC's `_Generic` support is limited, so the type dispatch of `compare_exchange_n` and of pointers of different widths must be spelled out in the header; a larger change than direction 1.

## Evidence

- Command: `py profiles/<name>/build.py host` (log `build/<name>/host_build.log`)
- All module objects had compiled (`build/<name>/modules/*/obj-module/*.obj` exist); only the host source stage failed.
