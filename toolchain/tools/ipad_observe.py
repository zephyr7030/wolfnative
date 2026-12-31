"""Start an app on the test device and watch it for a while: process memory and CPU samples, screenshots, and its stdout/stderr.

Run it with the toolkit's pymobiledevice3 environment (see tools/ipad.py); USB and Wi-Fi both work.  An app that is already running is
restarted.  For the full automatic benchmark (saves, input scripts, statistics) use tools/ipad_bench.py.

  <python of the pymobiledevice3 environment> tools/ipad_observe.py <bundle id> <output directory> --seconds 60 \
      --env X2_GFX_TRACE=1 --screenshot --shots 30,45

The output directory gets device_observation.json (memory and CPU fields of every sample), x2_stdout.txt, x2_stderr.txt,
screen.png (at the end) and screen-<seconds>.png.
"""
import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from pathlib import Path

import ipad
from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot
from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap


@contextlib.asynccontextmanager
async def developer_channel(t):
    tunnel = ipad.tcp_rsd(t) if t["tcp"] else ipad.userspace_tunnel.UserspaceRsdTunnel(serial=t["udid"], autopair=False)
    async with tunnel as rsd:
        async with ipad.DvtProvider(rsd) as dvt:
            yield dvt


async def observe(bundle, out, seconds, interval, environment, udid, screenshot=False, keep_running=False, shots=()):
    t = await ipad.target(udid)
    out.mkdir(parents=True, exist_ok=True)
    samples = []
    async with developer_channel(t) as dvt:
        async with ipad.ProcessControl(dvt) as pc:
            pid = await pc.launch(bundle, kill_existing=True, environment=environment)
        print(f"launched pid={pid}", flush=True)
        started = time.monotonic()

        async def shoot(name):
            async with Screenshot(dvt) as shot:
                (out / name).write_bytes(await shot.get_screenshot())

        async def collect():
            printed = 0
            tap = await Sysmontap.create(dvt, interval=interval)
            async with tap:
                async for processes in tap.iter_processes():
                    for fields in processes:
                        if fields.get("pid") != pid:
                            continue
                        metrics = {k: v for k, v in fields.items()
                                   if any(word in k.lower() for word in ("mem", "footprint", "cpu"))}
                        elapsed = time.monotonic() - started
                        samples.append({"seconds": elapsed, **metrics})
                        if elapsed >= printed:
                            print(f"{elapsed:.1f}s {metrics}", flush=True)
                            printed = elapsed + 30

        async def capture():
            # Timed screenshots alongside the samples, named by elapsed second.
            for at in sorted(shots):
                await asyncio.sleep(max(0.0, at - (time.monotonic() - started)))
                await shoot(f"screen-{at:g}.png")

        jobs = [asyncio.ensure_future(job()) for job in (collect, capture)]
        await asyncio.sleep(seconds)
        for job in jobs:
            job.cancel()
        failed = [r for r in await asyncio.gather(*jobs, return_exceptions=True)
                  if isinstance(r, Exception)]       # CancelledError is not an Exception
        if screenshot:
            await shoot("screen.png")
        if not keep_running:
            # A game left rendering in the foreground drains the device.
            async with ipad.ProcessControl(dvt) as pc:
                await ipad._maybe(pc.kill(pid))
    (out / "device_observation.json").write_text(json.dumps({
        "bundle": bundle, "pid": pid, "environment": environment, "duration_seconds": seconds, "samples": samples,
    }, indent=2, default=str), encoding="utf-8")
    for stream in ("stdout", "stderr"):
        data = await ipad.pull(bundle, f"/Documents/x2_{stream}.txt", udid)
        (out / f"x2_{stream}.txt").write_bytes(data)
        print(data.decode("utf-8", "replace")[-5000:], flush=True)
    print(f"saved {len(samples)} process samples to {out}", flush=True)
    for error in failed:
        print(f"sampling or timed screenshots stopped early: {error!r}", flush=True)
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bundle")
    ap.add_argument("out", type=Path)
    ap.add_argument("--seconds", type=float, default=180)
    ap.add_argument("--interval", type=int, default=1000, help="sampling interval in milliseconds")
    ap.add_argument("--env", action="append", default=[], help="KEY=VALUE passed to the app; may be repeated")
    ap.add_argument("--udid", help="the iPad by default; name any other device")
    ap.add_argument("--host", help="the IP to use over Wi-Fi (avoids a scan)")
    ap.add_argument("--screenshot", action="store_true", help="take a screenshot at the end")
    ap.add_argument("--shots", default="", help="also take screenshots at these seconds, comma separated")
    ap.add_argument("--keep-running", action="store_true", help="leave the app running afterwards")
    a = ap.parse_args()
    if a.host:
        os.environ["X2_IPAD_HOST"] = a.host
    if a.seconds <= 0 or a.interval < 1:
        ap.error("the duration and the sampling interval must be positive")
    if not all("=" in pair for pair in a.env):
        ap.error("--env takes KEY=VALUE")
    env = dict(pair.split("=", 1) for pair in a.env)
    shots = [float(s) for s in a.shots.split(",") if s.strip()]
    return asyncio.run(observe(a.bundle, a.out, a.seconds, a.interval, env, a.udid, a.screenshot, a.keep_running, shots))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
