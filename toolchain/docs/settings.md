# Settings

Before the game starts, a settings screen lists the settings this app supports; tap **Play** (or **Play** at the top right) to start the game. The settings are in the groups **Display**, **Graphics** (only some games), **Controls** and **Performance**, all on one screen; switches and segmented choices change in place, with no second-level screens.

- [Tested defaults](#tested-defaults)
- [Display](#display): [Performance overlay](#performance-overlay), [Show status bar](#show-status-bar)
- [Graphics](#graphics): the game's own graphics settings
- [Controls](#controls): [Touch controls](#touch-controls)
- [Performance](#performance): [Frame rate limit](#frame-rate-limit), [Upscaling](#upscaling), [Sound](#sound), [Reset to tested defaults](#reset-to-tested-defaults)
- [In-game menu](#in-game-menu)
- [Settings in a file](#settings-in-a-file)
- [For developers: where the settings list comes from](#for-developers-where-the-settings-list-comes-from)

## Tested defaults

Each game comes with the settings it was tested with: the defaults of the generic settings are in `host/settings.tsv`, and a game can change them in `[shell.defaults]` of its own profile; those are the values the settings screen shows the first time.

When you change a setting and tap Play, the app remembers your choice, also when a later build ships other defaults. A setting you never changed is not stored and follows the defaults of the build you have, so better settings found for a newer build reach you without doing anything.

## Display

### Performance overlay

Off by default. On shows a small panel at the top right: frame rate, frame times (P50/P95), a curve of the last two seconds' frame times (the two reference lines are 60 and 30 fps), GPU time per frame, CPU use (in cores), memory use (what iOS counts for this app) and the size of the Metal resources in it (textures, buffers). The panel takes no touches. During play it can be switched from the [in-game menu](#in-game-menu); nothing is sampled while it is off.

### Show status bar

Off by default: the game is full screen, with the status bar and the home indicator hidden. On shows the time, battery and so on.

## Graphics

The game's own graphics options (resolution, textures, shadows and so on). The shell writes them to the game's configuration file before the game starts, so the game reads what is chosen here. Which options and levels exist is up to each game's profile, see the game's notes (Game A: profiles/game-a/README.md).

- The shell is in charge of these options: values changed in the game's own graphics menu are replaced by the settings screen's at the next start; to change them for good, use the settings screen.
- The tested defaults are the settings used for testing on the device. A game can give another set of defaults by device memory (`[[shell.device]]` in the profile, for devices up to `max_memory_gb`), for example the lowest graphics on a 4 GB phone; options you have changed keep your choice.

## Controls

### Touch controls

**On-screen buttons** (the default) lays an Xbox-style set of controls over the picture: left and right sticks, D-pad, ABXY, bumpers and triggers; dragging on empty space outside the controls works as the right stick. **System virtual controller** uses the virtual game controller built into iOS. **Off** shows no touch controls. While a physical controller is connected the touch controls hide themselves, and they come back when it disconnects.

## Performance

### Frame rate limit

No limit by default: the game shows frames as fast as it draws them (up to the display's refresh rate). With **30**, **45** or **60** the frames are more even, and it uses less power and heats up less; a limit the game does not reach has no effect. The limit counts the frames the game itself draws; with frame interpolation the screen shows twice as many (45 → 90). On a 120 Hz display every frame at 30 and 60 stays equally long; 120 is not a multiple of 45, so each frame stays for 2 or 3 refreshes, 45 on average.

### Upscaling

Off by default. When the render resolution is lower than the screen, MetalFX enlarges the whole picture (including the UI) to the screen's pixels instead of the system's plain stretching. The render resolution is chosen in the Graphics group.

### Sound

On by default. Off creates no audio output, which is useful as a comparison when tracking down a problem.

### Reset to tested defaults

Sets every setting back to its tested default; after you tap Play, the choices remembered before are cleared and the build's defaults apply from then on. Settings fixed by `x2_env.txt` are not affected.

## In-game menu

The **⋯** button at the top left opens a menu:

- **Performance overlay**: switches the [performance overlay](#performance-overlay).
- **Touch controls**: hides or shows the on-screen buttons; while hidden, touches act as keyboard and mouse (dragging on the left is W/A/S/D, dragging elsewhere moves the mouse, a tap is the left button). Not available while a controller is connected.
- **Esc key**: presses Esc once (games played with keyboard and mouse open their menu with it).

Changes in the menu apply only to this run; the next start uses the settings screen's choices again.

## Settings in a file

A line `KEY=VALUE` in `Documents/x2_env.txt` (in the Files app, under the app's name) sets that setting. The settings screen shows it greyed out and unchangeable, and the file's value wins over your choice and the default. Close the app fully and open it again after editing the file.

| Setting | Variable | Values |
|---|---|---|
| Performance overlay | `X2_PERF_OVERLAY` | `1` shown, `0` hidden |
| Show status bar | `X2_STATUS_BAR` | `1`, `0` |
| Touch controls | `X2_VIRTUAL_PAD` | `1` on-screen buttons, `gc` system virtual controller, `0` off |
| Frame rate limit | `X2_FPS_LIMIT` | `0` none, `30`, `45`, `60` |
| Upscaling | `X2_UPSCALE` | `1` on, `0` off |
| Sound | `X2_AUDIO_BACKEND` | `coreaudio`, `none` |
| Skip the settings screen | `X2_LAUNCHER` | `0`: start the game at once with the remembered choices |
| Ignore remembered choices | `X2_SAVED_CHOICES` | `0`: start from the tested defaults (for automated benchmarks; see `profiles/<game>/bench.json`); the remembered choices stay as they are |

Diagnostic switches (`X2_GPU_PASS_PROFILE`, `X2_PERF_CAPTURE` and others) do not appear on the settings screen; they can only be written into this file.

## For developers: where the settings list comes from

When an IPA is built, `tools/shell_settings.py` merges `host/settings.tsv` (generic settings, with no game-specific cases) and the `[shell]` table of the game's profile into `x2/launcher.json` in the app package; the host's settings screen (`host/ios/x2_launcher.m`) reads only that list and knows no particular game. A profile can:

```toml
[shell.defaults]          # change the tested defaults of generic settings
X2_PERF_OVERLAY = "1"

[[shell.setting]]         # add a setting of this game's own
variable = "X2_EXAMPLE"
kind = "choice"           # toggle (values "<on>/<off>"), choice ("value=label,..."), range ("low:high:step")
values = "0=Off,1=On"
default = "0"
section = "Display"
label = "Example"
note = "the line shown under the name on the settings screen"
```

Every setting ends up as an environment variable set before the game starts and read by the host or the runtime (those set in `x2_env.txt` work the same way, so automated benchmarks can choose the graphics with it).

Settings can also go into the game's own configuration file: the profile declares the file with `[[shell.file]]`, and a setting gets `file` and `keys`. When you tap Play, the shell changes the matching elements of the file and leaves everything else; a file that does not exist or has the wrong format is created from `template`.

```toml
[[shell.file]]
id = "graphics"
path = "work/AppData/Roaming/<game>/<file>.xml"   # relative to Documents (the guest's %APPDATA% is work/AppData/Roaming)
encoding = "utf-16le"     # or utf-8
root = "config"           # root element; the file is <header>CRLF<root><name>value</name>CRLF...</root>CRLF
header = '<?xml version="1.0" encoding="UTF-16" ?>'
template = [["Width", "1920"], ["Height", "1080"], ["Preset", "CUSTOM"]]   # all elements, in file order
set = { Preset = "CUSTOM" }                       # values written every time

[[shell.setting]]
variable = "X2_EXAMPLE_RESOLUTION"
kind = "choice"
values = "1280x720=720p,1920x1080=1080p"
default = "1920x1080"
section = "Graphics"
label = "Resolution"
file = "graphics"
keys = ["Width", "Height"]   # with several elements the value is split at x and written in order
```

`[shell.env]` of the profile holds fixed environment variables of the build (not shown on the settings screen, `x2_env.txt` can still override them). It hands game-specific constants to generic code, for example where frame interpolation finds motion vectors (see [graphics.md](reference/graphics.md#frame-interpolation-metalfx-x2_frame_interp)).

Settings that take effect by changing memory after the game has loaded its parameter tables are not done yet.
