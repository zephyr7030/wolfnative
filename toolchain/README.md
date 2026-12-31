# x2ios

**Offline static recompilation** of x86 / x86-64 PC games to iOS / iPadOS (arm64), as technical research. At build time the game's CPU code is translated to C and compiled into a signed arm64 Mach-O, so nothing is JIT-compiled at run time; the Windows APIs and Direct3D 11 the game uses are implemented natively on iOS (UIKit, Metal, Core Audio).

> **Disclaimer**: this repository holds technical documentation and this project's own source code only. It contains **no game files, game assets, files generated from game code, or app packages**. Reproducing the work requires a copy of the game you legally own. If you believe anything here infringes your rights, please open an issue; **it will be removed as soon as it is verified**. See [DISCLAIMER.md](DISCLAIMER.md).

## What this is

- A toolchain and runtime: x86-64 → C lifting (built on upstream [pcrecomp](https://github.com/sp00nznet/pcrecomp), referenced by a pinned commit plus our patches), a Win64 personality layer (PE loading, threads, files, exceptions), a Direct3D 11 → Metal backend (with an offline DXBC → MSL shader pipeline), and an iOS host (touch controls, game controllers, keyboard and mouse, sound, a settings screen).
- A growing knowledge base: every problem met is written up in [docs/reference](docs/reference/README.md) as symptom / cause / fix / found in, and every conclusion carries its level of evidence (measured / upstream's claim / inferred).
- Per-program data (`profiles/<name>/profile.toml`): build identity, modules and overrides. WolfNative generates it from the chosen program; none is included here.

**What this is not**: a universal "run any exe" emulator. Static recompilation has to be done game by game, and a program that requires Steam, is encrypted or uses another graphics API is not supported.

## Layout

| Path | Role |
|---|---|
| `tools/` | Offline tools: function catalog, lifting, shader pipeline, build and packaging, device tools, differential tests |
| `runtime/` | Target-side runtime (C): guest CPU state, memory, dispatch, diagnostics |
| `os/win64/` | Windows x64 personality layer: PE loading, TEB/PEB/TLS, Win32 API, SEH / C++ exceptions |
| `graphics/` | Direct3D 11 → Metal backend, offline shaders |
| `audio/` | Sound (DirectSound and others → Core Audio) |
| `host/ios/` | UIKit host: settings screen, touch controls, controllers, keyboard and mouse, performance overlay |
| `upstream/` | Pinned upstream versions (`upstream.lock.toml`) and our patches; `tools/upstream_sync.py` checks the sources out into `build/upstream/` |
| `tests/` | Instruction-semantics differential tests, calling convention / callback / exception contracts, runtime unit tests |
| `docs/` | `agents/` process handbook, `reference/` general mechanisms, `decisions/`, `failures/`, [settings](docs/settings.md) |

## Building

WolfNative drives `tools/program.py`, which can also be called directly:

```bash
python tools/new_profile.py <program.exe>       # check the program and write its profile
python tools/program.py <id> all --dir <program directory> --runtime <WolfNative runtime directory>
```

Every build product goes under `build/` (never committed).

## License

This project's own code and documentation are released under [GPL-3.0](LICENSE). Upstream and third-party code keeps its own license (see `upstream/upstream.lock.toml`); the parts needed for building are included under `build/upstream/` with their licenses. The one other bundled third-party file, `graphics/bcdec.h` (BC texture decoding, MIT / Unlicense dual license), keeps its original notice. All rights in the games themselves belong to their owners.
