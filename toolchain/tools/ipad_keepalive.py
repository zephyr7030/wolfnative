"""Permanent wireless heartbeat for the iPad: keeps one lockdown session open, answers its heartbeat and reconnects when it breaks.

Run it in the background with the toolkit's pymobiledevice3 environment:
  <python of the pymobiledevice3 environment> tools/ipad_keepalive.py [--host IP]

Why it is needed: the other tools (ipad.py, ipad_bench.py) open a session per command and have no
connection in between; without an active session the iPad lets the wireless debugging connection go idle and drop, and it must be woken or unlocked to connect again
(measured 2026-11-29: unreachable after a benchmark's 3 idle minutes for cooling).  This script gives the device one session that is always active.

- Reads DeviceName every 20 seconds to see that the session is alive; on failure closes it and reconnects (10 seconds apart).
- If the given address does not answer, scans the network without --host (DHCP may change the address) and writes the one it finds to build/ipad_host.txt,
  which the other tools' --host can then use.
- Log: build/ipad_keepalive.log (only connections, disconnections and address changes, never the UDID).
- While other tools use the device (target()/open_lockdown of ipad.py register build/ipad_busy/<pid>) it closes its own
  session to make way and connects again when they have ended: with a permanent session open during an installation the device cuts the upload off midway (measured 2026-11-29).
- It cannot unlock the device: starting an app still fails while the device is locked; the user must unlock it (or set Auto-Lock to "Never" in Settings).
"""
import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["X2_IPAD_KEEPALIVE"] = "1"          # this process does not mark itself busy
import ipad  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "build" / "ipad_keepalive.log"
CACHE = ROOT / "build" / "ipad_host.txt"


def log(msg):
    line = f"{time.strftime('%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


async def session(host):
    """One session until it fails.  Returns normally only when it was up."""
    if host:
        os.environ["X2_IPAD_HOST"] = host
    else:
        os.environ.pop("X2_IPAD_HOST", None)
    t = await ipad.target()
    if not t.get("tcp"):
        raise RuntimeError("only a USB device was found; this keeps the Wi-Fi link alive")
    lockdown, keep = await ipad.open_lockdown(t)
    log(f"connected {t['tcp']}")
    if t["tcp"] != host:
        CACHE.write_text(t["tcp"] + "\n", encoding="utf-8")
        log(f"address now {t['tcp']} (written to build/ipad_host.txt)")
    try:
        while True:
            for _ in range(20):
                await asyncio.sleep(1)
                if ipad.others_busy():
                    return "yield"
            await asyncio.wait_for(ipad._maybe(lockdown.get_value(key="DeviceName")), 15)
            if keep is not None and keep.done():
                # the device closed the heartbeat service, the session is still up
                keep = await ipad.start_keepalive(lockdown)
    finally:
        try:
            await ipad.close_lockdown(lockdown, keep)
        except Exception:
            pass
    return t["tcp"]  # not reached: the loop above only leaves by exception or "yield"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", help="the iPad's IP; read from build/ipad_host.txt by default, scanning the network if it does not answer")
    a = ap.parse_args()
    host = a.host or (CACHE.read_text().strip() if CACHE.exists() else None)
    misses = 0
    while True:
        if ipad.others_busy():
            await asyncio.sleep(2)
            continue
        try:
            if await session(host) == "yield":
                log("another tool is using the device; paused")
                while ipad.others_busy():
                    await asyncio.sleep(2)
                log("resumed")
                continue
        except (Exception, SystemExit) as e:
            misses += 1
            log(f"disconnected: {type(e).__name__}: {str(e)[:120]}")
            # the address may have changed: after repeated failures drop the cached one and scan
            if misses >= 3 and host:
                log("rescanning the network for the iPad")
                host = None
            elif CACHE.exists() and not host:
                host = CACHE.read_text().strip() or None
        else:
            misses = 0
        await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(main())
