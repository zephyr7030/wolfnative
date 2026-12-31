"""Push local files/directories into the Documents of an installed app.

Run with the toolkit's pymobiledevice3 environment:

  <python of the pymobiledevice3 environment> \
      tools/ipad_push.py --bundle <the profile's bundle id> --dest /Documents/assets \
      <files from the game's install directory> ...

USB and Wi-Fi both work; without --udid the environment variable X2_UDID is used, otherwise the only device / the iPad among them.
Copies directories recursively; skips a file the device already has at the same size; continues a shorter one whose end matches the local file.
Reconnects by itself.  Over Wi-Fi do not run other device commands or a second push at the same time: iOS keeps only the newest
heartbeat session and cuts off the transfers of the others within some tens of seconds (measured 2026-12-25: three in parallel all kept breaking).
For parallel transfers use --jobs, which opens several file connections in one session.
"""
import argparse
import asyncio
import os
import posixpath
import sys
import time

from pymobiledevice3.exceptions import AfcException, ConnectionTerminatedError
from pymobiledevice3.services.house_arrest import HouseArrestService

from ipad import close_lockdown, open_lockdown, target


async def ensure_dir(afc, path):
    if not path:
        return
    try:
        if await afc.isdir(path):
            return
    except Exception:
        pass
    try:
        await afc.makedirs(path)
    except Exception:
        if not await afc.isdir(path):
            raise


CHUNK = 4 << 20
CHECK = 256 << 10
LOST = (ConnectionTerminatedError, ConnectionError, asyncio.IncompleteReadError, OSError, TimeoutError,
        asyncio.TimeoutError)


def expand(src, dst):
    """List of (local file, remote path); directories recursively."""
    if os.path.isdir(src):
        return [f for name in sorted(os.listdir(src)) for f in expand(os.path.join(src, name), posixpath.join(dst, name))]
    return [(src, dst)]


async def remote_size(afc, dst):
    try:
        return int((await afc.stat(dst)).get("st_size", -1))
    except AfcException:
        return -1


async def resume_offset(afc, src, dst, have):
    """Whether the first `have` bytes on the device are the start of the local file: compares a piece at the start and one at the end."""
    offset = max(0, have // CHUNK - 1) * CHUNK      # the last chunk may be incomplete, send it again
    if offset < CHUNK:
        return 0
    handle = await afc.fopen(dst, "r")
    try:
        with open(src, "rb") as f:
            for at in (0, offset - CHECK):
                f.seek(at)
                await afc.fseek(handle, at)
                if await afc.fread(handle, CHECK) != f.read(CHECK):
                    return 0
    finally:
        await afc.fclose(handle)
    return offset


async def push_one(afc, src, dst, force=False):
    size = os.path.getsize(src)
    await ensure_dir(afc, posixpath.dirname(dst))
    if force:
        await afc.rm_single(dst, force=True)
    have = await remote_size(afc, dst)
    if have == size:
        print(f"skip {dst}", flush=True)
        return
    offset = await resume_offset(afc, src, dst, have) if 0 < have < size else 0
    print(f"push {dst} {size / 1e6:.1f} MB" + (f" from {offset / 1e6:.1f} MB" if offset else ""), flush=True)
    began = said = time.monotonic()
    handle = await afc.fopen(dst, "r+" if offset else "w")
    with open(src, "rb") as f:
        f.seek(offset)
        if offset:
            await afc.fseek(handle, offset)
        while chunk := f.read(CHUNK):
            await afc.fwrite(handle, chunk)
            now = time.monotonic()
            if now - said >= 30:
                said = now
                print(f"  {os.path.basename(dst)} {f.tell() / 1e6:.0f}/{size / 1e6:.0f} MB, "
                      f"{(f.tell() - offset) / 1e6 / (now - began):.1f} MB/s", flush=True)
    await afc.fclose(handle)
    got = await remote_size(afc, dst)
    if got != size:
        raise RuntimeError(f"size mismatch after push: {dst} {got} != {size}")


async def session(t, bundle, files, jobs):
    """One connection: one heartbeat, `jobs` file connections.  Files that are done are removed from files; raises one of LOST when the connection breaks."""
    lockdown, keep = await open_lockdown(t)
    queue = list(files)

    async def worker():
        async with await HouseArrestService.create(lockdown, bundle, documents_only=True) as afc:
            while queue:
                item = queue.pop(0)
                await push_one(afc, *item)
                files.remove(item)

    tasks = [asyncio.create_task(worker()) for _ in range(min(jobs, len(files)))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await close_lockdown(lockdown, keep)
        except LOST:
            pass


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--udid", help="defaults to the environment variable X2_UDID or automatic choice")
    ap.add_argument("--bundle", required=True, help="the app's bundle id (given in the profile's build script)")
    ap.add_argument("--dest", required=True, help="target subdirectory under Documents, such as assets or work")
    ap.add_argument("--force", action="store_true", help="overwrite existing files (otherwise skipped when the size matches)")
    ap.add_argument("--jobs", type=int, default=1, help="files to send at once in the same session")
    ap.add_argument("--retries", type=int, default=20, help="give up after this many disconnections in a row without finishing a file")
    ap.add_argument("paths", nargs="+")
    a = ap.parse_args()
    t = await target(a.udid or os.environ.get("X2_UDID"))
    files = [(src, dst, a.force) for path in a.paths
             for src, dst in expand(path, posixpath.join(a.dest, os.path.basename(os.path.normpath(path))))]
    lost = 0
    while files:
        left = len(files)
        try:
            await session(t, a.bundle, files, a.jobs)
        except AfcException:            # the device refuses (no space, no permission): retrying is useless
            raise
        except LOST as exc:
            lost = 1 if len(files) < left else lost + 1
            if lost > a.retries:
                raise
            files = [(src, dst, False) for src, dst, _ in files]    # --force applies only to the first attempt, then continue where it stopped
            print(f"connection lost ({exc.__class__.__name__}), reconnecting", flush=True)
            await asyncio.sleep(5)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
