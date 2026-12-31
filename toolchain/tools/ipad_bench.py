"""One unattended benchmark run on the test iPad.

  [install + confirm CFBundleVersion] -> kill -> write Documents/x2_env.txt ->
  launch -> screenshots on schedule -> pull logs and x2_perf.csv -> kill ->
  summarize the last frames window

The game-specific part (environment lines, the input script that walks from
launch into a level, timings) lives in a profile JSON given with --config:

    {
      "bundle": "dev.example.app",
      "seconds": 360,              # total observation time after launch
      "window": 30,                # seconds of frame samples summarized at the end
      "shots": [120, 300, 350],    # screenshot times (seconds after launch)
      "env": ["X2_PERF_CAPTURE=1"],
      "files": [{"src": "build/x/save.dat", "dst": "/Documents/work/save.dat"}],
                                   # copied before every launch (e.g. the save), so runs start alike
      "script": ["5 pad start 0.2"],
      "repeat": [{"start": 60, "stop": 250, "every": 3, "step": "pad a 0.15"}]
    }

`script` entries are X2_INPUT_SCRIPT steps; `repeat` expands to one step every
`every` seconds in [start, stop).  Keys starting with "_" are comments.

Command-line --env lines are appended after the config's (later lines win only
where the app reads them in order; keep keys unique).

Example:
  <venv python> tools/ipad_bench.py --config profiles/<game>/bench.json --out build/<game>/bench/<name> \
      --install build/<game>/<signed IPA>
"""
import io
import argparse
import asyncio
import csv
import os
import plistlib
import re
import shutil
import statistics
import sys
import time
import json
import zipfile
from pathlib import Path

from PIL import Image

import ipad
from pymobiledevice3.services.house_arrest import HouseArrestService
from pymobiledevice3.services.installation_proxy import InstallationProxyService

# Seconds after launch to check that the guest image loaded (see main).
LOAD_CHECK_S = 20
LOGS = ("/Documents/x2_stdout.txt", "/Documents/x2_stderr.txt", "/Documents/x2_log.txt",
        "/Documents/x2_perf.csv", "/Documents/x2_threads.csv")


def ipa_version(ipa):
    with zipfile.ZipFile(ipa) as z:
        name = next(n for n in z.namelist() if re.match(r"Payload/[^/]+\.app/Info\.plist$", n))
        return plistlib.loads(z.read(name)).get("CFBundleVersion")


async def installed_version(bundle):
    t = await ipad.target()
    lockdown, keep = await ipad.open_lockdown(t)
    try:
        async with InstallationProxyService(lockdown) as proxy:
            apps = await proxy.get_apps(bundle_identifiers=[bundle])
        return (apps.get(bundle) or {}).get("CFBundleVersion")
    finally:
        await ipad.close_lockdown(lockdown, keep)


async def install(ipa, bundle, timeout):
    want = ipa_version(ipa)
    print(f"installing {Path(ipa).name} (CFBundleVersion {want})", flush=True)
    have = None
    for attempt in range(3):            # a Wi-Fi drop ends the transfer
        try:
            await asyncio.wait_for(ipad.install(ipa), timeout)
            wait = 60
        except Exception as exc:  # the install service often never answers; check the version instead
            print(f"install returned {exc.__class__.__name__}; checking version", flush=True)
            wait = 300 if isinstance(exc, asyncio.TimeoutError) else 60
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            try:
                have = await installed_version(bundle)
            except Exception:
                have = None
            if have == want:
                print(f"installed version {have}", flush=True)
                return
            await asyncio.sleep(10)
    raise SystemExit(f"install not confirmed: device has {have}, wanted {want}")


async def pull(bundle, path, seconds=60, tries=3):
    """ipad.pull, tried again when it hangs."""
    for k in range(tries):
        try:
            return await asyncio.wait_for(ipad.pull(bundle, path), seconds)
        except asyncio.TimeoutError:
            print(f"{path}: no answer in {seconds} s (try {k + 1} of {tries})", flush=True)
    raise SystemExit(f"{path}: cannot be read; nothing was changed on the device")


async def write_docs(bundle, remote, data):
    await write_files(bundle, [(remote, data)])


async def write_files(bundle, items):
    t = await ipad.target()
    lockdown, keep = await ipad.open_lockdown(t)
    try:
        async with await HouseArrestService.create(lockdown, bundle, documents_only=True) as afc:
            for remote, data in items:
                await afc.set_file_contents(remote, data)
    finally:
        await ipad.close_lockdown(lockdown, keep)


async def stop(bundle):
    """First writes the quit mark so that the app ends itself (file service only); without a response uses the developer channel, with some retries.
    Under full load the developer channel often times out in the handshake (measured 2026-11-29); relying on it alone would leave the game running and the device heating up."""
    try:
        if await ipad.quit_app(bundle):
            return "app exited (x2_quit)"
    except Exception as exc:
        print(f"x2_quit failed ({exc.__class__.__name__})", flush=True)
    for attempt in range(3):
        try:
            pid = await asyncio.wait_for(ipad.kill(bundle), 120)
            return "app killed" if pid else "app was not running"
        except Exception as exc:
            print(f"kill attempt {attempt + 1} failed ({exc.__class__.__name__})", flush=True)
            await asyncio.sleep(15)
    return "app NOT stopped: close it on the device"


def build_script(cfg):
    steps = list(cfg.get("script", []))
    for r in cfg.get("repeat", []):
        t = float(r["start"])
        while t < float(r["stop"]):
            steps.append(f"{t:g} {r['step']}")
            t += float(r["every"])
    return "; ".join(steps)


def pct(values, p):
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))] if s else 0.0


def summarize(out, window):
    lines = []
    text = ""
    for name in ("x2_stderr.txt", "x2_stdout.txt", "x2_log.txt"):
        p = out / name
        if p.exists():
            text += p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"device ok.*?\(t=([\d.]+)s\)", text)
    if m:
        lines.append(f"device ok at t={m.group(1)}s")
    frames = [(int(a), float(b)) for a, b in re.findall(r"Present frame (\d+).*?\(t=([\d.]+)s\)", text)]
    if frames:
        lines.append(f"last present line: frame {frames[-1][0]} at t={frames[-1][1]}s")
    for marker in ("x2 crash", "abort", "terminate", "x2_app_entry returned", "Assertion", "failed assertion"):
        if marker in text:
            lines.append(f"marker: {marker}")
    perf = out / "x2_perf.csv"
    if perf.exists():
        with perf.open(newline="") as f:
            rows = list(csv.DictReader(f))
        if rows:
            end = int(rows[-1]["present_ns"])
            win = [r for r in rows if end - int(r["present_ns"]) <= window * 1e9]
            ms = [float(r["frame_ms"]) for r in win]
            span = (end - int(win[0]["present_ns"])) / 1e9 if len(win) > 1 else 0

            def avg(k):
                return statistics.fmean(float(r[k]) for r in win)
            lines.append(f"frames total {len(rows)}; window {len(win)} frames over {span:.1f}s")
            if span:
                lines.append(f"  fps {(len(win) - 1) / span:.2f}  p50 {pct(ms, 50):.1f} ms  p95 {pct(ms, 95):.1f} ms")
            for k in ("draws", "skipped", "replay_ms", "upload_ms", "gpu_ms", "cpu_cores"):
                if k in win[0]:
                    lines.append(f"  {k} {avg(k):.2f}")
            waits = [k for k in win[0] if k.endswith("_wait_ms")]
            lines.append("  waits " + " ".join(f"{k[:-8]}={avg(k):.2f}" for k in waits))
    report = "\n".join(lines)
    (out / "summary.txt").write_text(report + "\n", encoding="utf-8")
    print("== summary ==\n" + report)


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="the bench JSON in the profile")
    ap.add_argument("--out", required=True, help="output directory, under build/<game>/")
    ap.add_argument("--install", help="signed IPA; when given, install it first and confirm by CFBundleVersion")
    ap.add_argument("--install-timeout", type=float, default=600)
    ap.add_argument("--env", action="append", default=[], help="an extra KEY=VALUE")
    ap.add_argument("--accept-device-files", action="store_true", help="if an interrupted run did not restore its files, take those now on the device as the right ones")
    ap.add_argument("--pull", action="append", default=[], help="an extra device file to fetch at the end (such as /Documents/x2_peek.bin)")
    ap.add_argument("--seconds", type=float, help="override the observation time in the configuration")
    ap.add_argument("--keep-running", action="store_true")
    ap.add_argument("--host", help="give the iPad's IP directly over Wi-Fi")
    ap.add_argument("--cool", type=float, default=0,
                    help="let the device idle this many seconds (app ended) before starting, to lessen the effect of the previous run's heat")
    ap.add_argument("--force", action="store_true", help="measure even if the app is running (not by default: somebody may be playing)")
    ap.add_argument("--no-shots", action="store_true", help="take no screenshots")
    a = ap.parse_args()
    if a.host:
        os.environ["X2_IPAD_HOST"] = a.host
    cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))
    bundle = cfg["bundle"]
    seconds = a.seconds or float(cfg.get("seconds", 300))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    # The app already running means someone may be playing by hand: leave it.
    # iOS also prewarms an app in the background seconds after it quit
    # (2026-12-25: new pid, home screen showing).  Such a process has not
    # reached our code, so the log still ends with the last run's exit line,
    # or it was suspended just after emptying the log.
    pid = await ipad.running(bundle)
    if pid:
        try:
            tail = (await pull(bundle, "/Documents/x2_stderr.txt"))[-4000:].decode("utf-8", "replace")
        except Exception:
            tail = "?"
        # main() empties the log first, so an end line of the last run (a quit or
        # a crash report) still in it means main() has not run.
        if not tail or "x2_quit found; exiting" in tail or "x2 crash: " in tail:
            print(f"pid {pid} is a prewarmed process (log empty or ends with the previous exit or crash)", flush=True)
            pid = 0
    if pid and not a.force:
        print(f"{bundle} is already running (pid {pid}); not measured. Close it or pass --force.")
        return 3
    # What the run overwrites is put back afterwards: a save made by hand since
    # the fixture was taken must survive the benchmark.  A copy stays in --out.
    # A run that died in between left its own autosave on the device; taking
    # that for the player's save would put it back after every later run.
    pending = out.parent / "restore_pending"
    if pending.exists():
        # The run may have died before it changed anything, or the files were put back by hand.
        rows = [line.split(" -> ") for line in pending.read_text(encoding="utf-8").splitlines() if " -> " in line]
        same = bool(rows)
        for kept, dst in rows:
            same = same and Path(kept).exists() and await pull(bundle, dst) == Path(kept).read_bytes()
        if same:
            print("the device already has the files an earlier run had to put back", flush=True)
            pending.unlink()
    if pending.exists() and not a.accept_device_files:
        print(f"an earlier run did not put the device's files back; the originals are in:\n{pending.read_text(encoding='utf-8')}"
              f"Restore them (or pass --accept-device-files to keep what the device has now), then delete {pending}.")
        return 4
    before = []
    for f in cfg.get("files", []):
        try:
            data = await pull(bundle, f["dst"])
        except Exception as exc:
            print(f"{f['dst']}: not read before the run ({exc.__class__.__name__}); the fixture will be left there")
            data = Path(f["src"]).read_bytes()
        else:
            if data != Path(f["src"]).read_bytes():
                keep = out / "device_before"
                keep.mkdir(exist_ok=True)
                (keep / f["dst"].rsplit("/", 1)[-1]).write_bytes(data)
                print(f"{f['dst']}: differs from the fixture; copy kept in {keep}", flush=True)
        before.append((f["dst"], data))
    if before:
        for dst, data in before:
            keep = out / "device_before" / dst.rsplit("/", 1)[-1]
            keep.parent.mkdir(exist_ok=True)
            keep.write_bytes(data)

    if a.install:
        await install(a.install, bundle, a.install_timeout)
    print(await stop(bundle), flush=True)
    # Touches would steer the game: X2_TOUCH_LOCK=0 in --env lets them through.
    env = ["X2_TOUCH_LOCK=1"] + list(cfg.get("env", [])) + a.env
    shots = [] if a.no_shots else sorted(int(s) for s in cfg.get("shots", []))
    if shots:                           # the app saves them itself (x2_metal.m, save_shot)
        env.append("X2_SHOT=" + ",".join(map(str, shots)))
    script = build_script(cfg)
    if script:
        env.append("X2_INPUT_SCRIPT=" + script)
    await write_docs(bundle, "/Documents/x2_env.txt", ("\n".join(env) + "\n").encode())
    (out / "x2_env.txt").write_text("\n".join(env) + "\n", encoding="utf-8")
    if a.cool > 0:
        # Idle on the shell's settings page: the game does not start, the GPU
        # is idle, and the app keeps the screen on (idleTimerDisabled) -- with
        # the app closed the iPad locked and dropped off Wi-Fi (2026-11-29).
        print(f"cooling {a.cool:.0f}s on the settings page", flush=True)
        await write_docs(bundle, "/Documents/x2_env.txt", b"X2_LAUNCHER=1\n")
        await ipad.launch(bundle)
        await asyncio.sleep(a.cool)
        print(await stop(bundle), flush=True)
        await write_docs(bundle, "/Documents/x2_env.txt", ("\n".join(env) + "\n").encode())

    fixture = [(f["dst"], Path(f["src"]).read_bytes()) for f in cfg.get("files", [])]
    if fixture:
        pending.write_text("".join(f"{out / 'device_before' / d.rsplit('/', 1)[-1]} -> {d}\n" for d, _ in before), encoding="utf-8")
        await write_files(bundle, fixture)
        print(f"restored {len(fixture)} files", flush=True)

    # A launch can fail to map the guest image at its preferred base (an
    # allocation made before the host's reservation constructor sits in the
    # range; docs/reference/cpu.md "On the iPad the guest image cannot be mapped at its preferred base").
    # That launch measures nothing: detect it early and launch again.
    for attempt in range(3):
        pid = await ipad.launch(bundle)
        t0 = time.monotonic()
        await asyncio.sleep(LOAD_CHECK_S)
        try:
            early = (await ipad.pull(bundle, "/Documents/x2_stderr.txt")).decode("utf-8", "replace")
        except Exception:
            early = ""
        if "load failed" not in early:
            break
        line = next((l for l in early.splitlines() if "load failed" in l), "")
        print(f"launch {attempt + 1}: guest image did not load ({line.strip()}); relaunching", flush=True)
        await ipad.kill(bundle)
    print(f"launched pid={pid}; observing {seconds:.0f}s", flush=True)
    await asyncio.sleep(max(0.0, seconds - (time.monotonic() - t0)))

    # The host sampling profile (X2_HOST_PROFILE=1) only when this run wrote it.
    logs = LOGS + (("/Documents/x2_host_profile.txt",) if "X2_HOST_PROFILE=1" in env else ())
    if "X2_THREAD_COUNTS=1" not in env:
        logs = tuple(x for x in logs if not x.endswith("/x2_threads.csv"))
    kinds = ("_made", "_ui", "") if "X2_FRAME_INTERP=1" in env else ("",)
    logs += tuple(a.pull) + tuple(f"/Documents/x2_shot_{n}{k}.bmp" for n in shots for k in kinds)
    for remote in logs:
        name = remote.rsplit("/", 1)[-1]
        try:
            data = await ipad.pull(bundle, remote)
        except Exception as exc:
            print(f"{name}: pull failed ({exc.__class__.__name__})")
            continue
        if name.startswith("x2_shot_") and not name.endswith("_ui.bmp"):   # the UI layer keeps its alpha
            Image.open(io.BytesIO(data)).convert("RGB").save(out / f"{name[3:-4]}.png")
        else:
            (out / name).write_bytes(data)
        print(f"{name}: {len(data)} bytes")
    if not a.keep_running:
        print(await stop(bundle), flush=True)
        # A later launch from the home screen reads the same file: leave no
        # input script or profiler behind for someone playing by hand.
        try:
            await write_docs(bundle, "/Documents/x2_env.txt", b"")
            print("x2_env.txt cleared")
        except Exception as exc:
            print(f"x2_env.txt not cleared ({exc.__class__.__name__}); clear it before playing by hand")
        # The game autosaved during the run: put back what was there before.
        if before:
            try:
                for attempt in range(6):        # Wi-Fi drops for a few seconds now and then
                    try:
                        await write_files(bundle, before)
                        # A player's .bak was once left holding the fixture (2026-12-26): read back.
                        if any([await pull(bundle, dst) != data for dst, data in before]):
                            raise OSError("files differ after writing")
                        break
                    except Exception:
                        if attempt == 5:
                            raise
                        await asyncio.sleep(10)
                print(f"put back {len(before)} files as they were before the run")
                pending.unlink(missing_ok=True)
                if all(data == Path(f["src"]).read_bytes() for f, (_, data) in zip(cfg["files"], before)):
                    shutil.rmtree(out / "device_before", ignore_errors=True)     # the fixture itself: no copy needed
            except Exception as exc:
                print(f"files not restored after the run ({exc.__class__.__name__}); restore them before playing by hand")
    summarize(out, float(cfg.get("window", 30)))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(asyncio.run(main()))
