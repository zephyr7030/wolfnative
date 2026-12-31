

<!-- recovered: the original insertion point of the fragments below was not found in the rebuilt draft; appended in original time order -->
The start-up log is no longer used to judge it, and a timeout is not taken as evidence of success or failure.
- Fewer files in the package (2026-11-03): the game package used to hold about 1430 files (a metallib and a JSON for each of 710 shaders), and signing and installing handle them one by one. `shader_pack` in `tools/x2build.py` packs them into one `shaders/x2_shaders.pack` (an `X2SP` header, version 1, entry count; per entry a 64-byte hex key and the offsets and lengths of the library and metadata); `graphics/x2_metal.m` reads it memory-mapped and loads the libraries with `newLibraryWithData`; without a pack in the package it falls back to reading files one by one (fixtures still use separate files). Game B IPA went from about 1430 files and 25.3 MB to 5 files and 22.8 MB; the local pack round-trip check and the iOS compile pass, while install time and on-device loading through the pack are not yet measured.

### Lockdown sessions with the iPad directly over Wi-Fi, and installing large packages

- Symptom: the local usbmuxd does not advertise Wi-Fi devices (`usbmux list` is empty); the pairing record in pymobiledevice3's own directory can read ProductType, but StartService reports `NotPairedError` (`paired=False`).
- Cause: that record is of the RemotePairing kind; a classic lockdown session needs the HostCertificate/HostPrivateKey/EscrowBag Apple's usbmuxd keeps in `C:\ProgramData\Apple\Lockdown\<UDID>.plist`.
- Approach: `tools/ipad.py` connects straight to the device's port 62078 and does StartSession with the classic record, answering `com.apple.mobile.heartbeat`'s Marco/Polo during the session; for the DVT tunnel it temporarily replaces `userspace_tunnel._create_no_root_tunnel_provider` so CoreDeviceProxy also goes over TCP. The device address can be given with `--host` / `X2_IPAD_HOST` and is cached in `build/ipad_host.txt` once found.
- Installing: `tools/ipad.py install <ipa>` goes through InstallationProxy. zsign's output is uncompressed by default (very slow at hundreds of MB); a package compressed with `zsign -z 9` installs fine, while one recompressed with Python's `zipfile` is rejected by installd with `PackageExtractionFailed` (measured, so the output of `tools/ipa_compress.py` cannot be installed directly).
- Existing files in Documents cannot be overwritten directly (AFC reports PERM_DENIED); `afc.rm` first, then push.
- When observing is done, `tools/ipad.py kill <bundle>` ends the app through DVT ProcessControl (printing `not running` if it was not running), so the device does not keep draining power. Whether an install succeeded is judged by the device's `CFBundleVersion` matching the package's; `ipad.py install` often exits with cleanup errors such as `Event loop is closed`, which do not mean failure.
- Found in: Game A on iPad (2026-11-15).

### The developer tunnel over Wi-Fi drops after about 10 seconds

- Symptom: long sampling or screenshots a few seconds apart over Wi-Fi report `ConnectionTerminatedError: Channel is closed`, and the log has `userspace tunnel transport closed`; commands that finish within seconds (launch, kill, a single screenshot) are not affected.
- Cause (measured 2026-12-26, iPad M5): `tcp_rsd` in `tools/ipad.py` opened two sessions and answered a heartbeat on each. Once the second was up the device closed the first, and at about 11.7 s the tunnel dropped as well; with either one alone, 25 s of sampling was fine every time (2 runs each). With no heartbeat at all the tunnel request is refused.
- Fix: answer the heartbeat only on the tunnel's own session, started before the tunnel request. In this order, 14 connections made on their own all succeeded; the first run after the change had one refused request, which did not recur; its cause was not looked into.
- Found in: device verification after restoring `tools/ipad_observe.py`.

### Guest threads have no QoS: game threads get scheduled on efficiency cores, and the same package runs at different speeds on two launches

- Symptom (measured, 2026-11-18, Game A, `build/game-a/bench/t35-a/a2/b/b2`): the same package installed alternately and measured four times split into two tiers in the ~700-draw state: both runs of one install at 31.0 ms, both runs of the other at 34.1-34.2 ms; earlier comparisons of optimizations often contradicted each other because of this. Thermal state was 0-1 throughout, so not throttling.
- Cause (inferred, consistent with the symptom): guest threads (the game's main loop, rendering, recording, task threads) are all plain `pthread_create` without attributes and without QoS; `SetThreadPriority` was a no-op. The scheduler may put these threads on efficiency cores.
- Fix: `x2_host_thread_start` in `os/win64/kernel32.c` gives guest threads `QOS_CLASS_USER_INTERACTIVE`; `SetThreadPriority` records the priority (`GetThreadPriority` returns it) and, when a thread sets its own, maps it to QoS: `BELOW_NORMAL` and above interactive, `LOWEST` `USER_INITIATED`, lower `UTILITY` (Darwin only lets a thread change its own QoS; for other threads it is only recorded). `host/ios/Info.plist.in` declares the app a game with Game Mode support (`LSApplicationCategoryType = public.app-category.games`, `GCSupportsGameMode`).
- Result (measured, `t37qos-a/a2/b/b2` against `t35-*`, installed alternately): ~700 draws 29.6-30.4 ms (a 0.8 ms spread over four runs, 3.2 ms before), the high-detail state 34.3-35.4 ms (about 1220 draws; 37.0-40.5 ms before at about 1134 draws), and the share of frames the game spends in the high-detail tier 34% -> 47%.
- Found in: Game A (2026-11-18).

### Frame-producing threads scheduled with time-sharing priority, which decays while they are busy

- Symptom (measured, 2026-12-25, `n12-pthread` to `n17-sync2`): the GPU is busy about 18 ms a frame, yet a frame takes about 21 ms; the main loop thread spends nearly the whole frame on efficiency cores at about 1.8 GHz.
- Cause: a QoS thread is time-shared, and its priority decays while it keeps a core; a `SCHED_RR` thread has a fixed priority but cannot have a QoS as well (upstream's own statement, [Apple Tech Talk 110147](https://developer.apple.com/videos/play/tech-talks/110147/), which recommends it only for dedicated threads with periodic work every frame, values 5 to 47). That the decay makes a thread more likely to land on an efficiency core is inferred.
- Fix (`x2_host_frame_thread` in `os/win64/kernel32.c`, default 47, `X2_FRAME_PRIORITY=0` turns it off): the thread that calls `Present` and the one that executes command lists on the immediate context use `SCHED_RR`; their later `SetThreadPriority` calls are only recorded and set no QoS (which would cancel the fixed priority). Other guest threads are unchanged.
- Result (measured, one package o55, `n24-rr` against `n25-qos`): standing 48.5 → 49.4 fps, panning 50.3 → 50.5 fps; CPU energy per frame unchanged. Small and close to the noise between runs (two runs with it on in o53 and o54 gave 50.9 and 49.0), but every comparison points the same way.
- Related: `Sleep(0)`/`SwitchToThread` used `sched_yield`, which also depresses the thread's priority to the lowest for up to about 10 ms (upstream's own statement, same talk); on Windows neither call changes the priority. Now `thread_switch(MACH_PORT_NULL, SWITCH_OPTION_NONE, 0)`.
- Found in: Game A (2026-12-25).

### The heavy scene runs at 60 fps just after entering, then CPU or GPU alone becomes more than twice as slow

- Symptom (measured, 2026-12-24, recomputed from existing `x2_perf.csv`, iPad M5, Game A's snow field with a still camera, about 1,900 to 2,000 draws): the same picture and package has three states.

  | State | Example | Frame time | Replay | `gpu_ms` | CPU per frame, whole process |
  |---|---|---|---|---|---|
  | both fast | `p41-a` 47 to 54 s | 16.8 ms | about 7.5 to 8.3 ms | 15 to 16 ms | about 76 ms |
  | CPU slow, GPU fast | `p41-a` 61 to 67 s | 35 to 36 ms | 21 to 23 ms | 22 to 23 ms | about 137 ms |
  | CPU fast, GPU slow | `p41-a` 80 to 95 s | 40.5 ms | about 7.8 ms | about 42 ms | about 75 ms |

  Both are fast only in the first 5 to 20 seconds after entering (`p40-a` about 5, `p41-a` about 10, `yo30-pan-a` about 20; not at all in runs right after others); at the lowest graphics settings `o35-gc-low` holds it for more than 137 seconds (17.6 ms). `thermal` is still mostly 0 and cannot be used to judge.
- Meaning: with the same work the CPU time per frame differs by about 1.8 times (replay by nearly 3), so "milliseconds of the main thread per frame" also changes with the state of the machine and is no measure of work on its own; it may have hidden several code optimizations that had "no measurable gain".
- Cause: lower frequency (measured, 2026-12-25, `X2_THREAD_COUNTS=1`, open area): performance cores 4.35 → about 1.45 GHz with `thermal` still mostly 0 and the same instructions per frame. The limit is the power budget of the whole device (inferred, consistent with "60 fps lasts longer once the energy per frame is lower").
- How to verify (implemented; on 2026-12-25 confirmed on the iPad that the sandbox allows reading the counters of one's own threads, 3 Super and 6 Efficiency cores): with `X2_THREAD_COUNTS=1` the instructions, cycles, CPU time and energy of each thread on each kind of core go to `Documents/x2_threads.csv` every 2 seconds ([x2_thread_counts.m](../../host/ios/x2_thread_counts.m)), and `py tools/thread_counts.py <run directory>` joins them with `x2_perf.csv` by time. Lower frequency with the same share of level 0 is throttling; a lower share of level 0 means threads moved to slower cores; both unchanged with more instructions per frame means more work. Compare versions by instructions per frame, not milliseconds.
- Differences between cores while limited (measured, `n5-o47`): performance core 1.45 GHz, IPC 2.65, 138 pJ per instruction; efficiency core 2.33 GHz, IPC 1.54, 79 pJ per instruction. Pushing guest threads to efficiency cores deliberately gains nothing (`X2_GUEST_QOS=ut`, `n6-ut`): the efficiency cores rise to 2.87 GHz at 113 pJ per instruction, 46.7 → 44.9 fps. The default stays interactive, with the system deciding.
- Measurement note (measured, `n1` to `n6`): while limited, `gpu_ms` takes only two values, about 17 or about 22 ms, and one package switches between them, with CPU frequency and energy following. So `gpu_ms`, W and mJ of a single run cannot judge a change; alternate and repeat. Instructions per frame differ by about 1% between runs and can be compared from single runs. Why it switches is not known.
- State: partly relieved (345 → 251 million instructions a frame, see [cpu.md](cpu.md)); 60 fps is still not reached over a long time.
- Found in: Game A.

### Power of the whole device: about 24 W just after entering, about 12 W steady after some 40 seconds

- Measurement (measured, 2026-12-25, `build/game-a/bench/n42-power.log`, iPad M5 on a 15 W charger, battery held at the 80% charge limit): the battery controller's `SystemLoad` read every 14 seconds during a still picture (`tools/ipad.py battery`). Idle 1.6 W; up to 24.6 W while entering; after about 40 seconds 11 to 13 W, and it stays there. At the same moment all threads move from performance cores (4.2 GHz) to efficiency cores (1.7 to 1.9 GHz), with `thermalState` still 0.
- Meaning: in the steady state the CPU uses only about 0.8 W (thread energy counters) and most of the rest is GPU, memory and display. So in a picture that saturates the GPU, the frame rate is roughly "how much GPU work 12 W buy": less GPU work and memory traffic help, while CPU work mostly affects serial waiting.
- Comparison with almost no pixel work (measured, `h13-tiny`, `X2_PROBE_TINY_SCISSOR=1`, against `h10-lse`, heavy picture, one run): GPU 15.4 → 8.9 ms, CPU power 0.86 → 3.6 W, frequency 1.91 → 3.27 GHz, 50.5 → 59.8 fps (at the limit of 60), `thermalState` 0 in both. Power the GPU does not use goes to the CPU. Occlusion query results change with it and the draws fall from 2,093 to 1,252, so this is only an upper bound.
- Not known: the charger's output also happens to be 11 to 13 W (in the steady state the battery adds 0.3 to 1.9 W), so whether cooling or supply sets the limit is not separated. That needs one run with a charger above 30 W or without power.
- Tool: `tools/ipad.py battery` prints only charge, supply and power, not the whole table (which has serial numbers).
- Found in: Game A (2026-12-25).

### The performance view always shows "waiting": the frame timestamp and the comparison use different clocks

- Symptom: the game runs normally (about 47 fps) while the view still says `FPS --`/`Frame waiting` (measured, 2026-11-19, Game A, screenshots of `build/game-a/bench/o12-dc0-a` and `o13-live`).
- Cause: the presentation timestamp comes from `x2_win64_monotonic_ns` (`mach_absolute_time`, which stops while the device sleeps), while the view asked `CLOCK_MONOTONIC` (which goes on) whether the last frame was within 2 seconds. After one sleep the two differ by its length and the condition is never true.
- Fix: `host/ios/x2_perf_overlay.m` uses `CLOCK_UPTIME_RAW`, the same source as `mach_absolute_time`. Measured: the o14 screenshot shows 47.8 FPS and the frame time.
- Found in: Game A (2026-11-19).

### `os_proc_available_memory` is not a budget of available memory

- Facts (measured, 2026-11-19, iPad Pro M5, Game A's snowy mountain save, `build/game-a/bench/o16-base/x2_perf.csv`): `phys_footprint` about 5,413 MiB and `os_proc_available_memory()` about 6,875 MiB add up to exactly 12,288 MiB, the device's full 12 GB, not a limit for this app. The system and other processes need memory too, and iOS does not give all free memory to one app; where the system really ends it (jetsam) has not been measured (never reached). Metal's `recommendedMaxWorkingSetSize` is 8 GiB (device line of the startup log).
- What is done: the performance view shows only the two numbers that can be measured: total footprint (`phys_footprint`, what iOS counts for the app) and the Metal resources in it (`MTLDevice.currentAllocatedSize`), no "remaining" or "limit". Memory is an item to optimize: of about 5.4 GiB about 3.0 GiB are Metal resources and about 2.35 GiB guest memory, driver and host data.
- Done: typeless BC textures as native BC, footprint 5,411 → 4,841 MiB ([details](graphics.md#typeless-bc1237-took-the-decompression-fallback-about-570-mib-more-memory)).
- Done: constant buffers allocated by real size, footprint 4,788 → 4,280 MiB ([details](graphics.md#constant-buffers-all-allocated-as-64-kib-about-500-mib-for-34-mib-of-constants)).
- Breakdown (measured, `build/game-a/bench/o23-cb`, a line `x2 Metal: process footprint` every 600 frames, from `task_info(TASK_VM_INFO)` and `malloc_zone_statistics`): of 4,280 MiB the kernel's graphics ledger (Metal/IOSurface) has 908 MiB resident and 1,340 MiB more compressed; host malloc (including the guest's HeapAlloc) 818 MiB; the rest is anonymous mappings (the guest's VirtualAlloc, images, thread stacks). iOS compresses rarely used pages, which still count (by their compressed size).
- To do: measure where jetsam happens (or see when a device with less memory ends the app); split the guest VirtualAlloc's committed amount and the large users of malloc.
- Found in: Game A (2026-11-19).

### A stop of about 100 ms every 600 frames: diagnostic statistics walking through all memory

- Symptom (measured, Game A, `n57-o75`, `m25-o75`, `h35-o75`): one frame of 90 to 125 ms every 10 to 12 seconds. Of 53 frames above 35 ms in three runs, 50 fall exactly on the statistics every 600 frames, whatever the picture.
- Cause: the periodic report in `graphics/x2_metal.m` calls `malloc_zone_statistics` (walks all heap blocks, about 800 MiB, holding each zone's lock) and `x2_win64_valloc_stats` (`mincore` page by page over the guest's committed memory), both on the presenting thread.
- Fix: both run only with `X2_MEMORY_STATS=1`; `malloc in use` is 0 in the default line.
- Note: average frame rates of all earlier runs include this stop, about 1% lower.
- Found in: Game A (2026-12-25).

### Crash after going to the background: iOS rejects GPU commands from there

- Symptom (measured, Game A, when the user leaves the app): `x2 GPU query: Insufficient Permission (to submit GPU work from background) (kIOGPUCommandBufferCallbackErrorBackgroundExecutionNotPermitted)`, then an unsupported GPU query in a command list, and abort.
- Cause: command buffers are still submitted after the app has gone to the background, and iOS ends them with `MTLCommandBufferErrorNotPermitted`; the backend treats any asynchronous error as fatal and reports it at the next call.
- Fix: `graphics/x2_metal.m` listens for going to the background and returning; submits in the background wait in `wait_for_foreground`; a command buffer submitted at the moment of the switch and rejected only loses that frame and is no error.
- Found in: Game A (2026-12-25).

### Host sampling does not see busy threads

- Symptom: `X2_HOST_PROFILE=1` reports the recording thread about 1% busy while the thread counters (`X2_THREAD_COUNTS=1`) say about 20%.
- Cause: the sampling thread had a low priority and got no core while the busy threads held them; when it ran, they were mostly waiting already.
- Fix (o76): the sampling thread in `host/ios/x2_host_profile.c` uses `THREAD_TIME_CONSTRAINT_POLICY`; each round suspends only running threads, and waiting ones are counted every 16 rounds with a weight. Afterwards 23%, in line with the counters' 20%.
- Found in: Game A (2026-12-25).
