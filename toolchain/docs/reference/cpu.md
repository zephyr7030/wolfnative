# CPU / lifter

### The pcrecomp 64-bit lifter lacks `bswap`, `popcnt`, `sqrtpd`, and handles packed compares as scalar

- Symptom: generated code contains `RECOMP_TODO(..., "bswap ecx")`, `"popcnt ..."`, `"sse sqrtpd ..."`; difftest64 reports `cmpleps` correct only in the lowest lane
- Cause: `lift64_cpu.py` has no handling for these three instructions; packed compares reuse the 32-bit `SSE_CMP_RE`, a pattern matching `ss|sd|ps|pd` alike, with the scalar branch first (measured)
- Fix: `upstream/patches/pcrecomp/0001-x2ios-portable-runtime-and-missing-insns.patch`, applied by `python tools/upstream_sync.py pcrecomp`
- Found in: game-a (difftest64), the M1 test program (`tests/m1`)

### Generated code needs the image loaded at its preferred base (delta = 0)

- Symptom: with the image loaded elsewhere, jump tables fall into `default: dispatch_jmp`, or `x2: no executable target`
- Cause: in generated code, direct calls pass link-time addresses to `dispatch`, indirect calls pass run-time addresses, and jump table `case`s compare link-time addresses too (measured, reading generated code)
- Fix: worked around for now. `x2_rt_load` accepts only a mapping at ImageBase; whether the area near 0x140000000 is always free on iOS has to be confirmed on the device. The real fix is for the generator to use `GVA()` for both direct targets and jump tables; not done
- Found in: the M1 test program (`tests/m1`)

### Hosts without a gs segment or cpuid

- Symptom: the non-MSVC branch of `cpu64.h` reads gs with x86 inline assembly, which does not compile on arm64; under non-MSVC compilers cpuid returns 0 for everything
- Cause: upstream only considered x86 hosts (measured)
- Fix: the same patch turns gs reads and writes into accesses to the per-thread TEB memory `x2_guest_teb()` returns, and cpuid into a call to `x2_cpuid()`, both implemented in `os/win64/teb.c`. Host builds with `X2_PORTABLE_SEG` take this path too, so the host tests the same code as iOS
- Found in: the M1 test program (`tests/m1`)

### `lock inc/add/or/...` translated as non-atomic read-modify-write

- Symptom: counting from several threads with primitives like `_InterlockedIncrement` comes out short (4 threads x 20000 give only 20967)
- Cause: the lifter dropped the `lock` prefix, and only `xadd`, `cmpxchg` and `xchg` had atomic implementations (measured). The single-threaded difftest64 cannot catch it
- Fix: patch 0001. For an instruction with `lock`, the generated `wrN(A, f(rdN(A)))` becomes a CAS loop on A; a form that is not recognized is a lifting error, never a silent downgrade. cpu64.h adds the 8/16-bit CAS
- Found in: M1 second batch (`tests/m1`, guest b)

### The CRT runs into `RECOMP_TODO` (`pcmpistri`, `vmovdqu`...)

- Symptom: TODOs for SSE4.2/AVX instructions in static CRT functions like `strlen`/`memcpy`, aborting at run time
- Cause: the CRT chooses implementations by `cpuid` / `__isa_available`; reporting features the lifter does not implement leads into untranslated branches (measured: 307 such TODOs in xxhsum's CRT)
- Fix: `x2_cpuid` in `os/win64/teb.c` reports only SSE/SSE2/SSE3/POPCNT/CX16. Open up more as the lifter supports more instruction sets
- Found in: M2 (`tests/m2`, xxhsum)

### `pmuludq` missing, `pmulhuw` signed overflow

- Symptom: 296 `RECOMP_TODO("pmuludq ...")` in XXH3's SSE2 accumulation loop
- Fix: patch 0001. `pmuludq` multiplies the low dwords of each qword lane into a 64-bit result; `pmulhuw` multiplies as uint32 (0xFFFF² overflows int32, which is undefined in C)
- Found in: M2

### Leaf functions whose address is taken only by `lea r,[rip+function]` are not in the function catalog

- Symptom: `x2: no executable target 0x1404a96d0 (rip 0x140454980)`, the target being a short thunk without `.pdata` (`movsxd rcx,edx; jmp ...`).
- Cause: the function's address is written into a callback table only through `lea rcx,[rip+X]; mov [rax+8],rcx`, then called indirectly. Upstream's recursive descent follows only call/jmp and relocated pointers, and does not take code targets of RIP-relative `lea` as function entries. Measured: searching the whole Game B image for the address, its only reference is the `lea` at `0x1404a95d6`.
- Fix: `walk` in `tools/catalog64.py` adds as "address-taken code targets" the targets of RIP-relative `lea` that point into an executable section, lie outside the current function's bytes, are not unwind chunks and do not look like strings, recording the source in the catalog JSON's `address_taken`. Measured: 642 such targets in Game B's main module, passing the stopping point above.
- Found in: Game B.

### MSVC hoists a switch's `lea rB,[__ImageBase]` out of the loop, and the jump table is not recovered

- Symptom: `x2: no executable target 0x140481080 (rip 0x140480f79)`, with `r9 = 0x140000000` (the image base) at the crash and `rcx` equal to the target: the typical `mov ecx,[r9+rax*4+table]; add rcx,r9; jmp rcx`.
- Cause: upstream's `jump_table` looks for the ImageBase `lea` only in the 16 instructions before the jump; here `lea r9` sits near the start of the function (dozens of instructions away), the table is not recognized, the function's size stops before the first case, and the other cases become missing entries. Measured: the catalog size of function `0x140480df0` changes from 0x18b to 0x340.
- Fix: `tools/catalog64.py` overrides `jump_table`: when upstream fails, find the base register the table read uses and, in earlier instructions, the last one writing it; if that is the ImageBase `lea` with no other write within the window before the jump, put it into upstream's analysis window and compute again (upstream computes targets from each instruction's own address, so the result does not depend on the window position). Measured on Game B: stray switch blocks 57->50, lifted function entries 16727->16595, static TODOs 1463->1387.
- Found in: Game B.

### The x87 control word (`fnstcw`/`fldcw`/`fnclex`) and `cvtpd2dq` run into `RECOMP_TODO`

- Symptom: `x2 crash: abort()`, with the guest rip at `fnstcw word ptr [rcx+5Ch]` in MSVC's `setjmp`; later it stops in the math library at `RECOMP_TODO(..., "cvtpd2dq xmm4, xmm7")`.
- Cause: upstream's 64-bit lifter does not handle x87 instructions (Win64 floating point uses XMM), but the CRT's `setjmp`/`longjmp` still save/restore the x87 control word; `cvtpd2dq` is an SSE2 instruction, and upstream has only the `cvtps2dq` family.
- Fix: the Lifter subclass in `tools/lift64.py`: `fnstcw`/`fldcw` read and write the runtime's per-thread control word `x2_fpu_cw()` (initial value 0x027F, as on Win64; x87 arithmetic is not lifted, so this is faithful bookkeeping only, like upstream's handling of MXCSR); `fnclex` is a no-op (the x87 status word is not modelled); `cvtpd2dq`/`cvttpd2dq` use upstream's `sse_cvtt_i32` (out of range gives 0x80000000) plus round-to-nearest, with the high 64 bits cleared.
- Found in: Game B.

### Two extra modules with overlapping preferred image ranges

- Symptom: the ImageBase of both `bink2w64.dll` and `AnselSDK64.dll` is `0x180000000`, while generated code needs guest addresses equal to the preferred addresses (see delta = 0 above).
- Cause: DLLs sharing a default base is normal; Windows resolves it by relocating at load time, a step statically lifted code does not have.
- Fix: `place_modules` in `tools/x2build.py`: lays out ranges in the order of the profile's `aot_modules`; a module overlapping the main module or an earlier module and carrying a relocation table is moved as a whole at build time by its DIR64 relocations to the next free 256 MB boundary (`rebase_image`), and the rebased image becomes the input of catalog, lift and the embedded image, with the original file read only. An overlapping module without a relocation table is an error. Measured: Bink moved to `0x190000000` lifts 626 entries with 0 errors, and the run gets past Bink's initialization and thread creation.
- Found in: Game B.

### Guest images cannot be mapped at their preferred base on iPad

- Symptom: `x2: module load failed AnselSDK64.dll: cannot map at the preferred base` (preferred `0x180000000`); also, in 1 of 5 launches the main module reports `x2: load failed: cannot map at the preferred base` (preferred `0x140000000`; other launches succeed at the same address).
- Cause: (1) iOS arm64's dyld shared region starts at `0x180000000`; on the device libc's `strlen` is at `0x1a38588e0` (measured); the Windows host has no such limit, so it appears only on iPad. (2) The main module's occasional failure: the loader used the preferred address only as an `mmap` hint, and the range was sometimes taken already; who takes it was **not yet found** (inferred: the app's own image's random slide, or UIKit allocations during start-up).
- Fix: (1) `HOST_RESERVED` in `tools/x2build.py` treats 6 GB from `0x180000000` as reserved by the host (the length is inferred), and `place_modules` puts modules that must move at the lowest free 256 MB boundary above the laid-out ranges (Game B: Ansel `0x150000000`, Bink `0x160000000`), the same layout on every host. (2) Not yet fixed: on Apple, when mapping fails, `runtime/src/pe64.c` reports the occupying region with `vm_region_64` + `dladdr` (compiles; not run on the device). The expected fix once the occupant is known: reserve every guest range with PROT_NONE at the very start of the process (a constructor), and map inside the reservation at load time.
- Real fix (measured, 2026-11-17, Game A): on the larger new package every launch failed: `module load failed oo2core_6_win64.dll: cannot map at preferred base 0x145000000: region 0x1442d4000, 0x14aa14000) prot 1 (anonymous)`. This anonymous mapping sits right after the main image's end (main image at `0x140000000`, size `0x42d2000`), taken by a start-up allocation made after the main module loaded and before the extra modules did. `runtime/src/pe64.c` adds `x2_pe64_reserve`, which reserves the preferred range from the PE headers with `PROT_NONE`; `x2_pe64_map` maps with `MAP_FIXED` when it falls inside a reservation, and gives it back to the reservation on unload. `host/console/x2_run.c` reserves the main image and every extra module from a constructor at process start. After that the new package reached the level on the first launch.
- Still occasional (measured, 2026-11-20, Game A o24, `build/game-a/bench/o24-copy-a`): `x2: load failed` because the preferred base 0x140000000 cannot be mapped: region `[0x143d00000, 0x143d04000) prot 3` (anonymous) is taken, inside the main image's range, 16 KiB, read/write, 1 MiB aligned; `0x140000000` to `0x143d00000` is free, so it is not the host executable (409 MiB) itself. Host malloc addresses in the same process also fall in `0x12…` to `0x13…` (Steam interface objects in the log), so inferred: iOS's malloc puts small allocations at random into this range during startup, before the constructors. When the reservation in the constructor fails, the message is printed before stderr is redirected to `Documents/x2_stderr.txt`, so the log does not show it. About once in 30 starts (`p3-fast`, `t36pgo-a`, `t40-fz-a`, `t45-sc`, `o24-copy-a`).
- State: the root cause is not fixed (either the reservation must precede every allocation, or the generated code must run with delta ≠ 0; neither has a workable way yet). `tools/ipad_bench.py` checks `x2_stderr.txt` 20 seconds after the start and restarts up to 3 times on `load failed`, so a benchmark is no longer wasted by it.
- Found in: [Game B, Game A.

### CPU-side costs of generated code: direct calls, jump tables, exception landing points, a dispatch cache

- Symptom (measured, 2026-11-17, iPad M5, a Game A 1.6.0.0 level): at about 10 fps the GPU took only 23.7 ms per frame and the P50 frame time was 97 ms; the bottleneck was guest code.
- Cause (measured, reading generated code and single-function assembly):
  - Upstream generates `dispatch(c, 0xVA)` for every literal `call`/tail jump: writing the diagnostic ring, checking the HLE and host function ranges, walking the modules, then binary-searching a table of 360k entries. The direct call rewrite done on Game B on 2026-11-03 (`x2build.direct_calls`) was lost when the repository was recovered.
  - When a function has even one indirect `jmp` upstream cannot recognize, or uses a C++ frame handler, upstream labels every instruction and puts a `switch` dispatching by guest address at the end. Every instruction becomes a join point, and the compiler can hardly optimize anything (Game A: 30,622 functions). The unrecognized ones are mainly of two kinds: MSVC switches computing the target in a register (`lea rB,[__ImageBase]; mov ecx,[rB+rI*4+table]; add rcx,rB; jmp rcx`), and tail calls through vtables, function pointers and import slots (`jmp [rax+N]`, `jmp r9`).
  - Every function using a C++ frame handler (24,180) `malloc`s a landing record at entry and calls `setjmp` (Darwin's `setjmp` saves the signal mask, a trip into the kernel), then `free`s on return. Of these, only functions with try blocks (7,430) can become exception landing points: `eh64.c` lands only in the function that catches the exception, and functions doing only destructor cleanup are never chosen.
- Fix:
  - `tools/lift64.py` (adaptation layer; upstream unchanged): recognizes register-form switches (`reg_switch`, reading the table up to the bound when there is a `cmp/ja` bound). Indirect `jmp`s judged to leave the function become tail calls (`is_tail_jump`: a memory operand without index; or a register value that comes from a memory read without index, or is not written within the block), with generated code checking at run time and, if the target falls inside the function, calling `x2_bad_tail_jump` to report and stop. Neither kind of jump triggers full labelling any more. Exception landing points go only to functions with `nTryBlocks > 0` in their FuncInfo (`fh3_catching`); C SEH scopes and setjmp callers stay as they were. After lifting, `dispatch(c, 0xVA)` pointing at the entry of a lifted function is rewritten as `X2_DIRECT(L_VA, 0xVA)`, and function signatures become `CPU *X2_RESTRICT c` (macros in `runtime/pcrecomp/x2_lifted.h`).
  - `runtime/pcrecomp/x2_eh.h`/`x2_eh.c`: landing records live in the generated function's own stack frame, no longer allocated and freed; `_setjmp`/`_longjmp` (without saving the signal mask) are used instead, with `eh64.c`'s throw paired accordingly.
  - `runtime/pcrecomp/x2_pcrecomp.c`: a target cache in front of `dispatch` (2^18 buckets, each written once, at most 4 probes); an indirect call that hits calls directly. (Direct calls later changed to [passing registers](#passing-registers-between-generated-functions); the call probe `X2_PROBE` now sees only indirect calls; to see all, lift again with `X2_LIFT_DIRECT=0`.)
- Statistics (measured, Game A main module lift log): 780,661 direct calls; 1,358 register switches; 5,194 indirect tail calls; functions with local dispatch 30,622 -> 9,062; functions with landing points 24,180 -> 7,430. Lift takes 9 minutes, with zero errors.
- Measured (2026-11-17, iPad M5, `tools/ipad_bench.py --config profiles/game-a/bench.json`, same save, same place, last 40 s): together with [the compile option change](toolchain.md#ios-generated-function-and-data-compile-units-use-different-optimization-levels) and `-mcpu=apple-a15`, 10.25 -> 16.69 fps, P50 97.0 -> 59.3 ms, P95 112.6 -> 71.6 ms; guest entry to D3D11 device creation 5.8 -> 2.7 s. The contributions of the individual items were not measured separately.
- Found in: Game A level performance; direct calls first appeared in Game B performance.

### Memory order of ordinary guest accesses: per-access barriers, TSO and relaxed

- Background: `rd*`/`wr*` in `runtime/pcrecomp/x2_memory.h` used to add `dmb ishld` after every load and `dmb ish` before every store, keeping x86's load-load, store-store and load-store order. A barrier is also a full compiler barrier, so register values in the CPU structure had to be written back and reread around every guest memory access.
- Three models (the profile build's `--memory-model`, or `memory_model` in `profile.toml`):
  - `ordered`: the default, the original per-access barriers.
  - `tso`: naturally aligned loads use load-acquire and stores store-release. Under `-mcpu=apple-a15` they compile to `ldapr`/`stlr` (measured, reading `clang -S` output), where the original form was `ldr` followed by `dmb ishld`. RCpc's `ldapr` may pass an earlier `stlr` to a different address, exactly the "store then load" reordering x86 allows. Unaligned accesses fall back to the `ordered` form.
  - `relaxed`: C11 relaxed atomics, single `ldr`/`str`, which the hardware may reorder freely.
- What similar projects do (looked up 2026-12-24; all upstream's own statements, not reproduced here):
  - FEX's measurements (<https://fex-emu.com/Scourge-of-emulation/>): on Apple M1 the LRCPC loads are aliases of load-acquire and clearly slower than plain loads, and store-release is slower still; Apple's own translator uses a hardware TSO switch instead of these instructions, and an iOS app cannot turn it on. The real cost on M5 is in the next item.
  - Measured on M5 (2026-12-25, iPad17,1, o43, `cycles per access` printed at startup with `X2_THREAD_COUNTS=1`; independent accesses to 4 KiB already in the cache, i.e. throughput, measured once): performance core `ldr` 0.33, `ldapr` 1.06, `str` 0.50, `stlr` 1.04, `ldr q` 0.33, `str q` 0.50 cycles; background QoS (efficiency core) `ldr` 0.50, `ldapr` 0.53, `str` 1.01, `stlr` 1.00. So on a performance core ordered reads have about a third of the throughput of plain ones and ordered writes about half; a 16-byte SSE read split into two `ldapr` costs about 2.1 against 0.33 (calculated). On an efficiency core there is no difference. This is an upper bound, not the gain in a game: real code is also limited by dependencies, cache misses and other instructions.
  - FEX recommends keeping TSO on machines with LRCPC but not ordering vector accesses and memcpy; Recomp-Framework's `-DRT_RELAX_FP` makes floating-point and SSE accesses plain, assuming that programs synchronize with integer flags and locks (which stay acquire/release).
  - For us: in a sample of 12 of Game A's generated units (measured, by occurrences in the source) floating-point/SSE is about 23% of non-stack accesses, and since the 16-byte ones need two ordered accesses, about 33% by access count. This is much narrower than `relaxed` for everything (known to crash) but could still break ordering; it needs a switch for comparison and long runs. **Not done.**
- Stack accesses (independent of the model): operands based on `rsp` and `push`/`pop` are rewritten by `tools/lift64.py` as `srd*`/`swr*`/`spush64`/`spop64` (`runtime/pcrecomp/x2_lifted.h`), plain accesses without null checks. The reasoning: a thread's stack is accessed only by that thread, and handing a stack variable to another thread goes through a system synchronization object, which is itself a barrier. 2,194,755 rewrites in Game A's main module; before the rewrite, stack accesses made up about 48% of all accesses statically. `-DX2_STACK_ORDERED` restores plain `rd*`/`wr*` for comparison.
- Measured (2026-11-17, iPad M5, Game A, `build/game-a/bench/t3-relaxed*`): `relaxed` crashed on all three launches at 57-69 s (between the title and loading the save), with signals 11, 10 and 6 (the third an abort after the C++ exception `0xe06d7363`). The guest rips of the first two were `0x1401e8550` and `0x1401e9afe`, both call stacks passing through `0x1402f6...` and `0x140302...`. Inferred to be a lock-free structure relying on x86 store order (not confirmed by disassembly). Conclusion: this game cannot use `relaxed`.
- Found in: Game A.

### Flag storage: dead flags are no longer computed

- Symptom: almost every arithmetic instruction in generated code calls `flags_add`/`flags_sub`/`flags_logicz`/`flags_incs`/`flags_decs` (`cpu64.h`), writing 5-6 flags into the CPU structure and computing parity each time; about 1.8 million sites in Game A's main module. Most flags are overwritten by the next instruction before anyone reads them. Under `tso`/`ordered` every guest memory access is an acquire/release or a barrier, and the compiler cannot remove dead stores across them, so all these computations and stores stay.
- Cause: the lifter translates instruction by instruction, not knowing whether a flag is read later.
- Fix: `flag_liveness` in `tools/lift64.py` runs a backward liveness analysis over each function's instruction sequence. Reads: capstone's `TEST`/`PRIOR` flags, plus reads of `c->cf` and the like in the translated C text (`pushf`/`lahf`/`RECOMP_TODO` count as reading everything). Writes: only instructions whose text calls one of the helpers above exactly once unconditionally; every other instruction counts as writing nothing, conservatively keeping earlier flags live. Boundaries follow the Win64 ABI: flags are dead at `ret`, after `call`, and on jumps to another function's entry; leaving the function's range somewhere other than a function entry, unresolved indirect jumps and falling off the range's end count as all live. Then the helpers are rewritten as `flags_X_m(mask, c, ...)` (`runtime/pcrecomp/x2_lifted.h`), the mask being "the flags the helper writes ∩ (flags still live afterwards ∪ flags the instruction's own text reads)". The last term is for `rep scas`/`rep cmps`: the loop reads ZF after each step, which the first version missed, producing a mask of 0 (found while reading generated code, fixed before building).
- Result (measured, Game A's main module lifted again): of 1,795,654 helper sites, 1,010,849 write no flag at all (only the arithmetic remains), 770,109 write some flags, 14,696 stay complete; IPA 263.5 -> 244.6 MB. The frame rate change is mixed with the render target view fix in the same build (t5 18.4 -> t6 20.7 fps), not separated.
- Found in: Game A (2026-11-17).

### Sampling profile of guest functions (X2_PROFILE)

- Purpose: once the graphics backend's cost came down (on iPad backend draw calls take only about 2%), the time distribution of guest code itself was needed.
- Implementation: generated code updates `c->rip` at every basic block entry and call return. With `X2_PROFILE=1` the runtime registers each guest thread's CPU structure (`x2_rt_init_cpu`; `x2_rt_cpu_exit` unregisters before the thread exits), a sampling thread reads each thread's `rip` about every millisecond and counts it against the nearest generated function entry not above `rip` in the main image, and about every 20,000 samples prints per thread the sample count, the share outside the main image and the top 6 functions. Time stopped in HLE or host code counts against the guest function that made the call, so an idle thread shows as close to 100% in some wait wrapper.
- Measured (2026-11-03, Windows host): Game B has 17 guest threads; threads 1-8, 15 and 16 sit in wait wrappers like `WaitForSingleObject` (such as `0x14037f0c0`, `0x1402e0710`; `edx=-1`, an infinite wait), threads 11-14 are outside the main image; the main thread's hot spot `0x1403612e0` is the function calling `IDXGISwapChain::Present` (vtable offset 0x40), in which the host's null backend waits for vblank. The iPad distribution is in the next item.
- Measured (2026-11-03, iPad M5, `build/game-b/ipad-metal/observe-profile-02/`): 92% of the main thread's (thread 0) samples are in `0x140359370`, which takes the global device context and jumps to vtable offset 0x178, i.e. `ID3D11DeviceContext::CopyResource`; the other threads are almost all in wait wrappers. The cause and fix are in the depth copy item of [the graphics reference](graphics.md#metal-commands-submitted-in-batches-per-frame).
- Measured (2026-11-03, Windows host, `X2_HOST_NO_VSYNC=1` skipping the null backend's simulated refresh wait): frame 9000 in 60 s (about 150 fps). The main thread's top two are `0x140267810` (about 20%, a per-frame update function with a large stack frame and SSE arithmetic) and `0x14037f0d0` (about 13%, waiting infinitely on a group of handles one by one, i.e. waiting for worker thread tasks to join); everything else is under 5%, with no CPU hot spot standing out; with `X2_GFX_TRACE=1` there are no read `Map`s in 60 s. From this it is inferred that the iPad's roughly 14 fps comes mainly from `CopyResource`'s synchronous readback; the frame rate with depth copies on the GPU remains to be measured on the device.
- Found in: Game B performance.

### `rcl`/`rcr` and the 128-bit dividend of 64-bit `div`/`idiv` run into `RECOMP_TODO`

- Symptom: with synthetic controller input the Windows host process calls `abort()`, guest rip `0x14041e100` inside the CRT math function `0x14041de70`; that function contains `RECOMP_TODO(..., "rcr edx, 1")` and `"rcr r8d, 1"`. Without input this branch was never reached.
- Cause (measured, reading generated code): upstream's 64-bit lifter does not implement `rcl`/`rcr`; 64-bit `div`/`idiv` implemented only the 64/64 form where RDX is the zero/sign extension of RAX, stopping on any real 128/64 dividend, and `idiv`'s check let "RAX negative, RDX 0" (actually a positive 128-bit dividend) be computed as 64/64, giving wrong results.
- Fix: patch 0001. `cpu64.h` gets `op_rcl`/`op_rcr` (count masked as in the other rotates, modulo w+1 for 8/16-bit forms, CF part of the rotation, OF by the definition for a count of 1), and the lifter maps the two mnemonics; in the same batch `op_div64`/`op_idiv64` divide RDX:RAX as 128/64, with a 64/64 fast path when RDX is an extension and the compiler's 128-bit division otherwise (`_udiv128` plus sign handling on MSVC); a quotient overflow (x86's #DE) reports the address and stops.
- Verification (measured): WSL gcc compared against real `rcl`/`rcr` through inline assembly, 8/16/32/64-bit, counts 0-69, both CF inputs: all 15,680 cases agree (OF compared only for count 1, which Intel defines); `div`/`idiv` with non-overflowing dividends built as n = q·d + r agree with the real instructions in 400,000 cases, and the MSVC branch agrees with `_div128`/`_udiv128` in 400,000 cases. After Game B was lifted again, `RECOMP_TODO` went from 1371 to 1262 sites, with 0 TODOs for `rcl`/`rcr` and 128-bit dividends; the host runs 60 s with synthetic input without stopping. The patches replay identically from the locked commit.
- The remaining TODOs are mostly AVX (VEX-encoded) scalar/vector instructions; the CRT chooses paths by CPUID, so they do not run while the runtime reports no AVX.
- Found in: Game B input self-test.

### SSE3/SSSE3 `addsubps`, `movsldup`, `movshdup`, `pmaddubsw`, `movnti`, and packed shifts with memory counts run into `RECOMP_TODO`

- Symptom: after lifting the video decoding middleware (Bink 2's `bink2w64.dll`) there are 70 `RECOMP_TODO`s: `movnti qword ptr [rcx], rdx` (24), `pmaddubsw` (18), `addsubps` (12), `movsldup`/`movshdup` (10), `psllw xmm0, xmmword ptr [rsp + 0x70]` (2). `x2_cpuid` reports SSE3, so the decoder will take `addsubps`/`movsldup`/`movshdup`; `movnti` is SSE2, and any large copy may use it.
- Cause (measured, reading the lifter): upstream's 64-bit lifter lacks these instructions; packed shifts accept only immediate or register counts.
- Fix: upstream patch `0010-x2ios-sse3-ssse3-movnti` (`tools/lift/lift64_cpu.py`): `movnti` stores like a plain `mov` (there is no cache to bypass here); `movsldup`/`movshdup` copy the even/odd dword lanes; `addsubps`/`addsubpd` subtract in even lanes and add in odd ones; `pmaddubsw` multiplies the destination's unsigned bytes by the source's signed bytes, adds adjacent products and saturates to signed 16 bits; packed shifts with an m128 count take its low 64 bits. `pmaddubsw` is SSSE3, which `x2_cpuid` still does not report; it just no longer leaves a TODO.
- Verification: after lifting again the module has 4 `RECOMP_TODO`s left (`int`/`sti`, data or padding taken as instructions) (measured); these instructions were not differentially tested on their own, and whether the SSE3 path ran and gave correct results can only be judged indirectly from the video picture (see the on-device results in Game A notes).
- Found in: Game A.

### The fourth extra module was placed at `0x300000000`, inside an anonymous reservation on iPad

- Symptom: `x2: module load failed fmod_event64.dll: cannot map at preferred base 0x300000000: region 0x2f2000000, 0xfc0000000) prot 1 (anonymous)`; the app stays at the text log screen with no frames.
- Cause (measured, the first run of device log `build/game-a/movie_run1`): `place_modules` placed modules on 256 MB boundaries, and only three fit between the main module and `0x180000000` (`0x150000000`/`0x160000000`/`0x170000000`); the fourth went past the 6 GB `HOST_RESERVED` inferred at the time and landed at `0x300000000`, while on iPad M5 `[0x2f2000000, 0xfc0000000)` is an anonymous reservation from process start.
- Fix: `tools/x2build.py`: `HOST_RESERVED` now covers all of `0x180000000` to `0xfc0000000` (the part between the two measurements was not tested and is treated as reserved); extra modules are placed one after another after the main module on 16 MB boundaries (`MODULE_ALIGN`), so the small modules all stay below `0x180000000` (Game A: `0x145000000`, `0x146000000`, `0x147000000`, `0x148000000`). When the layout changes, each extra module must be catalogued/lifted again. Game B's layout will change with it at its next build (not retested).
- Found in: [Game A.

### Jump tables of hand-written dispatch not recovered: `no executable target`, the target being the instruction after `jmp reg`

- Symptom: as a cutscene video starts decoding, the process aborts: `x2: no executable target 0x146015469 (rip 0x146015467)`, where rip is `jmp rcx` and the target is just two bytes after it; in generated code the function ends at `jmp rcx` (catalog size 0x139, while `.pdata` gives a range of 0x66c), and the cases after it belong to no function.
- Cause (measured, disassembling the Bink 2 decoder + reading the catalog tool): this bitstream dispatch is `sar eax,4; and eax,0x1f; movzx eax, byte [rcx+rax+byte table]; mov ecx,[rcx+rax*4+offset table]; lea rax,[__ImageBase]; add rcx,rax; jmp rcx`. Upstream's jump table recovery looks at the 16 instructions before `jmp` in address order and needs a bound from `cmp/ja`; here the `lea rcx` loading `__ImageBase` is more than 30 instructions earlier and reaches the dispatch through a `je` (another path lying between them in address order also rewrites `ecx`), and the index bound comes from an `and` mask rather than a compare. With recovery failed, recursive descent stops at `jmp rcx`.
- Fix: `_path_jump_table` in `tools/catalog64.py`: when both earlier recoveries fail, trace the actual execution path back from `jmp reg` along predecessors (fall-through, or jumps targeting that address) (at most 48 instructions and 64 paths), track along the path which registers still hold `__ImageBase`, and find the byte index table, the offset table, and the bound from `cmp/ja` or `and reg, 2^n-1` (which must be within 6 instructions before the load using it); accepted only if every table entry falls in an executable section.
- The second form (measured, Game A main module `0x140e7b4f7`): a standard MSVC byte-index-table switch, but with the bound compared on the register before a copy: `cmp r13d, 0x20; ja ...; movsxd rax, r13d; movzx eax, byte [r11+rax+...]`. Upstream looks for `cmp` only on the index register used for the table read (rax) and gives up when there is none. `_table_on_path` carries the bound across register copies by `mov`/`movsxd`/`movzx`.
- Verification (measured): after the Bink module is catalogued/lifted again, the function's size is 0x631, `RECOMP_TODO` goes from 4 to 0 (the earlier `int`/`sti` were jump tables taken as instructions), and cutscene videos decode and play; `fmodex64.dll`'s function count goes from 3755 to 3732. After the main module is catalogued again, `funcs.txt` differs from the old catalog in 527 lines (mostly functions formerly cut off at `jmp reg` growing longer), and lifting again gives 359,607 functions; on iPad it no longer stops at `0x140e7b4f7`.
- Found in: Game A.

### Reads and writes of the CPU structure make up over a tenth of the instructions in generated code: register fields cannot stay in hardware registers

- Symptom: in a Game A level the guest main loop thread is 92% busy (host sampling, `build/game-a/bench/t14b-host`), the only bottleneck; the time is spread over thousands of generated functions, with no single hot spot.
- Cause (measured, disassembling `L_000141520400`, iPad build, `-O2`): of about 1960 instructions, 276 read or write the `CPU` structure (`x19`), and another 100 are acquire loads/`dmb`. They come from three places:
  1. Under the TSO model guest accesses are `__atomic_load_n(..., __ATOMIC_ACQUIRE)`/release stores. LLVM treats atomics stronger than monotonic as reading and writing all memory (a clobber), so `c->rax` and `c->xmm[i]` must be reread from memory afterwards, and earlier writes to fields cannot be delayed.
  2. The stack accessors (`srd*`/`swr*`) use `memcpy`, with char semantics that may overlap anything; and `c` escapes as an argument passed to callees, so to alias analysis an address computed from `c->rsp` might point back into `c`. So `c->rsp` is reread after every stack write (in the disassembly `stp ...,[x8]` is followed right away by `ldr x8,[x19,#0x20]`).
  3. Each basic block entry writes `c->rip` once.
  `restrict` on the function parameter cannot help: both the escape and the atomics defeat it.
- Fix (2026-11-17, t15):
  1. Register localization (`sync_marks`/`localize` in `tools/lift64.py`): the generated function's parameter is renamed `gc` (the caller's CPU record), and inside the function `CPU _l, *const c = &_l;`, leaving the original text unchanged, so inline helpers all get the local record. At entry and after every outgoing call returns, fields are read back from `gc` (`X2_LIN`; reads not needed are deleted by the compiler); before outgoing calls (`dispatch`, `dispatch_jmp`, `x2_bad_tail_jump`, `X2_DIRECT_G`) and before `return`, they are written back. Which fields to write back is decided by instruction-level data flow: fields that may have been written since entry or the last outgoing call (assignments in the text, `SET*`, address-taking, plus the fields inline helpers touch as parsed from the headers; flag helpers with masks by their mask). An outgoing call followed directly by `return` no longer reads back. Functions with setjmp landing points (`X2_EH_ENTER`) are not localized. A generation-time check: a localized function may contain no call that passes `c` out. `X2_LIFT_LOCAL=0` turns it off.
  2. XMM stays out of the local record, still reading and writing `gc->xmm[]`. Measured (`recomp_funcs_0217.c`, TSO): localizing XMM too splits the 16 XMMs into up to 64 single-precision values, more than the 32 vector registers, with code 3.23 -> 4.99 MB and compile time 142 -> 300 s; localizing only general registers and flags gives 2.99 MB, 86 s.
  3. Unaligned TSO accesses out of line, cold paths `preserve_all` (`runtime/pcrecomp/x2_memory.h`, defined in `x2_pcrecomp.c`): every access used to inline both the aligned (`ldapr`/`stlr`) and the unaligned (plain access plus `dmb`) paths; cold paths such as null-pointer diagnostics were ordinary calls, so values in registers living across them could only go into the 10 callee-saved registers or spill to the stack. After the change the hot function `L_000141520400` went from 1966 instructions and 171 stack reads/writes to 1379 and 12 (this item alone, without localization).
- Result (measured, iPad M5, `tools/perf_states.py`, three runs each of t14b and t15, alternating; frame time in ms):

  | Picture state | t14b | t15 |
  |---|---|---|
  | about 700 draws, few skipped | 36.3 / 35.8 / 36.5 | 32.5 / 34.5 / 35.2 |
  | about 700 draws, many skipped | 37.6 / 37.4 / 37.7 | 33.3 / 36.1 / 36.7 |
  | about 1200 draws, few skipped | 45.5 / 44.7 / 45.2 | 45.5 / 43.5 / 44.3 |
  | about 1200 draws, many skipped | 49.8 / 49.4 / 49.3 | 40.4 / 47.7 / 48.7 |

  Total frames in 300 s: t14b 9816-9861, t15 10145-10678 (about +3-8%). t15a is unusually good, and its draw count is also low (674/687), inferred to be different picture content; without it, the improvement is about 1-1.5 ms (3-4%). The executable's code segment 347.1 -> 332.1 MB. Screenshots and logs normal. The two changes were not measured separately.
- Later: the loads and stores around entry and calls are now produced by [passing registers](#passing-registers-between-generated-functions) (`tools/regcall.py`); macros such as `X2_LIN` no longer exist.
- Cost: `X2_PROFILE`'s guest sampling reads `c->rip`, which is now updated only at outgoing calls and returns, so attribution is coarser; host sampling is not affected.
- Found in: Game A (2026-11-17).

### Packed SSE operations generated lane by lane: the compiler often cannot fuse them back into one NEON instruction

- Symptom (measured, 2026-11-17, `build/game-a/bench/t28-host`): Game A's main loop thread is 92% busy, the current bottleneck; one of the game functions with the most self time, `L_000141520400` (main thread 3%, task threads 3.9%), is an SSE math loop. The disassembly shows every `addps`/`mulps`/`shufps` as lane-by-lane reads and writes of `gc->xmm[n]`, only some of them fused back into `.4s` instructions by SLP vectorization (69), the rest `.2s` and scalar; every guest read also carries a null-address compare, an alignment check and `ldapr`, and 128-bit reads are split into two 64-bit `ldapr`.
- Cause: the upstream lifter writes packed operations as four lane statements (`d.f32[i] = d.f32[i] OP s.f32[i]`), and whether they become one vector instruction is up to the compiler.
- Fix (`vectorize_sse` in `tools/lift64.py`, macros in `runtime/pcrecomp/x2_lifted.h`): patterns in upstream's output that write all four lanes with the same operation (`addps/subps/mulps/divps`, `shufps`, `andps/orps/xorps/andnps`, `cmpps`'s ordered compares and their negations) are rewritten as `X2_PS_OP`/`X2_PS_SHUF`/`X2_PQ_OP`/`X2_PQ_ANDN`/`X2_PS_CMP`/`X2_PS_NCMP`, which expand under clang to `vector_size` operations (per-lane IEEE results unchanged) and under other compilers back to lane statements. Other patterns stay as they are.
- Result: `L_000141520400` instructions 1582 -> 1471, `.4s` instructions 69 -> 121; that translation unit's code -1.1%. On the device (`t28-base-a/b` vs `t29-vec-a/b`, `perf_states.py --split 950 --skip-split 45`) frame times show no difference within the noise: about 700 draws 34.2-36.4 vs 32.7-36.0 ms, about 1140 draws 39.9-42.1 vs 38.4-41.7 ms. Kept (same semantics, smaller code), as a prerequisite for XMM localization.
- XMM in leaf functions (those that make no call and do not jump out to another function) goes into the local record (`localize` in `tools/lift64.py`; `X2_LIFT_LEAF_XMM=0` turns it off): the entry loads every XMM the function touches, and each return writes those XMMs back (by "touched" rather than "written": an extra write is harmless, a missed one is not). Done on the lane-by-lane form, SROA splits the 128-bit registers into scalars, `.4s` drops from 69 to 8 and stack accesses double, which is why XMM was always excluded from localization; done on the vector form, `.4s` stays at 142 and accesses to the caller's record drop from 153 to 30. Measured (2026-11-18, `build/game-a/bench/t31-disp-a/b` vs `t32-leaf-a/b`, `perf_states.py --split 950 --skip-split 45`): about 700 draws 33.0-33.1 -> 30.4-31.1 ms, about 1150 draws 39.5-39.6 -> 36.5-37.3 ms, consistent over two runs. Note: each version was installed only once in this comparison, and it later turned out that each install of the same package falls randomly into a fast or slow tier (guest threads had no QoS, see [ios.md](ios.md#guest-threads-have-no-qos-game-threads-get-scheduled-on-efficiency-cores-and-the-same-package-runs-at-different-speeds-on-two-launches)), so the gain may be overstated; to be measured again on the QoS version.
- Note: a lifter subclass method must not be called `_translate`: upstream's `lift64_cpu.Lifter.translate` calls `self._translate`, so the same name recurses without end, every instruction degrades to `RECOMP_TODO(... [RecursionError])`, and a full lift drags from 16 minutes to over 100.
- Found in: Game A (2026-11-17).

### XMM registers in the local record also for functions that call others

- Observation: while panning (CPU-bound) 72% of the main loop thread is translated game code spread over about 900 functions. The first one (Game A `0x141986C00`) is SSE math in which every SSE instruction reads and writes `gc->xmm[...]` of the caller's record: XMM registers were localized only in leaf functions (see the previous item).
- Method (`localize` in `tools/lift64.py`, `X2_LIFT_XMM=all`, default): functions that call others also keep the XMM registers they touch in the local record; before each call all touched ones are written back (by "touched", as at returns), and `X2_LIN` reads them again afterwards with the other local fields. Every call then costs two more 128-bit accesses per register, so this is done only when XMM references ≥ `X2_LIFT_XMM_DENSITY` (default 1.0) × call sites × touched XMM registers. In Game A the XMM registers of 20,617 functions became local (formerly only leaves), binary +1.4%. `X2_LIFT_XMM=leaf` restores the old way (lift again).
- Result (measured, 2026-11-20, Game A's heavy scene while panning, o29 and o28 installed alternately, `build/game-a/bench/xo29-*`, `xo28-*`, paired by steady state): GPU-bound 39.0 → 40.2 fps (P50 24.9 → 23.8 ms), CPU-bound 38.4 → 39.2 fps; standing (GPU-bound) unchanged (32.6 against 32.3). Both pairs agree, about +2 to 3%. Picture and log normal.
- Found in: Game A (2026-11-20).

### After a direct call, reloading only the fields the callee may write

- Later: `tools/regcall.py` now does this analysis, see [passing registers](#passing-registers-between-generated-functions); `X2_LIFT_CALLEE_WRITES` and `X2_RELOAD` no longer exist.
- Method (`tools/lift64.py`: `summarize`, `callee_writes`, `X2_RELOAD` in `localize`; `X2_LIFT_CALLEE_WRITES=0` turns it off): a pass after lifting scans all units and records for each function the fields it writes, the functions it calls directly and whether it has an indirect exit, then solves for the fixed point along the call graph (an indirect exit or a call to a name that is not lifted counts as "writes everything"); the second localize pass then reloads after a direct call only fields the callee may write and this function uses, instead of a whole `X2_LIN`. Invariant: all dirty fields are written back before the call, so a field the callee does not write is unchanged in the record and its local value stays valid. In Game A a direct call reloads 13.2 fields on average (formerly all fields the function uses, up to 40 with XMM).
- Result (measured, 2026-11-20, o30 and o29 installed alternately, `build/game-a/bench/yo30-*`, `yo29-*`): panning 39.2/38.6 against 39.0/39.1 fps, standing 31.9/31.7 against 31.9/31.5 fps, all within the noise. Kept (exact by construction, less generated code). While panning the frame time does not follow faster generated code, so more than the main loop thread's computation limits the rate there.
- Found in: Game A (2026-11-20).

### Dispatch fast path and thread-local variables: `dispatch` only looks up the cache, everything else goes into a non-inlined slow path

- Symptom (measured, `build/game-a/bench/t28-host`): the main loop thread spends 3.6% in `dispatch` itself and about 1.9% in the `tlv_get_addr` it calls; every Win32 and COM (D3D11) call misses in the dispatch cache, then does range checks and thread-local reads and writes.
- Cause: `dispatch` wrote `t_cpu` and the diagnostic target ring every time; on iOS every thread-local access is a `tlv_get_addr`, and the compiler hoists the address computations to the function entry, so conditional writes cannot remove them ([failure record](../failures/2026-11-17-dispatch-tls.md)). Host functions and imports never entered the cache.
- Fix (`runtime/pcrecomp/x2_pcrecomp.c`): `dispatch` keeps only "host function address range -> `dispatch_hostfn`; cache hit -> tail call", and everything else (probes, the target ring, `t_cpu`, import resolution, module lookup) moves into a `noinline` `dispatch_slow`; resolved imports go into the cache; `t_cpu` is set in `x2_guest_call` instead (the entry of every guest thread and callback). `X2_DISPATCH_RING=1` sends every dispatch down the slow path, restoring the full target ring.
- Result (measured, host sampling of the main loop thread): dispatch-related self time 5.5% -> 4.3% (fast path split only, t30) -> 2.9% (plus host functions and imports, t31). Frame time: about 700 draws 33.0-33.1 ms in two runs (earlier versions 32.7-36.4 ms), about 1150 draws 39.5-39.6 ms (before 39.7-42.1 ms). The frame time comparison is affected by the per-install tiers described above, so only the share change in host sampling is reliable.
- Found in: Game A (2026-11-18).

### PGO (optimizing generated code with measured run data): the toolchain works, with no measured gain

- Tools (general): `py tools/profile_rt.py` builds `build/toolchain/libclang_rt.profile_ios.a` from the `compiler-rt/lib/profile` sources of llvm-project `llvmorg-22.1.8` (WSL `/home/builder/build/llvm-profile-src`, a sparse checkout), which the pinned llvm22 toolchain lacks; `build.py ios --pgo generate` builds the instrumented version (object directory `*-pgogen`), which writes `Documents/x2.profraw` at run time with `X2_PGO_DUMP=<seconds>` (optionally `X2_PGO_RESET=<seconds>`); after `llvm-profdata merge -o x.profdata x.profraw`, `build.py ios --pgo <x.profdata>` (object directory `*-pgouse`).
- Pitfalls: (1) the instrumentation's default counter promotion ran for over 40 minutes on a generated unit that compiles in 15 s normally, so the instrumented build adds `-mllvm -do-counter-promotion=false -mllvm -disable-vp` (about 30 minutes in full); (2) the runtime library's entry is a hidden symbol that `dlsym` cannot find, so host sources call it directly with `-DX2_PGO_GENERATE` in the instrumented build; (3) the build script used to wait for "the earliest started job", so one slow unit blocked every parallel slot; it now uses `wait -n`.
- Data (measured, Game A for 300 s, `build/game-a/pgo/t32.profdata`): `dispatch` 3.7 billion times, `QueryPerformanceCounter` 2.2 billion (frame limiter spinning while loading saves and in menus), `x2_rd64_misaligned` 1.2 billion (unaligned 64-bit reads, about 4 million per second, which prompted the LSE2 fast path).
- Result (measured, installed alternately on the QoS baseline, `t38pgo-a/b` vs `t37*`): about 700 draws 29.9-30.4 vs 29.6-30.6 ms, high detail 35.4-36.3 vs 34.3-35.4 ms, no measurable gain (inferred: generated code is mostly straight-line, and generated functions may not inline into each other, leaving PGO little to adjust). Not made the default; the call edge data is kept for hot-region inlining by call graph.
- Found in: Game A (2026-11-18).

### Unaligned TSO accesses: with LSE2, one LDAPR/STLR when not crossing 16 bytes

- Method (`x2_rd*_misaligned`/`x2_wr*_misaligned` in `runtime/pcrecomp/x2_pcrecomp.c`; the inline aligned path is unchanged): when the CPU has `FEAT_LSE2` and the access does not cross a 16-byte boundary, inline assembly `ldapr`/`stlr` (a single atomic access, closer to x86's atomicity within a cache line than the former plain access plus barrier); otherwise the old path. `FEAT_LSE2` is read once in a constructor; it is 1 on the iPad M5 (measured).
- Result (measured, `t37-lse-a/b` vs `t37-nolse-a/b`): about 700 draws 29.9-30.6 vs 30.1-30.8 ms, high detail 35.0-35.3 vs 35.6-36.8 ms; possibly a gain of 0.5-1 ms, at the edge of the noise; kept (better semantics).
- Found in: Game A (2026-11-18).

### A rare call inside a `preserve_all` function: all registers saved on every entry

- Symptom: in host samples the misaligned access helpers take 6.7% of effective CPU time (loading and moving, `m12-host`), far above what a few instructions should cost.
- Cause (measured, disassembly): these functions are `preserve_all` (the caller need not save registers), but they contained a "query the CPU features on first use" branch that calls `getenv`/`sysctl`/`fprintf`. With one ordinary call anywhere in the body, the compiler saves about 60 registers (about 1 KB) at entry and restores them at exit whether or not that branch is taken.
- Fix (`runtime/pcrecomp/x2_pcrecomp.c`, o67): the feature query moved to a constructor, the functions became leaves, and about 75 machine instructions became 8. Rule: the body of a `preserve_all`/`preserve_most` function must hold no ordinary call at all, lazy initialization included.
- Result (measured, `bench_heavy`): instructions per frame 263.5 → 260.9 Mi, 49.4 to 49.7 → 50.5 fps (one or two runs each, near the error); the functions are gone from the top of the samples.
- Found in: Game A (2026-12-25).

### The vector headers and optimization flags applied only to the main program; 8/16-bit lanes still computed one by one

- Symptom: in the decompression and mixing code of the modules (DLLs) each packed integer operation became 8 or 16 scalar ones.
- Cause: `lane_header` in `tools/x2build.py` made only the 32/64-bit lanes vectors, and the optimization flags were matched by the file name `recomp_funcs_*`, while module units have a `module_…_` prefix and never matched.
- Fix (o68): `u16/i16/u8/i8` are vector lanes too, and the match includes module units. A vector lane cannot be passed to `memcpy` as an array, nor can the address of an element be taken, so `byte_addresses` in `tools/lift64.py` turns upstream's `X.u8`/`&X.u8[k]` into the address of the whole register.
- Static effect (measured, instruction counts): decompression module −16% (515,981 → 435,629), mixing modules −3 to 6%, related main program units −1 to 3%. Semantics: `tools/difftest.py --lanes --count 400000`, 4,418 samples of three modules, 0 failures; m1 and m2 regressions pass.
- Effect at run time (measured, `h14`/`h15` against `h10`): no difference in the frame rate of a steady picture, about −1% instructions per frame; loading time not measured separately.
- Found in: Game A (2026-12-25).

### Packed floating-point compares `cmp<predicate>ps`/`cmp<predicate>pd` wrote only element 0

- Symptom: no direct error. `cmpltps`/`cmpleps`/`cmpeqps`/`cmpneqps`/`cmpltpd` and the like wrote the all-ones/all-zeros mask only to element 0, the other elements keeping the destination register's old values; the masks `movmskps` and `andps` then took mixed in leftover data. Results of four-wide parallel tests such as view frustums, bounding boxes and distance thresholds therefore varied with the register's leftover contents. Game A has about 10,000 such instructions (`cmpleps` 4,427, `cmpltps` 2,948, `cmpneqps` 1,628, `cmpeqps` 888; measured, counted by disassembling the function catalog).
- Cause (measured, `tools/difftest.py`): the scalar compare pattern `SSE_CMP_RE` that upstream's `lift64_cpu.py` imports from `lift32_cpu.py` is `^cmp(predicate)(ss|sd|ps|pd)$`, which `sse()` matches before `PACKED_CMP_RE`, so the packed forms took the scalar branch (writing only `.u32[0]`/`.u64[0]`); the correct packed branch after it was never reached.
- Fix: after import, `tools/lift_fixes.py` narrows the `SSE_CMP_RE` lift64 uses to `ss|sd`, and the packed forms go to the existing packed branch (the vectorization in `tools/lift64.py` then rewrites `eq/lt/le/nlt/nle` as `X2_PS_CMP`/`X2_PS_NCMP`, with NaN semantics as on x86). The upstream tree is not edited. After lifting again with the fix, packed compares appear in 124 compile units of generated code.
- The verification tool: `tools/difftest.py` reuses upstream's `difftest64.py` (sampling real instruction encodings from the function catalog, running the original bytes on the local x86-64 hardware, and comparing flags, general-purpose registers and XMM with the translated C), using the patched copy in `build/upstream` with `lift_fixes` applied and building in the MSVC environment of `tools/devenv.py`. Measured: of 20,000 samples, 76 mismatched before the fix (all packed compares) and 0 after; of all 305,313 distinct encodings (`--count 400000`, excluding shifts, since upstream's table misses that "OF is undefined for counts other than 1"), 299,488 are testable, with a single mismatch, `bts r13w, ax` (a 16-bit form, see the next entry). Retested 2026-11-19 (measured, `py tools/difftest.py <game-a.exe> build/game-a/funcs.txt --count 400000 --index-align --skipped <file>`): `--index-align` makes index registers multiples of 16, and the 2,860 encodings formerly skipped because aligned accesses such as `movaps`/`addps` faulted natively all become testable and agree; the only remaining faults are 9 `rep` string instructions (whose count register is random); one new mismatch, `bt dx, ax` (the same problem). The 5,825 encodings for which the lifter emits `RECOMP_TODO` directly (listed by `--skipped`) are AVX/BMI/AES/SHA and a few SSE4.1/SSSE3 (cpuid does not report these features, so the CRT and crypto libraries do not take those branches), plus the register forms of `cvttpd2dq`/`cvtpd2dq` and MMX `movq`; `RECOMP_TODO` aborts at run time, so the game running normally shows they are not executed. Not covered: RIP-relative and segment-prefixed accesses, forms involving `rsp`, x87, `div`/`idiv` (upstream's corpus excludes the whole class; the 128/64 path of `op_div64`/`op_idiv64` was checked by reading code), `std` (DF=1 is not supported; all 8 `std` in Game A's generated code are in data taken as code), and our own lift transformations (register localization, flag pruning, vectorization) and multithreaded semantics.
- Found in: Game A (2026-11-18, while chasing the distant-scenery vanishing; this fix did not remove that symptom).

### 16-bit `bt`/`bts`/`btr`/`btc` take register bit offsets modulo 32 (not fixed)

- Symptom: for `bts r13w, ax` with the low 5 bits of `ax` >= 16, the translation sets no bit (it sets bit 16-31, which the 16-bit mask then cuts off), and CF is wrong too; the same for `bt dx, ax`'s CF.
- Cause (measured, `tools/difftest.py`): `op_bt*` in `cpu64.h` does `n &= 31` for every operand that is not 64-bit; x86's register forms take the offset modulo the operand width (`n & 15` for 16 bits).
- Fix: not fixed. The change is in a runtime header and needs all generated code recompiled; Game A has only 3 sites (`0x141621568` and `0x141621BE9`, whose bit offsets come from a 16-bit field, and `0x14221C5EA`), inferred not to trigger. The "bit string" form with a memory operand and a register bit offset (the offset may exceed the operand and address memory beyond it) is also taken modulo the width by the lifter, equally wrong, but Game A's code has none of it (measured, scanning the function catalog for the memory forms of `0F A3/AB/B3/BB`).
- Found in: Game A (2026-11-19, differential testing).

### CPU limit at the snowy mountain save: the main loop thread is saturated, its time is in translated game code

- Measurement (measured, 2026-11-19, `X2_HOST_PROFILE=1`, `X2_HOST_PROFILE_DELAY=230`, `build/game-a/bench/o17-host`, `py tools/host_profile_report.py`): main loop thread 93% busy, render thread 60%. The GPU is busy about 18.3 ms of a frame of about 21 ms and waits about 2.6 ms, so the main loop thread sets the frame rate.
- The main loop thread's own time (by symbol): translated functions `L_*` 58% (spread over many, at most about 1.7% each); synchronization and yielding (`__psynch_cvsignal`, `__psynch_mutexdrop`, `swtch_pri`) 5.9%; helpers for misaligned TSO accesses 4.9%; `dispatch` and other runtime 2.5%; clock reads 1.3%; the D3D11/Metal layer below 1% (it runs on the render thread).
- Conclusion: on the CPU side a higher frame rate can come only from making translated code faster as a whole (acquire/release of each guest access, flags, the CPU structure, indirect calls); there is no single hot spot. PGO and packed SSE vectorization had no measurable gain. A sample's stack does not give the caller within generated code ("no app frame"), so attributing time to game functions needs guest sampling (`X2_PROFILE`).
- Guest sampling (measured, `X2_PROFILE=1`, `build/game-a/bench/o20-gprof`, last 12 report windows of thread 0, 4,296 samples): each window lists the first 12 functions, which make up only 24%; the rest is spread over many, as in the host samples. First: `0x141a5bc80`, a wait wrapper, 5.7% (the main loop joining its workers); `0x1419fbf60`/`0x1419fbfd0`, critical section lock/unlock wrappers, 3.7%; `0x141a5bc10`, SetEvent/ResetEvent wrapper, 2.2%; `0x141653a20` (`lea rax,[rip+…]; ret`, returns a global's address), 3.0%. The last shows a bias: `c->rip` is updated only at calls and returns, so time the caller spends after the callee returned is counted for the callee; the ranking is only a hint. A window of about 10 seconds has only about 358 samples, fewer than the intended one per millisecond.
- The main loop's `Sleep(0)` waits for worker threads (measured, host samples of `build/game-a/bench/o21-ff-b` and `o21-fair-a`, `swtch_pri` samples grouped by guest call stack): 4.2 to 4.6% of the main loop thread's samples are in `swtch_pri`, all from `h_Sleep(0)` in one parallel-for join function (address on this Game A build in the game notes). Each thread gets an index; index 0 (the main loop thread) finishes its share and loops on `Sleep(0)` until the completion count is full, while the others wait for an event. So this is waiting for workers, not the cost of yielding; the main loop thread really computes for about 86% (91% busy minus this 4.6%), and about 6.4% more it waits for workers in `WaitForSingleObject`.
- First-fit critical sections with spinning: no measurable gain (measured, 2026-11-20, one package o21 alternating with `X2_MUTEX_POLICY=fair`, host sampling on). Mean frame time in the level: fair-a 21.04 ms → ff-b 21.37 → fair-b 21.48, in the order of the runs and independent of the policy (the GPU also rises, 20.30 → 20.82 ms, as the device warms up). Samples of the main loop thread blocked on critical sections are 1.3 to 1.6% with both, `__psynch_mutexdrop` 1.1% → 0.9%, within the noise. First-fit plus spinning by the spin count is closer to Windows and no worse, so it is the default (`mutex_new_spin`/`cs_lock` in `os/win64/kernel32_base.c`, the synchronization object shard lock in `os/win64/sync.c`). Also fixed: `InitializeCriticalSection` took the caller's leftover `rdx` for an argument (it has no spin count).
- `SetEvent` without waiters never entered the kernel: `wake()` signals only waiters attached to the object. `__psynch_cvsignal` (about 1.4 to 1.8%) has real waiters (half `h_SetEvent`, half `h_ReleaseSemaphore`), i.e. the cost of the main loop waking its workers, not a needless system call.
- Conclusion: synchronization is not what limits the main loop thread. What remains on the CPU side is still making translated code faster as a whole, or shortening the workers' part (workers are about 38% busy, and the main thread waits for them at the join).
- Found in: Game A (2026-11-19).


### Unity 2022's IL2CPP code puts AVX/FMA on ordinary math paths (VEX-128 and FMA3)

- Symptom: lifting `GameAssembly.dll` of Unity 2022.3.62f2 (IL2CPP, `.text` + `il2cpp` 38 MB in all) leaves 2,324 `RECOMP_TODO`, led by `vmovsd` 207, `tzcnt` 180, `vmulsd` 177, `vmovaps` 169, `vfmadd213sd` 166, `vaddsd` 113; `UnityPlayer.dll` has 5,305 more, of which MMX 1,157 (`movq` 444, `paddw` 203, `psadbw` 184, `movd` 87), 256-bit AVX 633 (`vmovups` 157, `vmulps` 89, `vextractf128` 68, `vpermilps` 56), `psadbw xmm` 746, `palignr` 416, `mpsadbw` 148, `lock cmpxchg16b` 148.
- Cause (measured, sampled disassembly plus capstone classification): unlike M2 and Game A, these VEX instructions are not the CRT's cpuid dispatch. `vfmadd213sd` appears in ordinary floating-point expressions and runs even if `x2_cpuid` does not report AVX; the string routines of Unity's own CRT use MMX directly (`pxor mm0,mm0; movq mm1,[rdi]; psadbw mm1,mm0`), also without dispatch.
- Fix (partial, 2026-11-22): `tools/lift/lift64_cpu.py` translates VEX-128 and FMA3 (`is_vex`/`vex`): scalar and packed arithmetic with two or three operands, bit operations, the `vcomisd` family, `vmov*` (including the zeroed upper half of VEX reg-reg), and FMA3's operand orders 132/213/231 (with `fma()`/`fmaf()` to keep the fused semantics). Measured: `RECOMP_TODO` in Unity game A's exe 88 → 17; the rest is data taken for instructions (`int`), `xgetbv`/`sfence`, and packed integer shifts such as `vpsllq`/`vpaddq`.
- Not done at that point: MMX (`mm0-7`, not modeled, like x87), 256-bit (no state for the upper ymm halves, so TODO first), `lock cmpxchg16b`, `palignr`/`mpsadbw` (SSSE3/SSE4.1), `tzcnt`. These are preconditions for a Unity game to run at all, not optional optimizations.
- Found in: Unity game A (profile not published) (2026-11-22).


### Modeling the upper ymm halves for AVX-256 (`xmm_hi[16]`), and the rule that VEX.128 writes zero them

- Symptom: `UnityPlayer.dll` has 777 places of 256-bit AVX (`vmovups` 157, `vmulps` 89, `vextractf128` 68, `vpermilps` 56, `vaddps` 54, `vinsertf128` 43, `vmovntdq` 30, `vmovdqu` 54, `vmovdqa` 16, `vunpcklps/hps` 32, `vfmadd231ps` 22, `vfnmadd231ps` 11, …), all formerly `RECOMP_TODO` ("256-bit AVX not modelled").
- Cause (code reading): `CPU` had only `XMM xmm[16]` and no state for the upper halves, so 256-bit instructions had nowhere to go.
- Fix: `CPU` in `cpu64.h` gets `XMM xmm_hi[16]` (ymm k = `(xmm[k], xmm_hi[k])`) with `rd256`/`wr256`; `FIELDS` in `tools/lift64.py` gets `xmm_hi[0..15]` (with `mm[0..7]` 64 fields in all, exactly filling the uint64 field bitmap). In the lifter `_src2`/`_dst2` return the list of 128-bit halves involved, so one piece of code handles xmm and ymm: arithmetic, min/max, bit operations, integer add/subtract, compares, shifts, FMA3/FMA4, `vpermilps`, `vpshufb`, `vpermq`, `vpermd`, `vextractf128`/`vinsertf128`, `vbroadcastf128/ss/sd`, `vpmovmskb`/`vmovmskps/pd`, `vrcpps`/`vrsqrtps`/`vsqrtps`, `vcmp*`, `vpmaskmovd/q`, `vblendvps/pd`, `vpmovzx/sx`, `vpsllv*`/`vpsrlv*`, `vpslldq/vpsrldq`, `vcvtdq2ps`/`vcvttps2dq`.
- **The rule that is easy to miss**: an instruction with a VEX.128 encoding **zeroes the upper 128 bits of the destination ymm**, while a legacy SSE write **keeps** them. `vex()` adds `c->xmm_hi[k] = 0` everywhere on the 128-bit path (except for the read-only instructions in `VEX_NO_DEST`: `vcomis*`, `vmovmsk*`, `vpmovmskb`, `vpmaskmov*`, `vldmxcsr`), and `vzeroupper`/`vzeroall` zero as defined. Without it, mixed widths read the stale upper half of an earlier 256-bit instruction.
- Verification (measured): `build/_avx256_check.c` runs the C the lifter generates for `vpermq`, `vpermilps`, `vpshufb`, `vextractf128`, `vinsertf128`, `vunpcklps`, `vmovmskps` and `vpmaskmovd` unchanged and compares it byte by byte with host intrinsics; all equal (`build/_simd_check.c` covers MPSADBW/AES/PCMPISTRI). **Note**: the two halves of a ymm are not adjacent in the CPU structure, so an external comparison must join `(xmm[k], xmm_hi[k])` and not read 32 bytes from `&xmm[k]`; the first comparison program made this very mistake.
- Found in: Unity game A (profile not published) (2026-11-22).

- **The trap that goes with it**: after adding a vector field, the lifter's localize pass must rewrite `c->xmm_hi[` too (see [failures/2026-11-22-lift-localize-vector](../../docs/failures/2026-11-22-lift-localize-vector.md)); without it there is no error, 256-bit writes are just silently lost.

### `vfmaddps` is FMA4 (AMD's four-operand form), not FMA3

- Symptom: `UnityPlayer.dll` has 120 places of `vfmaddps xmm0, xmm9, xmmword ptr [...], xmm0`; `VEX_FMA_RE` knew only FMA3's `vfmadd132/213/231`, so all became TODO.
- Cause (measured, capstone and `llvm-objdump` agree): it is the FMA4 encoding (four explicit operands), `dst = src1*src2 ± src3` (`vfnm*` negates the product, `v*sub*` subtracts).
- Fix: `_vex_fma4()`, shared by the 128 and 256 paths; as with FMA3 the three sources go to temporaries before the destination is written, which is what makes `dst` and `src3` in one register correct.
- Found in: Unity game A (profile not published) (2026-11-22).

### Operand selection by imm8 in `mpsadbw` (measured, not recalled from the manual)

- Use: `UnityPlayer.dll` has 148 `mpsadbw`, in the SIMD scan/compare paths of Unity's own CRT, executed early in startup.
- Method: `build/_simd_truth.c` runs all 256 imm8 values on this machine's CPU (operands A and B hold distinguishable patterns) and prints the results as a table.
- Result: `a_off = (imm8 & 4) ? 4 : 0`, `b_off = (imm8 & 3) * 4`, `imm8[7:3]` ignored; result word w (0..7) = the sum of absolute differences of the 4 bytes of A from `a_off + w` and the 4 bytes of B from `b_off`. Implemented as `x2_mpsadbw` in `cpu64.h` and compared byte by byte with the host instruction by `build/_simd_check.c`.
- Found in: Unity game A (profile not published) (2026-11-22).

### `pcmpistri` / `pcmpestri`: positions of the imm8 fields and the meaning of each bit

- Symptom: `baselib.dll`/`GameAssembly.dll` have 14 `pcmpistri`/`pcmpestri`, all formerly TODO. The first version took `imm8[3:2]` for the polarity and `[5:4]` for the aggregation and disagreed widely with the hardware.
- Correct layout (upstream documentation and measurement): `[1:0]` element format (unsigned byte/word, signed byte/word), `[3:2]` **aggregation**, `[5:4]` **polarity**, `[6]` index of the lowest or highest set bit.
- Key points: result bits stand for elements of the **second operand**; aggregations 0 (equal any), 1 (ranges, taken from the **first** operand, even index = lower bound) and 3 (equal ordered, the first operand is the substring) compare only **valid elements** (before the first null), aggregation 2 (equal each) compares all 16 (otherwise the position of the terminator can never be reported). CF = result nonzero, ZF = the second operand has a null, SF = the first has one, OF = result bit 0, ECX = index (16/8 without a match).
- Verification (measured): `build/_psi_truth.c` takes the hardware's truth from clang's `_mm_cmpistrc/z/s/o` (do not read eflags with `pushfq`, it returns unrelated flags) and compares 4 haystacks × 6 needles × 192 imm8 values bit by bit; `build/_simd_check.c` then compares the implementation; positive and negative polarity all agree.
- **Not solved**: the masked polarities (`imm8[5:4] = 10b/11b`) behave like neither reading of the manual and are not modeled; the lifter emits `RECOMP_TODO` for them (with "masked polarity"). The immediates in use are `0x40/0x41/0x0c/0x0d/0x15`, none masked, so nothing is affected; the first counterexample should be looked up here.
- Found in: Unity game A (profile not published) (2026-11-22).

### AES-NI (encryption and decryption) and `pclmulqdq`

- Symptom: `UnityPlayer.dll` has `aesenc`/`aesenclast`/`aeskeygenassist` and `aesdec`/`aesdeclast`/`aesimc`, more than 42 places; `GameAssembly.dll` also has `pclmulqdq`. These read encrypted resources, so nothing may be approximated.
- Fix: S-box and inverse, SubBytes+ShiftRows, InvSubBytes+InvShiftRows, MixColumns/InvMixColumns (matrices 9/11/13/14), `aeskeygenassist` and `pclmulqdq` (carry-less multiplication) in `cpu64.h`.
- Measured detail: `aeskeygenassist` takes the **odd dwords** (`u32[1]`/`u32[3]`) as SubWord input, RotWord is a left rotation by 8 bits in this byte order, and RCON goes to the low byte; writing `u32[0]`/`u32[2]` by intuition gives a completely different key schedule.
- Verification (measured): `build/_aes_check.c` compares byte by byte with `_mm_aesenc/_mm_aesenclast/_mm_aesdec/_mm_aesdeclast/_mm_aesimc/_mm_aeskeygenassist/_mm_clmulepi64_si128`; all equal.
- Found in: Unity game A (profile not published) (2026-11-22).

### Scattered gaps of SSE4.1/SSSE3/BMI2 (`pinsrd`, `pextrd`, `pmulld`, `pmovzx/sx`, `roundss`, `pshufw`, `pmaddubsw`, `movdq2q`, `palignr` (MMX), `pextrw` (MMX), `ptest`, `pabsw`, `blendvps`, `shlx`/`shrx`, `lzcnt`)

- Symptom: each appears a few to a few dozen times in `UnityPlayer.dll`/`GameAssembly.dll`, all formerly TODO.
- Fix: branches in `sse()`/`mmx()`/`_translate()`; `roundss`/`roundsd` go through `x2_round` (imm8[1:0] = nearest/down/up/truncate, imm8[3] means MXCSR's RC bits, for which the lifter passes `(c->mxcsr >> 13) & 3`).
- Found in: Unity game A (profile not published) (2026-11-22).

### The legacy `blendvps`/`blendvpd` take the mask from XMM0, and capstone reports only two operands

- Symptom: three `RECOMP_TODO(… "blendvps xmm10, xmm4, xmm0 [IndexError]")` remained after lifting `UnityPlayer.dll`.
- Cause: SSE4.1's legacy form has two explicit operands and always takes the mask from XMM0; capstone prints the implicit mask in `op_str`, but `insn.operands` has two entries (measured, `len(operands) == 2`), and the old code read `ops[2]`.
- Fix: `sse()` takes an explicit mask only when `len(ops) > 2`, otherwise `c->xmm[0]`. Patch 0014.
- Found in: Unity game A (profile not published) (2026-11-22).

### `lfence`/`mfence` missing; only `sfence` was a no-op under TSO

- Symptom: four `RECOMP_TODO(… "lfence")` in `UnityPlayer.dll`.
- Cause: the lifter had a no-op branch only for `sfence`.
- Fix: all three fences become a comment saying that an x86 host needs no code under TSO; an AArch64 host needs acquire/release fences instead (tied to `memory_model`). Patch 0014.
- Found in: Unity game A (profile not published) (2026-11-22).

### `rdsspq` reads the CET shadow stack pointer, and the CRT's `longjmp` branches on it

- Symptom: item 26 of the TODO list (the report prints only the first 25, easy to miss): one `RECOMP_TODO(… "rdsspq r10")` in `UnityPlayer.dll`, in `longjmp` at `0x14284e730`: `xor r10,r10; rdsspq r10; test r10,r10; jne <CET path>`.
- Cause: the lifter did not implement the CET extension.
- Fix: `rdsspq`/`rdsspd` give 0, as on a machine with CR4.CET=0, and `longjmp` takes the traditional restore with `mov`. Without a shadow stack, instructions such as `incsspq` are never reached. Patch 0015.
- Found in: Unity game A (profile not published) (2026-11-22).

### Division by zero became the host exception `0xc0000094` instead of a #DE with an address

- Symptom: `0xc0000094` (STATUS_INTEGER_DIVIDE_BY_ZERO) at run time; the crash report gives a host address and an unrelated guest rip (the last dispatch target, often a tail block), not the `div`.
- Cause (measured): the fast path of `op_div64`/`op_idiv64` for RDX = 0 computed `n / d` without checking `d`; the 32/16/8-bit forms are inlined as `/` by the lifter, also unchecked. On Windows C's undefined behavior for a zero divisor is the host's #DE.
- Fix: `op_div64`/`op_idiv64` check `!d` first and report `div: divide by zero (#DE)` with the guest address. The inlined 32/16/8-bit forms have no guard yet (that needs another lift). This only turns a host crash into a clear guest #DE; where the zero **came from** must be found separately (here the block size at `[r15+8]` was 0, because `GetNativeSystemInfo` was missing and the processor count was 0, see [win64.md](win64.md)).
- Found in: Unity game A (profile not published) (2026-11-22).

### MSVC's two-level jump table (byte map + offset table) not recognized; the target of `jmp reg` lies outside the function

- Symptom: `no executable target 0x14170FEB2 (rip 0x14170FEA9)` → `abort()`; at `rip` is `jmp rcx`, and `rbx` holds the module base.
- Cause (measured, disassembly of `0x14170fdb0`): a state machine takes the module base with `lea rbx,[rip-0x70fe01]` at the top of the loop, more than twenty instructions before the `jmp`; after `cdqe`, `movzx eax, byte [rbx+rax+0x710110]` maps the indices 0 to 0x19 to 0/1, then `mov ecx, [rbx+rax*4+0x710108]; add rcx,rbx; jmp rcx`. `reg_switch` in `tools/lift64.py` looked for `lea` within only 12 instructions and did not follow `cdqe`, so it missed the switch; at run time `dispatch_jmp` got `0x14170FEB2`, a 4-byte branch island outside the function that is not a function entry.
- Fix (`tools/lift64.py`): the backward window for the base is 96 instructions instead of 16 (still bounded by the last write of B); `cdqe` passes through; byte maps are recognized, their length taken from the bound `cmp I,n / ja`, the number of offset entries = largest map value + 1. Checked offline: the function yields exactly two targets, `0x14170FEB2` and `0x14170FEB6`; the closure lifts the former from the `dispatch` literal.
- Side effect (measured, UnityPlayer lifted again): the closure no longer takes garbage entries of unbounded tables for functions: 66,939 → 66,910 functions, `RECOMP_TODO` 436 → 281 (`int1` 202 → 48; the rest is data read as code).
- Found in: Unity game A (profile not published) (2026-11-22).

### A function's range covered only code the CFG reached contiguously; a `__finally` cleanup block fell outside

- Symptom: `no executable target 0x144611FB2 (rip 0x144611E6A)`; at `rip` is `test rbx,rbx; jne 0x144611FB2`, whose target is in the same body (`.pdata`: `0x144611E40–0x144611FE4`, length 0x1a4), but `funcs.txt` gave a length of 0x150.
- Cause (measured): upstream's size counts only bytes the CFG visits contiguously (up to 32 bytes of padding allowed). From 0x144611F90 there is a `__finally` cleanup block that only the EH table points to, with no direct jump, so the length ended before it. The `jne` then jumped "outside", was lifted as a tail jump → `dispatch_jmp`, and its target is not a function entry.
- Fix (`tools/catalog64.py`): before writing the function table, lengths are extended to the end address of the RUNTIME_FUNCTION in the exception directory (not past the next function entry, at most 0x40000). Measured: 9,883 of the 141,869 functions of `GameAssembly.dll` were extended; `0x144611E40` went from 0x150 to 0x1a4. The catalog itself takes 266 s for one module.
- Second case (measured, eighth run): `0x144B8A81D`, the return address of a `call`, equals `start+0x3ffd` of `0x144B86820`. Upstream's `MAX_RUN = 0x4000` cuts one walk at 16 KB; by `.pdata` the function is a primary (`0x144B86820–0x144B87700`) plus a chained chunk (`0x144B87700–0x144B8C30E`, length 0x4c0e), 0x5aee in all, and the primary's own end lies before the cut, so matching by begin alone does not extend it. Fix: `pdata_ends` follows chained RUNTIME_FUNCTIONs (`UNW_FLAG_CHAININFO`, or the short form in which the low bit of the unwind address points at a RUNTIME_FUNCTION) and folds a chunk's end into the primary before applying the rule above. The length went from 0x3ffd to 0x5aee; 877 functions in UnityPlayer, 450 in GameAssembly and 1 in baselib were affected.
- Third case (measured, ninth run): `0x14381EA10` is `0x214` bytes by `.pdata` (to `0x14381EC24`), but the extension was cut at the "next catalog entry" `0x14381EB73`, which is an EH cleanup block of the same function (`xor edx,edx; call …`, then an epilogue), so `je 0x14381EB9C` fell outside. Fix: extension uses only the end address in `.pdata` and is no longer cut at catalog entries; inner entries stay as functions of their own, and ranges may overlap (duplicated code 0x291e bytes in UnityPlayer, 0x10350 in GameAssembly, 0x16 in baselib; negligible), so unrecognized switches still have dispatch entries.
- Found in: Unity game A (profile not published) (2026-11-22, seventh run).

### C++ exceptions: the EH engine knew only the main module's `.pdata`, so a throw in GameAssembly was "uncaught"

- Symptom: run 11, `uncaught C++ exception (RaiseException, thrown at 0x1433BF917)` → `abort()`; that return address follows `call RaiseException` in GameAssembly's `_CxxThrowException`, `rdi=0x19930520`, and `r9` points to `{magic, exception object, ThrowInfo, …}`.
- Cause (code reading and measurement): the EH engine of `runtime/pcrecomp` (`build/upstream/pcrecomp/runtime/recomp64_cpu/eh64.c`, included by `x2_eh.c`) had one `pdata`/`pdata_n`, and `es3_eh_image_base` was set to the main exe's base in `x2_rt_load`; `x2_rt_load_aot` did not update it when loading GameAssembly/UnityPlayer/baselib. So `pdata_find(pc - 0x140000000)` looked for `0x1433BF917` among the exe's 401 functions and failed, `unwind_one` treated the frame as a leaf and popped the return address, and the chain broke: "no handler".
- Fix: `eh64.c` keeps the current EH image in TLS (`t_eh_base` and TLS `pdata`/`pdata_n`), with a new `eh_set_image(base)`; `es3_eh_throw` picks the module with `x2_rt_module_base(throw_info)` (falling back to `ret_pc`), `x2_eh_nonlocal_jump` by `target`, and `img`/`ru32`/`ru16`/`ri32` are relative to the TLS base. Throw and catch within GameAssembly now unwind.
- Across modules (added in the same round): `eh_search` picks the module of each frame by its PC and switches the current EH image to it (TLS); ThrowInfo is always read through the throwing module and the catch's type descriptors through the frame's; `x2_eh_nonlocal_jump` reads FuncInfo through the landing frame's module. So a throw in GameAssembly can be caught in UnityPlayer.
- Added diagnostics: `h_RaiseException` takes the type names straight from ThrowInfo's CatchableTypeArray (without the exception object's vtable) and prints the caller of `_CxxThrowException` (in this build the frame is `push rdi; sub rsp,0x50`, return address at frame +0x58).
- Found in: Unity game A (profile not published) (2026-11-22, eleventh run).

### FH4 (`__CxxFrameHandler4`) is the majority: knowing only FH3 misses IL2CPP's catches

- Symptom: run 12 throws `.?AUIl2CppExceptionWrapper@@` (IL2CPP's wrapper of a managed exception) and unwinding to UnityPlayer's frame `0x14177440F` still finds no handler.
- Cause (measured, UNWIND_INFO read straight from `.pdata`): 8,700 entries of GameAssembly have EHANDLER; in 8,548 of them the handler is `0x3BF7B8` and the first LSDA byte is an FH4 header (e.g. `0x38` = unwind map + try map + `/EHs`), and only one has FH3's magic `0x19930522`; in UnityPlayer 9 of 408 are FH3. The lifter's `fh3_catching` matched only `0x1993052x`, so 7,889 functions of GameAssembly with a try had no `X2_EH_ENTER`, and `funcinfo_at` at run time parsed only FH3's FuncInfo.
- Fix (lifter, `tools/lift64.py`): new `_comp` (MSVC's 7-bit compressed integers: the low 1/2/3/4 bits tag the length, prefix `0xF` plus a 4-byte value) and `_fh4_try_count` (reads the FH4 header, skips the BBT and unwind maps, takes the try map's RVA and its compressed count); `eh_catching` knows both FH3 and FH4. Functions selected (measured): UnityPlayer 16 → 50, GameAssembly 1 → 7,889, baselib 5.
- Fix (runtime, `build/upstream/pcrecomp/runtime/recomp64_cpu/eh64.c`): new `funcinfo4_at` (header, BBT, RVAs of the unwind/try/IP maps; separated code finds its segment by the function's start RVA), `state4_at` (delta decoding of IP-to-state, which stores state+1), `find_catch4` (try map and handler map, type comparison shared with `catch_matches`), `uw4_entry`/`uw4_state_at_offset`/`run_unwind4` (`nextOffset` in the unwind map is a byte distance backwards, the state is found from the offset). `eh_search` tries FH4 after FH3 parsing fails.
- Known limits: FH4's continuation addresses are not used yet, the catch funclet's return value is the continuation; `run_unwind4` calls destructors with `rcx = establisher + object` / `rcx = *(establisher + object)` for types 1/2 and like an FH3 funclet (`rcx=0, rdx=establisher`) for type 3, still to be verified in runs.
- Found in: Unity game A (profile not published) (2026-11-22, twelfth run).

### `lock cmpxchg16b` emulated with a global spinlock: not atomic against other atomics on the same memory; Unity's JobQueue loses jobs

- Symptom: after Unity game B (Unity 2021.3) starts loading the title scene, its main thread stays in `JobQueue::WaitForJobGroupID` forever (called by `CullDynamicScene`), and all job threads idle in `JobQueue::ProcessJobs` (UnityPlayer's public PDB symbols, `tools/pdb_symbolize.py`).
- Cause (code reading): `x2_cmpxchg16b` in `cpu64.h` wrapped "read 16 bytes, compare, write 16 bytes" in one global spinlock. That only makes cmpxchg16b exclusive with itself; a `lock cmpxchg`, `lock xadd` or aligned write on the same 16 bytes does not take the lock and can fall between the read and the write and be overwritten. Unity's `AtomicStack`/`AtomicQueue` (tagged lock-free stack and queue) lose nodes that way.
- Fix (`build/upstream/pcrecomp` working tree, not yet exported as a patch): an x86-64 host uses `_InterlockedCompareExchange128`, a host with `__int128` (arm64 iOS) a 16-byte `__atomic_compare_exchange_n` (LSE's CASP), both SEQ_CST; other platforms keep the spinlock. After a header change the module objects must be deleted and compiled again (the incremental check does not look at headers).
- Result: the job group hang is gone and clearly more frames come out (1,200 → 3,000+ in 60 seconds), but another kind of stall remains.
- Found in: Unity game B (profile not published) (2026-11-24).

### Register copies still in memory: one helper not inlined, XMM lanes as arrays, and a null check plus rip/flag write-back on every access

- Symptom: registers are localized (see "reads and writes of the CPU structure take over a tenth of the instructions" above), yet the disassembly of some large functions still fetches registers from the stack for each x86 instruction and writes them back. Example: `L_0001401A7470`, 4,025 instructions, 1,013 of them stack accesses.
- Cause (measured, compiling with each change separately):
  1. The helpers in `cpu64.h` are only `static inline`, so the compiler may leave them out of line. One such call in a large function (e.g. the variable shift `op_shl`) lets the address of the local CPU record escape, and from then on every acquire/release access forces all registers back to memory around it.
  2. `XMM` is a union of arrays. After a write of one 32-bit lane the optimizer splits the register into "this lane + the other 12 bytes", and the latter can live only on the stack.
  3. Every non-stack access checks for address 0, while about 70% of the operands are "register + nonzero offset": with a null pointer the address is the offset, never 0, so the check never fires and also keeps the offset from being folded into `ldapur`/`stlur`.
  4. `rip` was written for every basic block and after every call (three instructions for a 64-bit constant), and no generated code reads it.
  5. Liveness already treats flags as dead at calls and returns by the Win64 convention, but the write-back lists still had the flag fields, so the flags were computed anyway.
  6. Stack accesses through a frame pointer such as `rbp` were treated as shared memory (ordered, alignment checked), about 15% of the non-stack accesses.
- Fix:
  - `runtime/pcrecomp/x2_lifted.h`: `inline` is defined as forced inlining while `cpu64.h` is included; a copy made by `lane_header` in `tools/x2build.py` turns XMM's 32/64-bit lanes into vector types (size, alignment and layout unchanged, upstream's tree untouched); generated units compile with `-fno-stack-protector`.
  - `tools/lift64.py`: `nonnull_operands` (operands with an offset use `rd64n` and friends without the null check); `strip_rip` (`X2_LIFT_RIP=1` restores it, `X2_PROFILE` needs it; diagnostics use the return address on top of the guest stack instead, `x2_where`); `sync_marks` does not write flags back at exits where they are dead; `stack_pointer_operands` (registers proven by data flow to be `rsp` plus a constant; accesses without an index count as stack accesses).
- Static effect (measured, instruction counts, all with `X2_FP_PLAIN`):

  | Unit | Before | Inlining + vector lanes + no null check | also no rip | also no flag write-back, frame pointers |
  |---|---|---|---|---|
  | 0028 | 263 261 | 191 678 | 185 737 | 133 694 |
  | 0036 | 169 000 | 125 731 | 120 014 | 105 422 |

  The hottest function, `L_000141520400`, went from 1,379 to 858 instructions.
- Semantics (measured): `py tools/difftest.py <exe> <funcs.txt> --lanes` (the headers generated code really uses, `clang-cl /O2`, 3,000 samples compared with x86 hardware instruction by instruction) shows only two kinds of differences, both also there with the original header: which NaN is returned when both operands are NaN, and the approximations of `rcpps`/`rsqrtps`. "Flags do not cross calls" was checked at every place: of 91,897 sampled call sites none reads flags after the return (the 10 listed are all the disassembler omitting that `test memory,register` writes flags); the lifter also prints `[x2 flags]` on every run.
- Found in: Game A (2026-12-25).

### One compilation unit holding up the whole build: functions dispatching to every label compile in superlinear time

- Symptom: the last of 600 units compiles alone for 14 to 25 minutes after all others are done.
- Cause: in a function with an unrecognized indirect jump or a try block every instruction has a label and is reachable from one switch; the optimizer's time grows faster than linearly with the labels. Several large ones shared a unit that also came late by file name.
- Fix: `split_heavy_units` in `tools/lift64.py` splits units with more than 3,000 labels at function boundaries; `tools/x2build.py` records each unit's compile seconds (`.sec`) and starts the slowest first, with 10 instead of 8 jobs. A full compile went from about 35 to about 15 minutes (measured).
- Found in: Game A (2026-12-25).

### Passing registers between generated functions

- Symptom: in host samples about 18% of the main thread's time goes to reading and writing the CPU record (load 13.4%, store 4.6%), mostly `rax`, `rcx`, `rsp`; another 7.1% to saving arm64's callee-saved registers.
- Cause: generated functions are `void f(CPU *)`; every call writes the guest registers to the record and reads them back after the return, and the local copies of caller and callee do not know each other.
- Fix:
  - Convention (`runtime/pcrecomp/x2_call.h`): `uint64_t f(CPU *c, sp, cx, dx, r8, r9)`, returning `rax`. The other registers stay in the record and are written back and reloaded only when someone needs them.
  - After lifting, `tools/regcall.py` analyses all generated text as one program (the facts are explained at the top of the file) and rewrites it to the new signature. Anything outside the convention must be proven: 98% of the functions are proven to restore `rsp` and the non-volatile registers at return, and calls to them no longer reload these; the rest keep the old way.
- Cases one misses by looking only at the Win64 ABI (each really went wrong in a test or on the device, measured):
  1. A return value that passes through the next call: the compiler knows that `__security_check_cookie` leaves `rax` alone and keeps the return value there. Every function that may return `rax` unchanged must get `rax` as an argument (`KEEP`/`WANT`).
  2. The CFG thunk passes its target in `rax`; handwritten assembly passes values in `r10` and `r11`. Indirect calls through a register or variable are treated as passing these three as well, those through vtables and the import table by the ABI.
  3. The compiler allocates registers across functions: a caller reads values the callee left in volatile registers (`N`).
  4. A shared epilogue lifted as a function of its own and reached through a jump table: after it returns, `rsp` is not "entry + 8". The runtime must not fix `rsp` for it; `x2_jump`/`settle_rsp` tell the cases apart (a call within the function never returns with `rsp` above the entry value, a shared epilogue always does). The symptom was a stack object's destructor getting the wrong address.
- Diagnostics change: `rsp`, `rcx`, `rdx`, `r8` and `r9` in the record are stale while a function runs; `X2_PROBE` sees only indirect calls, lift again with `X2_LIFT_DIRECT=0` to see all. `X2_DEBUG_STACK=<n>` prints the guest stack at the first n `OutputDebugString` calls, to find what triggers an assertion.
- Added later: the non-volatile registers (`rbx`, `rbp`, `rsi`, `rdi`, `r12` to `r15`) were written back before every call. The analysis now finds the functions that really read the caller's non-volatile registers (including through functions they call, and the frame registers unwinding needs), and only calls to these write them back. In sampled units write-backs before calls went from 64,279 to 29,665 and at returns from 27,179 to 11,489.
- Result (measured, o56 → o60, `n36`/`n38` against `n35`/`n37`/`n39`): main thread busy per frame 18.9 → 15.8 ms, IPC 1.79 → 1.97, instructions per frame 246 → 238 million, energy per frame about −13%; standing about +4% fps, panning equal. The non-volatile registers (o61) save about 1.5% more instructions, frame rate within the noise.
- Found in: Game A (2026-12-25).

### A null and an alignment check on every memory access: check nothing and finish the access when it faults

- Symptom (measured, Game A, hot functions of the main loop thread disassembled after sampling `h37-host`): one 64-bit guest read became `cbz` (address 0) + `tst`/`b.ne` (alignment) + `ldapr`, and the cold path moves registers around a call. In small pointer-chasing loops about a third of the instructions are checks.
- Cause: with LSE2 `ldapr`/`stlr` may be unaligned but may not cross a 16-byte boundary; the check for address 0 is only diagnostic (it reads 0). Both cases are very rare, but every access pays.
- Fix (`X2_MEMORY_FAULT`, only the TSO model on Apple arm64): no check before the access. When it crosses 16 bytes or the address is 0 the hardware raises SIGBUS/SIGSEGV, and `fixup_access` in `runtime/pcrecomp/x2_pcrecomp.c` decodes the instruction, completes it with the old semantics (a plain access plus barriers; address 0 reads 0 and ignores writes) and continues. A self-test at startup exits if this does not hold. Generated code compiles with `-fno-delete-null-pointer-checks`, so the compiler must not infer from an access that an address is nonzero.
- Functions that often cross keep the check: `X2_MISALIGNED_LOG=<file>` records code locations and counts, `tools/misaligned_sites.py collect` maps them to functions in the profile's `tested_functions.txt`, and at build time `apply` changes `rd64` to `rd64c` in these. In Game A it is 823 of 360,000 functions. Places not on the list are still correct and only cost a few microseconds each time; the log reports `access faults handled per frame` every 600 frames.
- Result (measured, `s9-o86`, `s11-o86` against `s10-o82`, installed alternately, 90 to 125 s, the same picture of about 1,690 draws): instructions per frame 233 → 211 million (−10%), 52.2 → 53.7/54.0 fps; executable 260 → 190 MB. Energy falls only about 4%, so the frame rate gains less than the instruction count.
- Found in: Game A (2026-12-25).

### Hot functions scattered over the code segment: ordering by execution count

- Measurement (measured, `t32.profdata`): the roughly 13,600 functions executed again and again each frame total 15.5 MB, spread over 3,422 pages of 16 KiB; packed together they need 993.
- Method: `tools/function_order.py` makes a linker order file (`-order_file`) from the counts of an instrumented build, `ios_build(order_file=...)`.
- Result (measured, one run each, `s4-o81` against `s3-o80`): main loop thread IPC 1.97 → 2.01 (+2%), no measurable change in the frame rate. No run-time cost; kept.
- Found in: Game A (2026-12-25).

### Every indirect call looks up a 4 MB table: guess the usual target first, call common imports directly

- Measurement (measured, Game A's heavy scene, `X2_CALL_LOG`, `calls1-o89`): about 390,000 indirect calls a frame; 76% happen at places where more than 98% go to one target. Nearly 40% are system functions, most of all entering and leaving critical sections (32,000 each per frame) and `TlsGetValue` (13,000). `x2_call` is 4.3% of the main loop thread, its samples concentrated on cache misses of the table entry.
- Method: `tools/call_targets.py` maps return addresses (on top of the guest stack in `x2_call`) to call sites in the profile's `call_targets.txt`; the build turns these calls into "if the target equals the guess, call it directly, else `x2_call`". Three functions of the import table go through direct entries in `runtime/pcrecomp/x2_fast_imports.h`, which also return to `x2_call` when the target differs or diagnostics are on.
- Result (measured, `v1-o90`, `v3-o90` against `v2-o88`, installed alternately): main loop thread 51.3 → 49.6 million instructions a frame (about −3%), about −1.6% in total, 54.6 → 54.7 fps and at the heaviest spot 51.8 → 52.5 fps, within the noise. No side effects; kept.
- Found in: Game A (2026-12-26).
