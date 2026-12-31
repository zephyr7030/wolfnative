# Win64 personality layer

### Access violation during static CRT start-up, guest rip in `__acrt_is_secure_process`

- Symptom: `x2 crash: exception 0xc0000005`, with the guest rip inside the CRT's start-up functions, which read `gs:[0x30]` -> `+0x60` directly
- Cause: the CRT bypasses the API and reads TEB -> PEB -> `ProcessParameters->Flags` and `PEB->NtGlobalFlag` directly; the PEB pointer in our TEB was 0 (measured)
- Fix: `os/win64/teb.c` provides a minimal PEB: ImageBaseAddress, ProcessParameters, ProcessHeap, the OS version number (10.0.19045); the TEB gets Self, ClientId and the PEB
- Found in: M2 (`tests/m2`, xxhsum)

### A new program halfway through reports `unimplemented import KERNEL32.dll!Xxx`

- This is the intended way of working: `x2_rt_load` binds HLE by name, and an unimplemented import reports its name and stops only **when called**. Run on the host and add whatever shows up, implementing it in `os/win64/kernel32_base.c` or `files.c`
- The implemented set and its semantics are in the comments at the top of each file; argument combinations we cannot be sure of stop with an error rather than guess
- Of xxhsum's 103 imports, the ones the CRT start-up and the hash paths actually use were added in this order: `VirtualProtect` -> PEB (not an import) -> `FileTimeToSystemTime`, `GetTimeZoneInformation`, `SystemTimeToTzSpecificLocalTime`

### EncodePointer / DecodePointer mixed with a program's own pointer encoding

- Symptom: in the guest, ConcRT-like code (the VS concurrency runtime) takes the wrong branch on a dynamically obtained function table: a slot that should count as "function not found" is decoded as a valid pointer and called, or the reverse
- Cause: such code encodes the results of `GetProcAddress` with **its own** XOR key into the table, but when reading the table compares against `kernel32!EncodePointer(NULL)` as the "empty" marker (measured, the ETW function table of Game A 1.6.0.0). The two encoders' keys differ on Windows too, so the logic holds only when every function can be obtained; Windows' advapi32 always exports these functions, so the problem never appears. If HLE lets the DLL load but lacks exports, the table gets "a NULL in its own encoding", which differs from `EncodePointer(NULL)`, so it decodes to 0 and is called
- Fix: (1) add the system exports the guest gets with `GetProcAddress` (the 6 ETW ones are in `os/win64/misc.c`); use `X2_TRACE_PROC=1` to find names returning 0. (2) `EncodePointer`/`DecodePointer` implemented with Windows semantics: XOR with the 32-bit process cookie, then rotate right by `cookie & 63` bits (decoding reverses it), with a fixed non-zero cookie for reproducibility. The formula was checked locally against the system's own `EncodePointer` using `NtQueryInformationProcess(ProcessCookie)` (measured). Do not let HLE read a particular program's own key to make the comparison "match": that would hide the missing-export problem and bring game addresses into the general layer
- Found in: Game A (2026-11-15)

### Loading and the process model

- One host process can run several guest processes in turn: `x2_win64_begin_process` -> `x2_rt_load` (a fresh .data) -> run -> `ExitProcess` returns to the host through `exit_process` -> `x2_rt_unload`
- Standard handles always report as pipes, so the CRT takes `WriteFile` rather than `WriteConsoleW`; the native oracle was also captured through pipes
- Paths: guest relative paths and paths under `C:\x2\work\` map to the host working directory (`Documents/work` on iOS); every other absolute path is refused
- Code pages: ACP/OEMCP both report UTF-8 (65001). The test data is ASCII only, so the behaviour matches native (936); behaviour with non-ASCII file names would differ

### USER32: headless windows, message queues and modal dialogs

- Symptom: stops in turn at `USER32.dll!GetMonitorInfoA`, `DialogBoxParamW`, `mapping type of MapVirtualKeyExA` and so on.
- Cause: the game drives its initialization with Win32 window procedures (receiving `WM_NCCREATE`/`WM_CREATE` synchronously when creating the window, activation and size messages when first shown), and at first launch brings up a modal settings dialog (the template in the exe's `RT_DIALOG` resources). Measured: the resource parser finds the control tables of dialogs 0x67-0x6a.
- Fix: `os/win64/user32.c` implements a headless window model: class/window tables, synchronous calls to guest window procedures in Windows' order, per-thread message queues (Peek/Dispatch/PostQuit), frameless rectangles, a single display (sharing `graphics/x2_display.c` with DXGI), US keyboard layout mapping, minimal state for the cursor/hooks/clipboard. Dialogs: `os/win64/resource.c` looks up the PE resource directory and builds Button/Edit/Static/ComboBox controls from DLGTEMPLATE(EX) (the host implements control messages), then sends `WM_INITDIALOG`; without an input backend it presses the default button (`BS_DEFPUSHBUTTON`, otherwise IDOK), and the dialog procedure reads the controls and calls `EndDialog`, as if the user accepted the initial settings. Button clicks follow auto check box/radio group semantics. Host windows and input will connect to the same model as backends later.
- Limits: cross-thread SendMessage, `SetWindowLongA(GWL_WNDPROC)`, dialogs with custom classes and ListBox messages are not modelled (reported unsupported when met); `WM_SETFONT` is not sent (there are no font objects).
- Found in: Game B.

### kernel32 / shell / GDI / HID interfaces added before the main loop

- Symptom: `unimplemented import` reported one by one: GlobalMemoryStatusEx, ExtractIconA, GetStockObject, Sleep, GetTickCount, CREATE_SUSPENDED, LoadLibraryA, HidD_GetHidGuid, FindFirstFileW, GetCurrentDirectoryA, FormatMessageA and others.
- Fix (all with Windows semantics, no game special cases):
  - Threads: `CreateThread` supports `CREATE_SUSPENDED`, the host thread waiting for the suspend count to reach zero before guest code; `ResumeThread` returns the old count; `SetThreadAffinityMask` passes to the real thread on a Windows host and is only recorded on other hosts; `Sleep(0)` yields the time slice.
  - Directory search: `FindFirstFileExW` used to be a stub that always "found nothing"; now a real implementation: the working directory and the read-only input directory merged (the working directory wins on equal names), `*`/`?` matched case-insensitively (`*.*` the same as `*`), the A/W/ExW entries and both `WIN32_FIND_DATA` layouts. `GetFileAttributesW/A` look in both roots too, with files in the input directory carrying READONLY.
  - Modules: `LoadLibraryA` returns only modules linked at build time; others fail with `ERROR_MOD_NOT_FOUND` (Game B probes for `xinput1_4.dll` this way).
  - Others: `FormatMessageA` supports only FROM_SYSTEM, with message texts from English Windows and numbers not included failing with `ERROR_MR_MID_NOT_FOUND`; `ExtractIconA` knows only the main image (counted by RT_GROUP_ICON); GDI has only stock object handles; HID/SetupAPI enumeration returns an empty set without an input backend; `GlobalMemoryStatusEx` takes the host's physical memory.
- Measured: the catalog / win64_base / modules / sync / seh checks of `tests/abi` all pass on the Windows host, and `--posix` of sync and seh passes too (compiling every new source file). The new interfaces themselves have no native comparison tests yet.
- Found in: Game B.

### Dynamically loading DLLs implemented only by HLE (XInput)

- Symptom: the game does not import XInput but does `LoadLibrary("xinput1_4.dll")`/`xinput1_3.dll` at run time, then `GetProcAddress("XInputGetState")`; the old `LoadLibrary` could only find AOT modules linked at build time, every pure-HLE DLL was "module not found", and the controller path was never entered.
- Evidence (measured): Game B's main program has the strings `xinput1_4.dll`, `xinput1_3.dll`, `XInputGetState`, `XInputSetState`, with no XInput in the import table; keyboard and mouse go through `RegisterRawInputDevices`/`GetRawInputData`, plus HID/SetupAPI enumeration.
- Fix: the runtime keeps the HLE tables from when the main image loaded; `x2_rt_hle_module(name, load)` registers pure-HLE DLLs on demand in `LoadLibrary*` (a name without extension matches as `.dll`) and returns a registered host-callable address as a pseudo handle (stopping if called; not a guest image), and `GetModuleHandle*` returns only registered handles, so `GetModuleHandle` behaves as before for statically imported HLE DLLs (kernel32 and others); when `GetProcAddress` finds no AOT export, `x2_rt_hle_export` returns the callable address of the HLE function (each function registered once). `os/win64/xinput.c` implements `XInputGetState`/`SetState`/`GetCapabilities`/`Enable` (xinput1_4, 1_3, 9_1_0), with state from the read function the host registers through `x2_win64_set_gamepad_source`, laid out as `XINPUT_GAMEPAD`, the packet number incrementing on state changes; with no controller it returns `ERROR_DEVICE_NOT_CONNECTED`. Vibration is not wired to the host yet.
- Host: the console host registers no controller (always disconnected); the iOS host reads GameController's extended gamepads at 120 Hz on the main thread into a locked snapshot, mapping the D-pad, Menu/Options, stick clicks, bumpers, A/B/X/Y, triggers and sticks by XInput's bit definitions.
- Measured (2026-11-03, Windows host): with `X2_INPUT_TRACE=1` the run shows `x2 xinput: first XInputGetState`, so the game got and called the HLE function through dynamic loading. `X2_INPUT_SELFTEST=1` also registers a synthetic controller in slot 0 (A pressed on odd seconds, left stick pushed up); the game keeps polling and reads it as connected, with the packet number incrementing on state changes. A physical controller has not been tested yet.
- Found in: Game B.

### Raw input (WM_INPUT) from the host keyboard and mouse

- Symptom: Game B reads the keyboard and mouse with `RegisterRawInputDevices`/`GetRawInputData`; the old implementation succeeded at registering but never produced `WM_INPUT`, and `GetRawInputData` always reported an invalid handle.
- Fix: `os/win64/user32.c` implements raw input with the x64 layout: `RegisterRawInputDevices` records the generic desktop page's mouse (usage 2) and keyboard (usage 6) with their target windows (`RIDEV_REMOVE` cancels); host threads call `x2_win64_raw_mouse`/`x2_win64_raw_key` to build `RAWINPUT` (a 24-byte header, RAWMOUSE 24 bytes, RAWKEYBOARD 16 bytes), stored in a 512-entry ring buffer, and post `WM_INPUT` to the thread of the target window (the first visible top-level window if none), with lParam a handle carrying a sequence number; `GetRawInputData` supports `RID_INPUT`/`RID_HEADER`, size queries and short buffers, reporting an invalid handle for expired ones. Keyboard records carry `RI_KEY_BREAK`/`RI_KEY_E0` and `WM_KEYDOWN`/`WM_KEYUP`.
- iOS host: `GCKeyboard`'s HID usages map to Windows virtual keys and PS/2 set 1 scan codes by the standard table (letters, digits, common symbols, F1-F12, arrows and editing keys, left and right modifiers); `GCMouse`'s relative motion (Y inverted, since Windows counts down as positive), left/right/middle buttons and wheel (120 per notch) become RAWMOUSE; the view controller requests pointer lock.
- Default touch layout (iOS host, feeding the same raw input): a drag starting in the left 40% is a virtual stick, pressing W/A/S/D by direction past a 20 pt dead zone; drags elsewhere are relative mouse motion (2 counts per pt), and a short tap (less than 10 pt of motion and 0.3 s) is a left click; a translucent button at the top left sends Esc. There are no game-specific mappings; a profile may override them later.
- Touch layout review (2026-11-03): checked item by item against [classic messages and the cursor](#classic-keyboard-and-mouse-messages-and-the-cursor-besides-raw-input). View drags send raw mouse motion, matching the game's use of locking the cursor to the centre with the view on `WM_INPUT`; a short tap clicks at the screen centre where the cursor is. One defect was found and fixed: the touch stick and a hardware keyboard can press the same key, and when one released, a key-up went out while the other still held it; now the host counts holders per virtual key and sends the key-up only when the count reaches zero (the same applies to keys sharing a virtual key, such as left and right Shift). Compiles with the iOS SDK; actual touch not tested.
- Status: the iOS SDK compile and packaging pass; on iPad the game runs normally with the touch layer, and the screenshot shows the Esc button (`build/game-b/ipad-metal/observe-touch-01/`). Hardware keyboard and mouse and actual touch operation have not been measured yet.
- Measured (2026-11-03, Windows host): `X2_INPUT_SELFTEST=1` makes the console host send a mouse move, a left click and a W press and release every second after 20 s; `X2_INPUT_TRACE=1` shows Game B registering the mouse and keyboard with the default target window (`target=0`) and taking 200-odd records through `GetRawInputData` within 60 s, of both mouse and keyboard type. This verifies the chain of posting and reading `WM_INPUT`; whether the game turns or moves accordingly cannot be seen with the null backend and remains to be confirmed on the device.
- Found in: Game B.

### Classic keyboard and mouse messages and the cursor, besides raw input

- Symptom: the game registers raw input with `flags=0` (without `RIDEV_NOLEGACY`) and imports `GetCursorPos`/`SetCursorPos`/`ClipCursor` and `ToUnicodeEx`; the old implementation posted only `WM_INPUT`, the cursor never moved, and `ClipCursor` was ignored.
- Cause: for devices not declaring `RIDEV_NOLEGACY`, Windows still produces `WM_KEYDOWN`/`WM_KEYUP` (`WM_SYSKEY*` with Alt), `WM_MOUSEMOVE`, button and wheel messages besides `WM_INPUT`, and mouse motion moves the cursor within the limits of `ClipCursor`.
- Fix: `os/win64/user32.c` records each device's registration flags; host keyboard and mouse events also produce classic messages when `RIDEV_NOLEGACY` is not set: the keyboard lParam carries the repeat count, scan code, extended bit, Alt context, previous state and transition bit, and key states are maintained; mouse motion moves the cursor clamped to the `ClipCursor` rectangle (the primary display when unset), posting `WM_MOUSEMOVE` and `WM_L/R/MBUTTON*` in client coordinates and `WM_MOUSEWHEEL` in screen coordinates, with the capture window receiving mouse messages first. `SetCursorPos` clamps the same way.
- Measured (2026-11-03, Windows host, `X2_INPUT_SELFTEST=1`, `X2_INPUT_TRACE=1`): the game first removes the limit, then restricts the cursor to a 2x2 rectangle at the screen centre (959,539-961,541), and every frame `SetCursorPos` pulls the cursor back near the centre, i.e. the view uses the cursor's relative motion; running 60 s with synthetic input is normal.
- Found in: Game B.

### Virtual controller (an Xbox-layout touch controller)

- Symptom: at first the touch layer had only a WASD stick, drag-to-look and Esc; later Apple's `GCVirtualController` was used instead, but the device showed only the left stick and A/B, lacking buttons for attack, deflect, prosthetic, grappling hook, interact and so on, so the game's controller mapping could not be operated.
- Cause: `GCVirtualController`'s elements and layout are fixed by the system; the full element set (two sticks, A/B/X/Y, bumpers, triggers, Menu) is rejected on iPad, leaving only a reduced layout (two sticks, A/B) that cannot express a full XInput controller.
- Fix: `host/ios/x2_app.m` adds a self-drawn `X2PadOverlayView` as the default virtual controller: left stick, D-pad, L3, LT/LB/RB/RT, the Y/X/B/A diamond, R3, menu; each control is one XInput button with no game-specific meaning (each game's button meanings are written in its notes). Control state goes into `g_overlay_pad`, which `read_gamepad` returns as XInput controller 0 when no physical controller is present; touches on empty areas pass through to the Metal view, where a drag on the right half acts as the right stick. The overlay hides while a physical controller is connected; `X2_VIRTUAL_PAD=gc` switches back to Apple's virtual controller, and `0` turns off every virtual controller.
- Measured (2026-11-15, iPad): the overlay shows normally at the title screen, and the `pad a` steps of `X2_INPUT_SCRIPT` can inject XInput and advance the title flow (screenshots in `build/game-a/device_run1/`).
- Found in: Game A on iPad.

### Injecting input on a timetable (X2_INPUT_SCRIPT)

- Symptom: with nobody operating the device, the game stays at its opening, and the APIs and load of later scenes are never measured.
- Fix: `os/win64/input_script.c` parses `X2_INPUT_SCRIPT` (steps separated by `;`: `<s> key <key> <seconds held>`, `<s> move <dx> <dy>`, `<s> click [left|right]`, `<s> pad <key> <seconds held>`) and calls the same `x2_win64_raw_key`/`x2_win64_raw_mouse` as real keyboard and mouse from its own thread at the given times, so it also produces `WM_INPUT` and the traditional messages; scan codes come from the table `MapVirtualKey` uses (`x2_win64_vk_scan`). `pad` steps feed XInput (a/b/x/y/lb/rb/lt/rt/l3/r3/up/down/left/right/start/back) through `x2_win64_script_pad`, merged with the host's controller source, and report a connected controller even without a physical one. `<s> stick <l|r> <x> <y> <seconds held>` (from 2026-11-20) pushes the left/right stick, x and y from -1 to 1, and centers it afterwards; while pushed it replaces the same stick of the host's controller; used by moving benchmarks (Game A's `profiles/game-a/bench_pan.json`). Both the console host and the iOS host read the variable at startup; if any step does not parse, nothing runs and that step is reported. A script belongs to a game and lives in its profile notes or on the command line; the runtime has nothing game-specific.
- Measured (2026-11-03, Windows host): `20 key W 3; 24 move 300 0; 25 click; 26 key esc 0.1; 28 key up 1`, 9 events in all, fire on time, and the game takes the keyboard records through `GetRawInputData`; a script with an invalid key name is rejected as a whole.
- Measured (2026-11-03, iPad): with `X2_INPUT_SCRIPT=25 key W 40` pressed, draws per frame in the opening scene grow from 340 to about 397, i.e. the character walks forward and new geometry comes into view (`build/game-b/ipad-metal/r-walk-01/`).
- Found in: Game B.

### The thread ID CreateThread returns must equal GetCurrentThreadId in the new thread

- Symptom: a program stores "some thread's ID" and later compares it with `GetCurrentThreadId()` on that thread; they never match, and branches meant to run "only on the owning thread" never run. In Game A: in `X2_GFX_TRACE=1`'s `x2 d3d11:   deferred#18 finished=180 executed=0 held-now=...` held-now grows by 180 every 60 frames, and the command lists the UI middleware records are never executed.
- Cause (measured, reading `os/win64/kernel32.c` and `kernel32_base.c`): `h_CreateThread`/`h_CreateRemoteThreadEx` wrote `(slot+1)*4` into `lpThreadId`, while `GetCurrentThreadId` in the new thread used a value lazily allocated on first call from another counter (`g_next_tid`); the two were unrelated. Win32 guarantees they are the same (`_beginthreadex`'s `thrdaddr` is that value too).
- Fix: thread IDs have a single allocator, `x2_win64_allocate_thread_id`; `CreateThread`/`CreateRemoteThreadEx` use it to set `thread_rec.tid`, and `guest_thread` calls `x2_win64_set_thread_id(r->tid)` before running any guest code, so `lpThreadId`, the `OpenThread` lookup and `GetCurrentThreadId` in the thread are one number.
- Found in: Game A.

### Free disk space queries unimplemented, save creation fails

- Symptom: the game shows "failed to create save data"; the log has `unimplemented import KERNEL32.dll!GetDiskFreeSpaceExW`. In bring-up mode (`X2_PERMISSIVE`) the import returns 0, i.e. "query failed", with the output arguments unwritten, and the program gives up at the free space check before creating the save.
- Cause (measured, log): neither `GetDiskFreeSpaceExW` nor `GetDiskFreeSpaceW` had an HLE implementation. Game A 1.6.0.0 imports both; one call site passes a drive root (`C:\` assembled on the stack), the other a path string.
- Fix: `os/win64/files.c` implements `GetDiskFreeSpaceExW/A` and `GetDiskFreeSpaceW/A` with Windows semantics: a NULL path means the current directory, otherwise it must be an existing directory (`ERROR_PATH_NOT_FOUND` if missing, `ERROR_DIRECTORY` if not a directory); every guest path lands in the working directory, so the figures of the host volume holding the working directory are reported (`statvfs` on POSIX/iOS, the system's own query on a Windows host); output pointers may be NULL; the old interface reports in 4096-byte clusters (8 sectors x 512 bytes), clamping cluster counts beyond 32 bits to `0xFFFFFFFF`.
- Found in: Game A (2026-11-16, after the title screen).

### File interfaces the save flow uses (missing after the rebuild)

- Symptom: saving logs `unimplemented import KERNEL32.dll!SetEndOfFile` (18 times in Game A) and `CopyFileW` (5 times); returning 0 in bring-up mode, the game shows system message 401208.
- Cause (measured, code): after the repository was rebuilt from recovered drafts, `SetEndOfFile`, `CopyFileW`, and `MoveFileExW`, `GetFileAttributesExW` and others already implemented in Game B days, no longer existed in `os/win64/files.c` (a static check of Game A's import table: 44 more kernel32 imports have no HLE, of which the file-related ones are these plus `ReadDirectoryChangesW`/`GetOverlappedResult`/`CancelIo`).
- Fix: implemented in `os/win64/files.c` with Windows semantics:
  - `SetEndOfFile`: sets the file length to the current file pointer (truncating or extending with zeros; POSIX `ftruncate`, `_chsize_s` on a Windows host); needs write access.
  - `CopyFileW/A`: the source is looked up in the working directory, then the read-only input directory; the target is written to the working directory only; with `bFailIfExists` and an existing target it reports `ERROR_FILE_EXISTS`; contents only.
  - `MoveFileExW`/`MoveFileW`: atomic replacement with `rename` within the working directory only; without `MOVEFILE_REPLACE_EXISTING` an existing target reports `ERROR_ALREADY_EXISTS`; `MOVEFILE_DELAY_UNTIL_REBOOT` reports a parameter error.
  - `GetFileAttributesExW/A`: looks in both roots like `GetFileAttributesW` and fills `WIN32_FILE_ATTRIBUTE_DATA` (all three times are the modification time).
  - `RemoveDirectoryW` (a non-empty directory reports `ERROR_DIR_NOT_EMPTY`), `SetFileAttributesW` (the host keeps no attribute bits; succeeds if the file exists), `GetTempFileNameW` (with `unique` 0, builds and creates `<first three characters of prefix><hex>.TMP`).
- Status: compiles (MSVC and clang); on-device verification is in Game A notes. `ReadDirectoryChangesW` and the other directory notification interfaces, also implemented in Game B days, are likewise missing now and not yet added back.
- Found in: Game A (2026-11-16, saving after the title screen).

### Middleware DLLs shipped with the program: extra AOT modules instead of HLE placeholder tables

- Symptom: the placeholder tables made every middleware export "succeed" while doing nothing (no sound, cutscene videos failing to open), with logs like `x2 fmod: EventSystem::init -> FMOD_ERR_INITIALIZATION` and `unimplemented import bink2w64.dll!BinkStartAsyncThread`.
- Cause: `os/win64/fmod_bink.c` and `os/win64/oodle.c` were bring-up placeholders hiding symptoms (rule 2); and in `rebind_guest_exports` HLE tables came before the exports of loaded modules, so while the placeholder tables existed, the real modules' exports were never bound.
- Fix: list these DLLs in the profile's `aot_modules`, lifted and linked like the main module; delete the two placeholder files and their references in the host tables. The loader's existing mechanisms (calling `DllMain` in dependency order, per-module TLS, imports resolved by name to other modules' exports, `LoadLibrary`/`GetProcAddress` finding loaded modules) needed no change. In the iOS build each extra module's unity source file name must be distinct (`ios_module_sources` in `tools/x2build.py` now names them by tag): object files go into one directory named after the source file, and with more than two modules they were all `module.o`, each overwriting the last, so linking reported `duplicate symbol: L_...`.
- System interfaces added alongside: `GetSystemDirectoryA`/`GetWindowsDirectoryA` (`os/win64/files.c`), an empty registry `RegOpenKey(Ex)A/W`/`RegQueryValueExA/W`/`RegEnumKeyA`/`RegCloseKey` (`os/win64/misc.c`), `waveOutGetNumDevs`/`waveInGetNumDevs` (`os/win64/winmm.c`), and [DirectSound's device enumeration](audio.md#audio-middleware-fmod-ex-as-extra-aot-modules-sounding-through-directsound).
- Found in: Game A.

### Synchronization object table too small: event creation fails while a level loads

- Symptom: while Game A loads a level, the engine repeatedly reports `DLPlainConditionSignal: Failed Create Event` (`DLConditionSignal.cpp(40)`), then waits on a null handle; the log shows `x2 win64: unsupported waiting on a handle that is not a thread`, then `abort`. No unimplemented import before that.
- Cause (measured): the event/semaphore/mutex table in `os/win64/sync.c` had a fixed 4096 entries. The first fix suspected handles truncated beyond 32 bits causing a leak; with the table grown to 16384 and a "table full" log added, it reproduced with `synchronization object table full (16384 entries: events 14704, semaphores 103, mutexes 1577)`: more than sixteen thousand objects really were alive, not a leak in the close path (both `CloseHandle` entries reach the sync table, and the handle range does not overlap file/mapping handles). Windows allows tens of millions of handles per process; a small fixed table is wrong in itself. Two more things were fixed at the same time: the generation in the handle encoding `base + (generation x slots + slot) x 4` only grew and never wrapped, exceeding 32 bits in long runs (Win64 kernel handles only guarantee the low 32 bits); and `new_object` found a free slot and registered it outside the lock, so two threads creating at once could take the same slot.
- Fix: objects live in 4096-entry chunks allocated on demand and never moved (lock-free reads stay safe), up to 1,048,576 entries; closed slots go onto a free stack for reuse first, so creation is O(1) with no linear scan; generations wrap within 1..510, keeping handle values below 2^31; finding and registering a slot happen inside the dispatch lock; when the table is full, the live counts of each kind are printed once (`x2 sync: synchronization object table full...`) and `ERROR_NOT_ENOUGH_MEMORY` is set.
- Found in: Game A (2026-11-16, loading the level after the opening cutscene).

### Waiting on synchronization objects: one SetEvent woke every waiting thread in the process

- Symptom: in a Game A level no thread is fully loaded (main loop about 28%, replay about 24%), the GPU takes 22 ms, yet frames take 46 ms. In host stack sampling (`X2_HOST_PROFILE=1`, `tools/host_profile_report.py`) much of each guest thread's time is in `__psynch_cvwait`, `__psynch_mutexwait` and `__psynch_cvbroad`, called from `h_SetEvent`, `h_ReleaseSemaphore`, `x2_sync_wait_single`.
- Cause (measured, code): events, semaphores and mutexes in `os/win64/sync.c` shared one global lock and one global condition variable, and `SetEvent`/`ReleaseSemaphore`/`ReleaseMutex` all did `pthread_cond_broadcast` on it. The engine has dozens of threads each parked on its own event; on every signal they all woke, fought in turn for the same lock, found it was not their object, and went back to sleep. The cost of each signal grew with the number of waiting threads, stretching the latency of handing work between threads.
- Fix: wake per object. Each thread has its own condition variable (thread-local, initialized on first wait); a waiting thread hangs a node on the wait list of the object it waits for (one node per handle in `WaitForMultipleObjects`), and a signal wakes only the threads hanging on that object. The global lock stays, with "check - register - sleep" and "signal" under the same lock, so no wakeup is lost; `CloseHandle` unhooks and wakes the waiters, which return `WAIT_FAILED` as before.
- Result (measured, `tools/ipad_bench.py --config profiles/game-a/bench.json`, iPad M5): 21.41 -> 24.83 fps (t7 -> t8). This version also carried the buffer version lock split and inlined guest memory accesses, and the three were not measured separately; `__psynch_cvbroad` and the crowds of spurious wakeups disappeared from the samples.
- Found in: Game A (2026-11-17).

### The file handle table has no lock: concurrent CreateFile calls take the same slot

- Symptom: one run of Game A t8 (after synchronization objects moved to per-object wakeups) exited with signal 6 in the menu (about 65 s), with the guest calling `CloseHandle(0x2004)` (a file handle); another run of the same build was normal.
- Cause (measured, code; its relation to this crash is inferred, as there was no host backtrace then): `CreateFileW` in `os/win64/files.c` first scanned for a free slot, then called the slow `fopen`, and only then wrote `g_files[slot]`; `CloseHandle` did `fclose` and `free` on the path directly. The table had no lock at all. Two threads opening files at once could pick the same slot, then `free(g_file_path[slot])` twice and `fclose` twice, and libc ended the process with abort. With synchronization faster, loader threads open files at the same time more often.
- Fix: table operations take a lock (`files_lock`). `claim_slot` marks the slot taken inside the lock, `fopen` runs outside it, and on success `publish_slot` fills the table inside the lock, or `release_claim` on failure; `CloseHandle` takes the entry out of the table inside the lock and does `fclose`/`free` outside. Also, the crash handler (`runtime/pcrecomp/x2_pcrecomp.c`) now prints a host backtrace (`backtrace` + `dladdr`) after the guest state, so an abort in host code shows the faulting function directly.
- Found in: Game A (2026-11-17).

### Synchronization object tracing (X2_TRACE_SYNC)

- Purpose: find which guest thread waits for which. Host sampling only shows threads stopped in wrappers like `WaitForSingleObject`, not which object they wait for or who sets it.
- Implementation (`os/win64/sync.c`): with `X2_TRACE_SYNC=1`, `WaitForSingleObject` (W), `WaitForMultipleObjects` (M any / A all, recording the first handle), `SetEvent` (S) and `ReleaseSemaphore` (R) sum counts and wait times by (handle, operation, guest thread ID, the first 3 values on the guest stack pointing into loaded modules), printing to stderr every 10 s: the 64 entries with the longest waits, plus every setter of those handles. The stack values are mostly return addresses, though pointers into module data can slip in. When unset it costs one cached check.
- Found in: Game A (2026-11-17, used to work out the synchronization chain between the main, recording and render threads).

### Disk read statistics (X2_TRACE_IO)

- Purpose: line the game's disk reads up in time with changes on screen (for example, whether periodic changes in picture content come from streaming). The per-call output of `X2_TRACE_FILES` is too much and has no timestamps.
- Implementation (`os/win64/files.c`): with `X2_TRACE_IO=1`, `ReadFile` accumulates counts and bytes per open file, and each time a second boundary is crossed, the next read or open prints `x2 io: t=<ns> slot=... reads=... bytes=... <path>` to stderr, with opens on a line of their own. The timestamp on Apple is `CLOCK_UPTIME_RAW`, the same time base as `present_ns` in `x2_perf.csv`, so they can be subtracted directly. Covers `ReadFile` only; reads through file mapping views do not pass here.
- Found in: Game A (2026-11-17, ruling out a relation between distant-scenery switching and disk reads).

### Out-of-bounds read in `EnumSystemLocalesW`: an instrumented build hangs at start-up

- Symptom (measured, 2026-11-18, `build/game-a/bench/t32-pgogen-hp`): the PGO-instrumented build stays black after start-up, with the log stopping after `x2: guest entry` (not even reaching Steam initialization); host sampling shows the main thread 100% in `h_EnumSystemLocalesW` itself. The normal build is fine.
- Cause: the implementation copied the 6-byte `"en-US"` as 7 characters into a wide-character buffer; the out-of-bounds read is undefined behaviour, from which the compiler may deduce away the loop's end condition; the normal build happened to survive, while instrumentation changed code generation into an endless loop. The semantics were wrong too: `LOCALE_ENUMPROCW` receives an 8-digit hex locale ID (`"00000409"`), not a locale name.
- Fix (`os/win64/kernel32_base.c`): copy `"00000409"` by `sizeof`.
- Found in: Game A (2026-11-18).

### `VirtualFree(MEM_DECOMMIT)` did not give pages back: recommitting read old data

- Symptom: no error. An allocator managing memory by reserve/commit/decommit recommits the same range after decommitting it, expecting zeros, and reads the leftovers of last time instead.
- Cause (reading code): the `MEM_DECOMMIT` branch in `os/win64/kernel32_base.c` returned success directly, leaving page contents as they were; and `VirtualAlloc(MEM_COMMIT)` did nothing for records already marked committed. Windows specifies that decommitted pages go back to the system and read as 0 when committed again.
- Fix: the decommitted range (the whole block when size is 0) is replaced on the host by a `MAP_FIXED` anonymous mapping (fresh zero pages, the old memory given back); on a Windows host it is recommitted right after decommitting. Per-page reserve state is not modelled, so the range stays readable and writable after decommit. Log `x2 VirtualFree: decommit #n` (the first 4 and every 1000th).
- Found in: Game A (2026-11-18, found by reading code while chasing the distant-scenery vanishing; Game A measurably never decommits, so it is not affected).

### Diagnostic switches: `X2_PEEK`, `X2_QPC_SCALE`, `X2_CPU_COUNT`

- `X2_PEEK=<hex address>[*+<hex offset>]...:<hex length>,...` (`runtime/pcrecomp/x2_pcrecomp.c`, polled at every Present, up to 8 items): reads guest memory and prints a line of 32-bit words when it changes; each `*` dereferences one level of pointer and then adds the offset, and they can chain (`143d7a1e0*+88*+0:2000` is two levels). Reads go through the kernel (`vm_read_overwrite`), so unmapped addresses print nothing and do not crash. Used to track a game object's fields without rebuilding (Game A: the load balancer `143d9c7e0*+2c:4`).
- `X2_PEEK_LOG=<file>` (relative to `$HOME/Documents`): instead writes every item raw into a binary file each frame (at most 0x10000 bytes per item, with the frame number and a timestamp on the same clock as `present_ns` in `x2_perf.csv`); the benchmark fetches it with `tools/ipad_bench.py --pull /Documents/<file>`; `tools/peek_corr.py <bench directory> --spec <the same X2_PEEK string>` lines the records up with `x2_perf.csv` and for each 32-bit word computes the balanced accuracy of its values separating two states (by default draw counts of 200-1450 vs >=1450), listing the most synchronized fields. Used to find, in a whole object, the state that changes in step with some phenomenon when the fields' meanings are unknown.
- `X2_PEEK`'s base may also be written `@<function>+<offset>`: the `rcx` (`this`) of the most recent call to that guest function in `X2_PROBE`, for watching objects reachable only through a caller's argument, without a global pointer. `X2_PROBE` sends every call down the slow path, so frames take longer.
- `X2_PROBE_QUIET=1`: probes stop printing arguments and return values call by call (when used only for `@` bases or counting). `X2_PROBE_CALLERS=<n>`: counts the calls of each probed function by return address, printing a `x2 callers:` line to stderr every n frames and resetting; `tools/probe_callers.py <bench directory>` matches each window with the draw count in `x2_perf.csv` and lists the call sites whose call counts differ most between two states, for climbing level by level to the call path that stopped.
- `X2_GUEST_SCRIPT=<steps>;...`: changes guest state on the Present thread at given times (seconds after the guest's entry, the same clock as `X2_INPUT_SCRIPT`), which saves manual work. `<t> call <hex function> [up to 4 integer arguments]` calls a guest function; `<t>[-<t2>] write <hex address>[*+<hex offset>]... <u8|u32|f32> <value>...` writes memory, again every frame until `t2` when given. Addresses hold for one build only, so scripts live only in a profile's benchmark configurations. The function called must be able to run on the presenting thread (for example one that only registers a request).
- `X2_QPC_SCALE=<n>`: `QueryPerformanceFrequency` reports n times the value, so time as the guest sees it through QPC runs n times slower. Separates behaviour "adapting to frame time / time budgets" from wrong computation results.
- `X2_CPU_COUNT=<n>`: `GetSystemInfo` and the processor mask interfaces report n logical processors, and the game's worker thread pool shrinks with it. Separates concurrency problems.
- Found in: Game A (2026-11-18).

### `PulseEvent` taken as `SetEvent`: a manual-reset event stays signalled after a pulse

- Symptom: no error. A thread woken by `PulseEvent` returns immediately from every later wait (manual-reset events), or a pulse nobody waited for carries over to the next wait (auto-reset events).
- Cause (reading code): `h_PulseEvent` in `os/win64/sync.c` called `h_SetEvent` directly, leaving the event signalled. Windows' semantics release only the threads waiting at that moment (all for manual reset, one for auto reset), the event stays unsignalled, and a pulse with nobody waiting is lost. Game A's graphics task worker thread `GXBS::Tasks::GXWorkerThread` is woken through `PulseEvent` in vtable entry 3 of `DLEventSignal` (`CreateEventW(NULL, TRUE, FALSE, NULL)`, manual reset) (reading code, `0x1424B3870`, `0x14038C870`, vtable `0x143263D30`).
- Fix: wait nodes gain a `pulsed` mark; `PulseEvent` marks and wakes the waiters on the list at that moment (all for manual reset, the earliest for auto reset), and the event stays unsignalled; `WaitForSingleObject`/`WaitForMultipleObjects` treat a marked node as that object being signalled.
- Result (measured, `build/game-a/bench/t48-a`): in Game A the share of distant-scenery vanishing, frame time and CPU use did not change (the worker thread may reset or time out otherwise); kept, as the semantics are right.
- Found in: Game A (2026-11-19, while chasing the distant-scenery vanishing).

### Case and slashes in paths: the game cannot read a file after turning its `%APPDATA%` path into lower case with forward slashes

- Symptom: at every start Game A rewrote `GraphicsConfig.xml` to the automatically detected "High" preset; neither the settings the shell wrote nor those changed in the game's menu took effect; `X2_TRACE_FILES` shows only writes, no reads.
- Cause (measured, 2026-11-20, `X2_PROBE` and disassembly): before reading a whole file (Game A 1.6.0.0, `0x142602700`) the game's file layer turns the path into lower case and `\` into `/`, reading `c:/x2/work/appdata/roaming/game-a/graphicsconfig.xml`. `map_path_root` in `os/win64/files.c` knew the prefix `C:\x2\work` only with exact case and backslashes, and iOS's file system is case-sensitive, so `appdata/roaming/...` does not match `AppData/Roaming/...`. The read fails (size 0) and the game goes back to its defaults and writes them to the file. Windows paths ignore case and accept both slashes.
- Fix: `map_path_root` first turns `/` into `\` and compares the prefixes `C:\x2\work` and `C:\x2` without case; when the mapped host path does not exist, `fold_case` looks for each component below the root in its parent directory without case (parts not found stay as they are, so new files keep the guest's spelling). The open records of `X2_TRACE_FILES` also print the guest's original path; `GetFileAttributes(Ex)` and `FindFirstFile` record the paths they query.
- Found in: Game A (2026-11-20).


### Unity's very first step: `CreateSemaphoreExW` missing, the process ends with `ExitProcess(3)`

- Symptom: the first run of the lifted host (`host.exe`, `X2_PERMISSIVE=1`) prints the unimplemented import `KERNEL32.dll!CreateSemaphoreExW (rip 0x141354fc0)`, then `guest ExitProcess(3)`, without any frame.
- Cause (measured): `os/win64/sync.c` had only `CreateSemaphoreW/A`, not `CreateSemaphoreExW`, which exists since Vista. Unity's CRT initialization (the UCRT's `__acrt_initialize`) creates its semaphores with the Ex version.
- Fix: `h_CreateSemaphoreExW` shares the checks of `h_CreateSemaphoreW` (`initial`/`limit`, `ERROR_INVALID_PARAMETER`) and requires `dwFlags` to be 0 as Windows does; `dwDesiredAccess` is not checked (this runtime shares nothing between processes) and `lpName` is treated as a private object, like `CreateEventW` does, a known simplification. Registered in the HLE table of `os/win64/sync.c`.
- Found in: Unity game A (profile not published) (2026-11-22, first run of the Windows host).

### Unity first probes a long list of kernel32 exports (those for which `GetProcAddress` returns 0)

- Symptom: with `X2_TRACE_PROC=1`, the exports Unity asks for by name at startup and **accepts as missing** are, in order: `InitOnceExecuteOnce`, `CreateEventExW`, `GetCurrentPackageId`, `GetTickCount64`, `GetFileInformationByHandleEx`, `SetFileInformationByHandle`, `GetSystemTimePreciseAsFileTime`, `InitializeConditionVariable`/`WakeConditionVariable`/`WakeAllConditionVariable`, `SleepConditionVariableCS/SRW`, `InitializeSRWLock`/`AcquireSRWLockExclusive`/`TryAcquireSRWLockExclusive`/`ReleaseSRWLockExclusive`, `CompareStringEx`, `GetLocaleInfoEx`, `LCMapStringEx`. At that point all returned 0.
- Cause (measured): the thread and string layers of UCRT and Unity probe for functions at run time and take a slow path or turn a feature off when one is missing; without `InitOnceExecuteOnce` the CRT's one-time initialization degrades, without `SleepConditionVariableSRW` Unity's thread pool uses another implementation.
- Handling: not a blocker (the process went on to the next missing instruction), but the most likely next problem on the startup path. Add them with Windows semantics, see the synchronization contract in `tests/abi`.
- Found in: Unity game A (profile not published) (2026-11-22).

### When a crash says only `abort()`: finding the instruction

- Symptom: `x2 crash: abort()`, with only registers and "recent dispatch targets", no text about a missing instruction.
- Cause (code reading): upstream defines `RECOMP_TODO(va, text)` as `abort()` (`#ifndef RECOMP_TODO` in `cpu64.h`) and prints nothing. The crash handler's `guest rip` is often a **tail jump block** (`jmp rax`), not the instruction with the TODO; here `rip=0x14284E6F0` was `jmp rax` and the real TODO was in the tail target `0x14101D1E0`.
- How to locate it (measured, no code change): search `build/<game>/modules/<module>/gen/recomp_funcs_*.c` for `void L_<tail target>(` and look at the `RECOMP_TODO` lines in that body (here `cmpxchg16b xmmword ptr [rip + ...]`).
- Found in: Unity game A (profile not published) (2026-11-22).

### Invalid handles left by missing optional facilities: the wait layer must not `abort()`

- Symptom: the unimplemented import `KERNEL32.dll!CreatePipe (rip 0x14180697c)`, then at once "waiting on a non-thread handle is not supported" → `abort()`; the guest rip is `0x1419e53b0` (a wait wrapper in UnityPlayer with `cmp eax, 0x102`), and the handle is `-1`.
- Cause (measured): `CreateProcessW`/`CreatePipe` are missing and return 0 in permissive mode, and the startup of Unity's crash handler passes `-1` to `WaitForSingleObject`. `h_WaitForSingleObject` knew only synchronization objects and guest threads and called `abort()` for anything else, where Windows returns `WAIT_FAILED` + `ERROR_INVALID_HANDLE`, for which the caller has an error branch.
- Fix (`os/win64/kernel32.c`): a handle that is neither goes to `wait_failed()`: sets `ERROR_INVALID_HANDLE`, returns `WAIT_FAILED` and prints the handle once. `WaitForMultipleObjects(waitAll = FALSE)` likewise. `abort` is left for real gaps in the semantics.
- Found in: Unity game A (profile not published) (2026-11-22, third run).

### Permissive mode returns `S_OK` without writing the output: IL2CPP uses a null pointer as a vtable

- Symptom: `0xc0000005` right after the unimplemented import `ole32.dll!CoGetContextToken`, guest rip `0x14335ab21`; the code is `call CoGetContextToken; test eax,eax; js <error branch>; mov rcx,[rsp+0x48]; mov rax,[rcx]; call [rax]`, with `rcx` 0, so `call [rax]` reaches the dispatcher with a null target.
- Cause (measured): permissive mode returns 0 for unknown imports, and for `CoGetContextToken` 0 is `S_OK`; the token was never written, the caller went on as if it had succeeded and dereferenced it as an interface pointer. The dispatcher's `emulate_return_stub` then looked at the bytes at target `0`: `rd8(0)` was caught by the null guard, `rd8(1)` crashed the host, which disguised the problem as "access violation at host address 0x1".
- Fix: `os/win64/ole32.c` implements `CoGetContextToken`, writing token = 0 and returning `CO_E_NOTINITIALIZED` (`0x800401F0`), so the caller takes its error branch; `emulate_return_stub` in `runtime/pcrecomp/x2_pcrecomp.c` first requires the target to lie in a loaded module (`x2_rt_module_base`), and null or wild function pointers go to `x2_unresolved_hook`, which reports "no executable target". Added in the same batch: `CoTaskMemAlloc/Realloc/Free`, `bcrypt!BCryptGenRandom`, `OpenProcessToken` (fails with `ERROR_ACCESS_DENIED`).
- Found in: Unity game A (profile not published) (2026-11-22, fourth run).

### IL2CPP initialization needs `GetFileInformationByHandleEx` after opening `global-metadata.dat`

- Symptom: after printing its `[UnityMemory]` configuration Unity shows `MessageBox [Fatal error] Failed to initialize IL2CPP` and calls `ExitProcess(1)`; with `X2_TRACE_FILES=1`, `global-metadata.dat` is an `asset hit` and opened, followed by the unimplemented import `KERNEL32.dll!GetFileInformationByHandleEx (rip 0x1432e6415)`.
- Cause (measured): `il2cpp_init` gets the length with `GetFileInformationByHandleEx(h, FileStandardInfo, buf, 24)`; the missing import returned 0 and initialization failed. The disassembly confirms `r9d=0x18`, `edx=1` (FileStandardInfo) at the call.
- Fix (`os/win64/files.c`): `FileBasicInfo` (40 bytes, attributes 0x80, 0x10 for a directory), `FileStandardInfo` (24 bytes, `AllocationSize`/`EndOfFile` from `file_size()`, directory flag) and `FileAttributeTagInfo` (8 bytes); too small a buffer returns `ERROR_INSUFFICIENT_BUFFER`, other classes report an explicit error.
- Found in: Unity game A (profile not published) (2026-11-22, fifth run).

### Display enumeration: missing W/CCD APIs returning 0 taken for success, with counts never initialized

- Symptom: run 10, `0xc0000005` at a host address, guest rip `0x1420C873B` (UnityPlayer's display initialization); before it the log has allocations of tens of GB such as `VirtualAlloc: addr=0 size=0xdeffff000` and `addr=0x28eb0001000 size=0xddbb53000`, and the unimplemented imports `USER32!GetDisplayConfigBufferSizes / QueryDisplayConfig / GetMonitorInfoW / EnumDisplaySettingsW`.
- Cause (measured, disassembly of `0x1420C86C0`): `GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS=2, &numPath, &numMode)` returns a `LONG`, and 0 is `ERROR_SUCCESS`; the permissive import returned 0 without writing the counts, so uninitialized counts were used to allocate and walk `DISPLAYCONFIG_PATH_INFO` (72 bytes each), whose `sourceInfo.modeInfoIdx` (path +0xc) and `targetInfo.modeInfoIdx` (+0x20) index `DISPLAYCONFIG_MODE_INFO` (64 bytes each): wild pointers. `EnumDisplaySettingsW` did not write `DEVMODEW` either, and the caller took old stack contents for resolution and refresh rate.
- Fix (`os/win64/user32.c`): a model with one display. `GetDisplayConfigBufferSizes` writes 1 path / 2 modes; `QueryDisplayConfig` fills a source mode (size from `x2_gfx_display()`, `position` 0,0) and a target mode (`vSyncFreq` = refresh rate) with `path[0].sourceInfo.modeInfoIdx=0`, `targetInfo.modeInfoIdx=1`, so the two allocations are 72 and 128 bytes; `GetMonitorInfoW` follows `MONITORINFOEXW` (cbSize 0x68, `szDevice` in UTF-16); `EnumDisplaySettingsW` the offsets of `DEVMODEW` (dmSize@68, dmFields@72, dmBitsPerPel@168, dmPelsWidth@172, dmPelsHeight@176, dmDisplayFrequency@184); `EnumDisplayMonitors` calls back once synchronously with `x2_guest_call` (the RECT in a temporary stack slot above the shadow space); `EnumDisplayDevicesA` reports the primary display; `DisplayConfigGetDeviceInfo` supports only device names, whose offset is derived as `size-64` / `size-192` so as not to depend on a 20- or 24-byte header; `MonitorFromPoint/Rect` return `X2_HMONITOR_PRIMARY`.
- Lesson: for an import returning `LONG`/`HRESULT`, permissive mode's 0 means success, so implement it or return a nonzero error; for one returning `BOOL`, 0 is failure, which is the safe default.
- Found in: Unity game A (profile not published) (2026-11-22, tenth run).

### .NET's System.IO uses `\?\C:\…` paths, which the path mapping rejected as UNC

- Symptom: Unity's log has `DirectoryNotFoundException: Could not find a part of the path '…\Mod\Player'`, `at System.IO.FileSystem.CreateDirectory`; `X2_TRACE_FILES=1` shows `CreateDirectory '\?\C:\x2\work\…\Mod'`.
- Cause (measured): IL2CPP's class library (the corefx implementation) adds the extended-length prefix `\?\` to paths for Win32. `map_path_root` rejected everything starting with `\` as UNC, and `CreateDirectoryW` returned `ERROR_PATH_NOT_FOUND`. On Windows `\?\C:\x` and `C:\x` are the same file; the prefix only skips length limits and normalization.
- Fix (`map_path_root` in `os/win64/files.c`): `\?\<drive>:` is handled as an ordinary path without the prefix; `\?\UNC\…` is still rejected. It applies to every file API that goes through `map_path`/`map_path_root`.
- Found in: Unity game A (profile not published) (2026-11-24).

### System random numbers had a fixed seed: the same GUIDs on every run

- Symptom: `System.IO.IOException: Could not create file "C:\x2\work\CASESENSITIVETEST03bad5e6…". File already exists.`, with the same file name on every run.
- Cause (measured): `RtlGenRandom`/`CryptGenRandom`/`BCryptGenRandom`/`CryptSignHash` shared one xorshift with a fixed seed (`os/win64/misc.c`), so `Guid.NewGuid` repeated itself; IL2CPP's check for case sensitivity at startup (`CREATE_NEW` of a file `CASESENSITIVETEST<guid>`) met the file left by the previous run.
- Fix: the host's system random source (Windows `BCryptGenRandom(BCRYPT_USE_SYSTEM_PREFERRED_RNG)`, Apple `arc4random_buf`, otherwise `getentropy`).
- Found in: Unity game A (profile not published) (2026-11-24).

### `FILE_FLAG_DELETE_ON_CLOSE` missing: temporary files stay in the working directory

- Symptom: the test file of the previous item stays behind after every run.
- Cause (measured): .NET creates it with `FileOptions.DeleteOnClose` (`0x04000000` in `CreateFileW`'s `dwFlagsAndAttributes`) and relies on closing the handle to delete it; `CreateFileW` ignored the flag.
- Fix (`os/win64/files.c`): the host path is recorded when opening (`g_file_unlink`) and deleted after `CloseHandle`.
- Found in: Unity game A (profile not published) (2026-11-24).

### `HeapReAlloc(HEAP_REALLOC_IN_PLACE_ONLY)` called `abort()`

- Symptom: `HeapReAlloc(HEAP_REALLOC_IN_PLACE_ONLY)` reported as unsupported by `x2 kernel32`, then `abort()`, while loading resources.
- Cause: flag `0x10` means the block must not move, which the old implementation did not handle. Windows resizes in place if it can and otherwise returns NULL + `ERROR_NOT_ENOUGH_MEMORY` with the block unchanged, and the caller finds another way.
- Fix (`os/win64/kernel32_base.c`): resizes in place when shrinking or when the host allocator's block is large enough anyway (`_msize`/`malloc_size`/`malloc_usable_size`; with `HEAP_ZERO_MEMORY` the added part is cleared), otherwise fails as agreed.
- Found in: Unity game A (profile not published) (2026-11-24).

### Directory handles could not list; without `GlobalAlloc` .NET's directory buffer is NULL

- Symptom: first `DirectoryNotFoundException: '…\Mod\Localize'`, `at System.IO.Enumeration.FileSystemEnumerator.CreateDirectoryHandle` (the directory exists only in the read-only input tree); once that worked, the host crashed writing address `0x20`, `NtQueryDirectoryFile h=0x200c … buf=0 len=4096 class=2`.
- Cause (measured): (1) `CreateFileW` looked for directories only in the working directory and accepted directory handles only with `access == 0`, while `FileSystemEnumerator` opens with `FILE_LIST_DIRECTORY` (0x1); (2) the host had no way to list by handle (`NtQueryDirectoryFile`, the directory classes of `GetFileInformationByHandleEx`); (3) the buffer comes from `Marshal.AllocHGlobal` → `GlobalAlloc`, which was missing and returned 0 in permissive mode, so it was NULL.
- Fix (`os/win64/files.c`, `kernel32_base.c`): directories are recognized in both roots, those in the read-only input tree refuse write/delete/change access; at its first query a directory handle lists both roots merged (with `.`/`..`), `CloseHandle` frees the list, restart makes it anew. `NtQueryDirectoryFile` supports classes 1/2/37 (`FILE_DIRECTORY_INFORMATION`/`FILE_FULL_DIR_INFORMATION`/`FILE_ID_BOTH_DIR_INFORMATION`, names at @64/@68/@104, entries aligned to 8 bytes, `IO_STATUS_BLOCK.Information` = bytes written, `STATUS_NO_MORE_FILES` at the end, `STATUS_BUFFER_OVERFLOW` when it does not fit), `GetFileInformationByHandleEx` 10/11/14/15. `GlobalAlloc/Free/ReAlloc/Size/Lock/Unlock/Handle` share the process heap's allocator; a movable block's handle is its pointer too.
- Found in: Unity game A (profile not published) (2026-11-24).

### Small imports added in the same batch (Unity game A, 2026-11-24)

`GetLongPathNameW` (the path must exist; no 8.3 names, returned as it is), `GetEnvironmentVariableW` (same environment block as the A version, `ERROR_ENVVAR_NOT_FOUND` when missing), `SetThreadErrorMode` (per thread, writes the old value back), `RtlCaptureStackBackTrace` (reports 0 frames), `GetUserDefaultLocaleName` ("en-US", consistent with 0x409 of `GetUserDefaultLCID`), `SetDllDirectoryW` (the loader does not search directories; returns success), `SwitchToThread` (host yield).

### Diagnostics: class name and message of IL2CPP managed exceptions (`X2_DIAG_IL2CPP_EX=1`)

- Purpose: when the log says only `C++ exception type .?AUIl2CppExceptionWrapper@@`, it does not show which C# exception it is. With this switch `RaiseException` also prints `x2 il2cpp: <namespace>.<class>: <message>`. The layout is that of IL2CPP in Unity 2021/2022 (see the comment in `os/win64/kernel32_base.c`); check it first for other versions.
- Also: import stubs among the "recent dispatch targets" of a crash report are shown as `DLL!function`; `X2_TRACE_FILES` now records the arguments of `CreateDirectory`, `DeleteFile` and directory queries; `build.py run --seconds N` of a profile sets the observation time.

### MSVC's `stat` has a 32-bit file size: files above 2 GB reported as missing

- Symptom: Unity game B's log says `No GlobalGameManagers file was found at C:/x2/work/<Game>_Data, quitting player!` and shows `Failed to initialize player`; in `X2_TRACE_FILES` it queries the attributes of `data.unity3d`, then looks for `globalgamemanagers` and never opens `data.unity3d`.
- Cause (measured): this game packs its resources into one `data.unity3d` of 3.14 GB. The Windows host's `files.c` used `stat()`, which is `_stat64i32` under MSVC (32-bit size) and fails with `EOVERFLOW` above 2 GB, so `GetFileAttributesExW` returned `ERROR_FILE_NOT_FOUND`. iOS (64-bit `off_t`) is not affected.
- Fix: the Windows branch of `os/win64/files.c` maps `stat`/`fstat` to `_stat64`/`_fstat64`.
- Found in: Unity game B (profile not published) (2026-11-24).

### OLEAUT32 imported by ordinal; `SysAllocString` returning NULL makes `_bstr_t` throw `_com_error`

- Symptom: `C++ exception type .?AV_com_error@@` after the unimplemented import `OLEAUT32.dll!#2`, then a host access violation.
- Cause (measured): UnityPlayer 2021.3 imports OLEAUT32 by ordinal (#2/#6/#8/#9/#12), while the host had registered `SysAllocString`/`SysFreeString` only by name; permissive mode returned 0, and `_bstr_t` takes NULL for a failed allocation and throws `_com_error`.
- Fix (`os/win64/ole32.c`): ordinal aliases #2 SysAllocString, #6 SysFreeString, #7 SysStringLen, #8 VariantInit, #9 VariantClear, #12 VariantChangeType; new `SysStringLen`, `VariantInit/Clear` (frees a BSTR, releases an interface) and `VariantChangeType` (between integer types and integer ↔ decimal BSTR, otherwise `DISP_E_TYPEMISMATCH`). GameAssembly also imports the SafeArray functions by ordinal (#15 to #24, #77); no call seen, not implemented.
- Found in: Unity game B (profile not published) (2026-11-24).

### `TryEnterCriticalSection` and `SleepEx` missing: spinning after the first frame

- Symptom: Unity game B delivers frame 1 and then none for 240 seconds; the last log line is the unimplemented import `KERNEL32.dll!TryEnterCriticalSection`.
- Cause: permissive mode's 0 means "not acquired" for `TryEnterCriticalSection`, so the caller retries forever; for `SleepEx` it means "returned at once", so waiting becomes busy waiting.
- Fix: `TryEnterCriticalSection` uses the host's `TryEnterCriticalSection`/`pthread_mutex_trylock` (the same recursive lock as `EnterCriticalSection`); `SleepEx` equals `Sleep` (no APC delivery, so alertable never wakes early). The game then reaches its scripts (next blocker: the CRIWARE plugin DLL was not loaded).
- Found in: Unity game B (profile not published) (2026-11-24).

### On iOS `ResumeThread`/`SuspendThread`/thread handle duplication/`GetThreadContext` existed only for Windows: Unity's startup hangs and the GC cannot stop the world

- Symptom 1: a Unity game stays black on iOS, `x2_stderr.txt` ends after a few 512 MB reservations, no crash report. Samples of `X2_HOST_PROFILE=1`: the guest main thread is in `WaitForSingleObject`, another guest thread loops on `nanosleep` in the host's `guest_thread()` (waiting for the `CREATE_SUSPENDED` count to reach zero).
- Cause 1 (code reading): `ResumeThread`/`SuspendThread` in `os/win64/kernel32.c` were entirely inside `#ifdef _WIN32` and returned -1 (`ERROR_INVALID_HANDLE`) on iOS, so a thread created suspended never started. The same game runs on the Windows host, so only the device showed it.
- Symptom 2 (after fixing 1): `MessageBox [Fatal error in GC] SuspendThread loop failed` repeating forever (more than ten million log lines in two minutes).
- Cause 2: Boehm registers a thread with `DuplicateHandle(GetCurrentProcess(), GetCurrentThread())`, and `x2_win64_dup_thread` returned 0 outside Windows, so the later `SuspendThread` got an invalid handle. `GetThreadContext`, called after suspending, was also missing on iOS.
- Fix: for a suspended thread that has not started only the guest count changes (all platforms); a running one uses Mach's `thread_suspend`/`thread_resume` on Apple (`thread_info` gives the previous count). A duplicated thread handle on POSIX is registered with its `pthread_t` and that thread's guest CPU, and removed by `CloseHandle`. `GetThreadContext` now fills the x64 `CONTEXT` from the target thread's guest CPU structure on all platforms (registers @0x78..0xF0, Rip @0xF8) and reports the lowest address of its guest stack as `Rsp` (stack ranges registered by `x2_rt_init_cpu`, queried with `x2_rt_cpu_stack`), so that Boehm scans the whole stack: when a thread stops in the middle of a translated function, the rsp in the structure is old, and scanning from it would miss the innermost frames.
- Known risk (not solved): the GC does not see pointers that live only in host registers or in a translated function's local CPU copy and have not been written back to the guest CPU structure or stack; they may be collected wrongly. Look here first if managed objects are damaged at random.
- Found in: Unity game A (2026-11-24, measured on iOS; that profile was deleted later). Afterwards the Windows host still ran normally for 180 seconds (4,800 frames).

### `LoadLibrary("name")` without an extension: the extra module is not matched

- Symptom: with `cri_ware_unity.dll` added as an extra module of Unity game B, scripts still throw `DllNotFoundException: Unable to load DLL 'cri_ware_unity'`.
- Cause (code reading): IL2CPP's P/Invoke calls `LoadLibrary` with the bare name from `DllImport`; `x2_rt_module_handle` compared file names exactly. Windows appends `.dll` when a file name has no extension (a trailing `.` means there really is none).
- Fix (`runtime/pcrecomp/x2_pcrecomp.c`): the extension is added by this rule before comparing. Extra modules may now lie in subdirectories of the installation (the profile gives a relative path; the build script names directories by the file name and registers the module by its backslash path).
- Found in: Unity game B (profile not published) (2026-11-24).

### Shared mode of `SleepConditionVariableSRW` failed outright

- Cause (code reading): with nonzero `flags` (`CONDITION_VARIABLE_LOCKMODE_SHARED`) it returned `ERROR_INVALID_PARAMETER`, which turns the caller's wait loop into spinning.
- Fix: the Windows host passes the flags to the system function; POSIX releases the lock as shared, waits, and takes it again as shared. It did not cause Unity game B's stall (which remained), but the semantics have to be right.
- Diagnostic switch: `X2_GUEST_ENV=NAME=VALUE;…` adds variables to the guest's environment block (e.g. `GC_DONT_GC=1` turns Boehm's collection off; Unity game B still stalled with it, so roots missed by the GC are not the main cause).
- Found in: Unity game B (profile not published) (2026-11-24).
