"""Copy a program's data over USB into the Documents of the installed app.  Python standard library only.

  py tools/ios_import.py --app <bundle id> --from <install directory> [--include PATTERN ...] [--exclude NAME ...] [--dest assets] [--list]

Speaks Apple's device protocols itself: usbmuxd (Windows: the service that comes with Apple Devices or iTunes; macOS: built in),
lockdownd with the pairing record the computer already has, house_arrest and AFC.  A device that never trusted this
computer has to be unlocked and confirmed once.  A file the device already has at the same size is skipped; a shorter one
is continued when its end matches, so an interrupted import can simply be started again.
Signing tools often extend the bundle id, so any installed app whose id starts with --app, or contains it, is accepted.
"""
import argparse
import fnmatch
import os
import plistlib
import socket
import ssl
import struct
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

CHUNK, CHECK = 4 << 20, 256 << 10
LOST = (ConnectionError, TimeoutError, ssl.SSLError, EOFError, OSError)
RESERVE = 512 << 20         # space left free on the device


class DeviceError(Exception):
    """Something the user has to act on; the message is shown as it is."""


def recv_exact(s, n):
    out = bytearray()
    while len(out) < n:
        part = s.recv(min(n - len(out), 1 << 20))
        if not part:
            raise EOFError("connection closed")
        out += part
    return bytes(out)


# ---- usbmuxd ----

def mux_socket():
    try:
        if sys.platform == "win32":
            return socket.create_connection(("127.0.0.1", 27015), timeout=10)
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(10)
        s.connect("/var/run/usbmuxd")
        return s
    except OSError:
        raise DeviceError("找不到 Apple 设备服务，请安装 Apple Devices 或 iTunes 后重试") from None


def mux_request(s, message):
    body = plistlib.dumps({"ClientVersionString": "x2ios", "ProgName": "x2ios", "kLibUSBMuxVersion": 3, **message})
    s.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, 1) + body)
    size, _, _, _ = struct.unpack("<IIII", recv_exact(s, 16))
    return plistlib.loads(recv_exact(s, size - 16))


def usb_devices():
    with mux_socket() as s:
        found = mux_request(s, {"MessageType": "ListDevices"}).get("DeviceList", [])
    return [d["Properties"] for d in found if d["Properties"].get("ConnectionType") == "USB"]


def device_socket(device, port):
    s = mux_socket()
    answer = mux_request(s, {"MessageType": "Connect", "DeviceID": device["DeviceID"], "PortNumber": socket.htons(port)})
    if answer.get("Number"):
        s.close()
        raise ConnectionError(f"device port {port}: usbmuxd error {answer.get('Number')}")
    s.settimeout(60)
    return s


# ---- lockdownd ----

class Device:
    def __init__(self, properties):
        self.properties = properties
        with mux_socket() as s:
            record = mux_request(s, {"MessageType": "ReadPairRecord", "PairRecordID": properties["SerialNumber"]}).get("PairRecordData")
        if not record:
            raise DeviceError("设备尚未信任此电脑，请解锁设备并点按“信任”后重试")
        self.record = plistlib.loads(record)
        self.tls = self._tls_context()

    def _tls_context(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE     # self-signed on both sides; the pairing record is the trust
        ctx.set_ciphers("ALL:@SECLEVEL=0")
        fd, path = tempfile.mkstemp(suffix=".pem")                     # load_cert_chain reads files only
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(self.record["HostCertificate"] + b"\n" + self.record["HostPrivateKey"])
            ctx.load_cert_chain(path)
        finally:
            os.unlink(path)
        return ctx

    def lockdown(self):
        return Lockdown(self)


class Channel:
    """Length-prefixed property lists, the form lockdownd and most services use."""

    def __init__(self, s):
        self.s = s

    def ask(self, message):
        body = plistlib.dumps(message)
        self.s.sendall(struct.pack(">I", len(body)) + body)
        return self.read()

    def read(self):
        return plistlib.loads(recv_exact(self.s, struct.unpack(">I", recv_exact(self.s, 4))[0]))

    def close(self):
        self.s.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Lockdown(Channel):
    def __init__(self, device):
        super().__init__(device_socket(device.properties, 62078))
        self.device = device
        answer = self.ask({"Label": "x2ios", "Request": "StartSession", "HostID": device.record["HostID"],
                           "SystemBUID": device.record["SystemBUID"]})
        if "Error" in answer:
            self.close()
            raise DeviceError({"PasswordProtected": "请先解锁设备", "InvalidHostID": "配对已失效，请重新连接设备并点按“信任”"}.get(
                answer["Error"], f"无法连接设备：{answer['Error']}"))
        if answer.get("EnableSessionSSL"):
            self.s = device.tls.wrap_socket(self.s)

    def value(self, key):
        return self.ask({"Label": "x2ios", "Request": "GetValue", "Key": key}).get("Value")

    def service(self, name):
        answer = self.ask({"Label": "x2ios", "Request": "StartService", "Service": name})
        if "Error" in answer:
            raise DeviceError("请先解锁设备" if answer["Error"] == "PasswordProtected" else f"设备服务 {name} 不可用：{answer['Error']}")
        s = device_socket(self.device.properties, answer["Port"])
        return Channel(self.device.tls.wrap_socket(s) if answer.get("EnableServiceSSL") else s)


def find_app(lockdown, wanted):
    """The bundle id under which the app is installed."""
    with lockdown.service("com.apple.mobile.installation_proxy") as c:
        body = plistlib.dumps({"Command": "Browse", "ClientOptions": {
            "ApplicationType": "User", "ReturnAttributes": ["CFBundleIdentifier"]}})
        c.s.sendall(struct.pack(">I", len(body)) + body)
        ids = []
        while True:
            answer = c.read()
            if "Error" in answer:
                raise DeviceError(f"无法读取应用列表：{answer['Error']}")
            ids += [a["CFBundleIdentifier"] for a in answer.get("CurrentList", [])]
            if answer.get("Status") == "Complete":
                break
    hits = [i for i in ids if i == wanted] or [i for i in ids if i.startswith(wanted)] or [i for i in ids if wanted in i]
    if not hits:
        raise DeviceError(f"设备上没有找到应用 {wanted}，请先安装 IPA")
    if len(hits) > 1:
        raise DeviceError(f"找到多个匹配的应用：{', '.join(hits)}")
    return hits[0]


# ---- AFC ----

class Afc:
    MAGIC = b"CFA6LPAA"
    STATUS, DATA, READ_DIR, MAKE_DIR, INFO, DEVICE_INFO = 1, 2, 3, 9, 10, 11
    OPEN, OPENED, READ, WRITE, SEEK, CLOSE = 13, 14, 15, 16, 17, 20
    NOT_FOUND, NO_SPACE = 8, 18

    def __init__(self, lockdown, bundle):
        c = lockdown.service("com.apple.mobile.house_arrest")
        answer = c.ask({"Command": "VendDocuments", "Identifier": bundle})
        if answer.get("Status") != "Complete":
            raise DeviceError(f"无法打开应用的文件目录：{answer.get('Error', answer)}")
        self.s, self.count = c.s, 0

    def call(self, op, head=b"", data=b""):
        """(status, answer payload); the answer of a status packet is empty."""
        first = 40 + len(head)
        self.s.sendall(struct.pack("<8sQQQQ", self.MAGIC, first + len(data), first, self.count, op) + head)
        if data:
            self.s.sendall(data)
        self.count += 1
        magic, whole, _, _, kind = struct.unpack("<8sQQQQ", recv_exact(self.s, 40))
        if magic != self.MAGIC:
            raise ConnectionError("unexpected AFC answer")
        body = recv_exact(self.s, whole - 40)
        return (struct.unpack("<Q", body[:8])[0], b"") if kind == self.STATUS else (0, body)

    def must(self, what, status):
        if status == self.NO_SPACE:
            raise DeviceError("设备空间不足")
        if status:
            raise DeviceError(f"{what} 失败（AFC {status}）")

    @staticmethod
    def pairs(body):
        items = body.rstrip(b"\0").decode("utf-8", "replace").split("\0")
        return dict(zip(items[::2], items[1::2]))

    def free_bytes(self):
        return int(self.pairs(self.call(self.DEVICE_INFO)[1]).get("FSFreeBytes", 0))

    def size(self, path):
        status, body = self.call(self.INFO, path.encode() + b"\0")
        return -1 if status == self.NOT_FOUND else int(self.pairs(body).get("st_size", -1))

    def make_dir(self, path):
        self.must(f"创建目录 {path}", self.call(self.MAKE_DIR, path.encode() + b"\0")[0])

    def open(self, path, mode):
        status, body = self.call(self.OPEN, struct.pack("<Q", mode) + path.encode() + b"\0")
        self.must(f"打开 {path}", status)
        return body[:8]

    def seek(self, handle, at):
        self.must("定位", self.call(self.SEEK, handle + struct.pack("<Qq", 0, at))[0])

    def read(self, handle, n):
        out = b""
        while len(out) < n:
            status, body = self.call(self.READ, handle + struct.pack("<Q", n - len(out)))
            self.must("读取", status)
            if not body:
                break
            out += body
        return out

    def write(self, handle, data):      # sending ahead of the answers was not faster (measured: 23 against 22 MB/s)
        self.must("写入", self.call(self.WRITE, handle, data)[0])

    def close(self, handle):
        self.call(self.CLOSE, handle)


# ---- import ----

def selected(root, include, exclude=()):
    """(local file, path below root) of the files to copy.  Patterns are pathlib globs; a directory stands for all in it.
    exclude: names of files and directories to leave out, at any depth."""
    root, out = Path(root), {}
    skip = lambda rel: any(fnmatch.fnmatch(part.lower(), x.lower()) for part in rel.parts for x in exclude)
    for pattern in include or ["*"]:
        for p in sorted(root.glob(pattern)):
            for f in sorted(p.rglob("*")) if p.is_dir() else [p]:
                if f.is_file() and not skip(f.relative_to(root)):
                    out[f] = f.relative_to(root).as_posix()
    return list(out.items())


def resume_offset(afc, src, dst, have):
    """How much of a shorter file on the device can be kept: its start and its last whole chunk must match the local file."""
    offset = max(0, have // CHUNK - 1) * CHUNK      # the last chunk may be incomplete
    if offset < CHUNK:
        return 0
    handle = afc.open(dst, 1)
    try:
        with open(src, "rb") as f:
            for at in (0, offset - CHECK):
                f.seek(at)
                afc.seek(handle, at)
                if afc.read(handle, CHECK) != f.read(CHECK):
                    return 0
    finally:
        afc.close(handle)
    return offset


def copy_file(afc, src, dst, progress):
    size, have = src.stat().st_size, afc.size(dst)
    if have == size:
        progress(size)
        return False
    afc.make_dir(str(PurePosixPath(dst).parent))
    offset = resume_offset(afc, src, dst, have) if 0 < have < size else 0
    progress(offset)
    handle = afc.open(dst, 2 if offset else 3)      # r+ / w
    with open(src, "rb") as f:
        if offset:
            f.seek(offset)
            afc.seek(handle, offset)
        while chunk := f.read(CHUNK):
            afc.write(handle, chunk)
            progress(len(chunk))
    afc.close(handle)
    if afc.size(dst) != size:
        raise ConnectionError(f"size differs after copying: {dst}")
    return True


def run(app, source, include=(), dest="assets", retries=10, exclude=()):
    files = selected(source, include, exclude)
    if not files:
        raise DeviceError(f"目录里没有要导入的文件：{source}")
    total = sum(f.stat().st_size for f, _ in files)
    done, said, began, sent, lost, checked = 0, 0.0, time.monotonic(), 0, 0, False
    left = list(files)
    print(f"[import] {len(files)} 个文件，{total / 1e9:.2f} GB", flush=True)
    while left:
        file_done = 0

        def progress(n):
            nonlocal file_done, said
            file_done += n
            now = time.monotonic()
            if now - said >= 2:
                said = now
                print(f"[import] {(done + file_done) * 100 / max(total, 1):.0f}%  {(done + file_done) / 1e9:.2f}/{total / 1e9:.2f} GB  {left[0][1]}", flush=True)

        try:
            devices = usb_devices()
            if not devices:
                raise DeviceError("没有检测到通过 USB 连接的设备")
            if len(devices) > 1:
                devices = [d for d in devices if has_app(d, app)] or devices[:1]
                if len(devices) > 1:
                    raise DeviceError("有多台设备装有此应用，请只连接一台")
            with Device(devices[0]).lockdown() as lockdown:
                bundle = find_app(lockdown, app)
                afc = Afc(lockdown, bundle)
                if not checked:
                    need = sum(max(0, f.stat().st_size - max(0, afc.size(f"/Documents/{dest}/{rel}"))) for f, rel in left)
                    free, checked = afc.free_bytes(), True
                    if need + RESERVE > free:
                        raise DeviceError(f"设备空间不足：还需 {(need + RESERVE) / 1e9:.1f} GB，可用 {free / 1e9:.1f} GB")
                    print(f"[import] {lockdown.value('ProductType')}  {bundle}  待传 {need / 1e9:.2f} GB", flush=True)
                while left:
                    src, rel = left[0]
                    file_done = 0
                    sent += src.stat().st_size if copy_file(afc, src, f"/Documents/{dest}/{rel}", progress) else 0
                    done += src.stat().st_size
                    left.pop(0)
                    lost = 0
                afc.s.close()
        except DeviceError:
            raise
        except LOST as e:
            lost += 1
            if lost > retries:
                raise DeviceError(f"连接多次中断：{e}") from e
            print(f"[import] 连接中断（{e.__class__.__name__}），正在重连", flush=True)
            time.sleep(3)
    took = time.monotonic() - began
    print(f"[import] 完成：{len(files)} 个文件，用时 {took:.0f} 秒" + (f"，{sent / 1e6 / took:.0f} MB/s" if sent else "，全部已存在"), flush=True)


def has_app(properties, app):
    try:
        with Device(properties).lockdown() as lockdown:
            return bool(find_app(lockdown, app))
    except (DeviceError, *LOST):
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", required=True)
    ap.add_argument("--from", dest="source", type=Path, required=True)
    ap.add_argument("--include", nargs="*", default=[])
    ap.add_argument("--exclude", nargs="*", default=[])
    ap.add_argument("--dest", default="assets")
    ap.add_argument("--list", action="store_true", help="only list the files that would be copied")
    a = ap.parse_args()
    if a.list:
        for f, rel in selected(a.source, a.include, a.exclude):
            print(f"{f.stat().st_size:>14}  {rel}")
        return
    run(a.app, a.source, a.include, a.dest, exclude=a.exclude)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except DeviceError as e:
        print(e, file=sys.stderr)
        sys.exit(1)
