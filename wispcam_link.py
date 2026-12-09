"""Receive video and sound from the WispCam phone app, over Wi-Fi or a USB cable.

The phone app listens on TCP port 4848 and advertises itself with Bonjour
(_wispcam._tcp). This side finds it with avahi-browse, or through usbmuxd when
an iPhone is plugged in, connects with TLS using the key the phone got from the
pairing code, and feeds the H.264 video into the webcam and the sound into a
"WispCam Microphone" input. See PROTOCOL.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import plistlib
import re
import shutil
import signal
import socket
import ssl
import struct
import time
from concurrent.futures import ThreadPoolExecutor

import av
from av.codec.context import Flags

from wispcam_common import PROTOCOL, Identity, StatusFile, mark_paired

log = logging.getLogger("wispcam")

APP_PORT = 4848
SERVICE = "_wispcam._tcp"

HELLO, KEYFRAME_REQUEST = 0x01, 0x02
WELCOME, VIDEO, AUDIO, REJECT = 0x81, 0x82, 0x83, 0x8F

# Seconds to wait: for the phone's first answer, and for more data once
# streaming (a phone app sent to the background goes silent without closing
# the connection).
FIRST_REPLY_TIMEOUT = 5
STREAM_TIMEOUT = 6

# The one cipher suite offered: TLS 1.2 with the pairing key plus ephemeral
# ECDH (forward secrecy) and ChaCha20-Poly1305. It's the strongest pre-shared
# key suite Apple's Network framework and OpenSSL have in common; TLS 1.3
# external keys aren't available on the phone.
PSK_CIPHER = "ECDHE-PSK-CHACHA20-POLY1305"

USBMUXD_SOCKETS = ("/var/run/usbmuxd", "/run/usbmuxd")


def _still_running(proc) -> bool:
    """True if the child hasn't exited, checked without collecting it.

    Ctrl+C reaches helper processes too. Signalling one that has already
    exited makes Python collect it behind asyncio's back.
    """
    if proc is None or proc.returncode is not None:
        return False
    try:
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
    except ChildProcessError:
        return False


def _signal(proc, sig) -> None:
    # os.kill, not proc.terminate(): terminate() first polls the process, which
    # can collect one that is exiting at that moment (Ctrl+C reached it too).
    if _still_running(proc):
        try:
            os.kill(proc.pid, sig)
        except ProcessLookupError:
            pass


async def end_process(proc) -> None:
    if proc is None or proc.returncode is not None:
        return
    _signal(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), 2)
    except asyncio.TimeoutError:
        _signal(proc, signal.SIGKILL)


class AudioSink:
    """A "WispCam Microphone" input (PipeWire) that apps can record from."""

    def __init__(self):
        self.proc: asyncio.subprocess.Process | None = None

    async def start(self) -> bool:
        if not shutil.which("pw-cat"):
            log.info("pw-cat (PipeWire) not found: the phone's microphone won't be available")
            return False
        props = '{ media.class=Audio/Source node.name=wispcam_mic node.description="WispCam Microphone" }'
        self.proc = await asyncio.create_subprocess_exec(
            "pw-cat", "--playback", "--raw", "--rate", "48000", "--channels", "1", "--format", "s16",
            "--latency", "40ms", "-P", props, "-",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        return True

    def write(self, pcm: bytes) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing() or proc.returncode is not None:
            return
        # Never let sound queue up behind a stalled consumer: drop instead.
        if proc.stdin.transport.get_write_buffer_size() < 48_000:
            proc.stdin.write(pcm)

    async def stop(self) -> None:
        if self.proc and self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
        await end_process(self.proc)


class Decoder:
    """H.264 decoder on its own thread, so the network side never waits on it."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="decode")
        self.ctx = av.CodecContext.create("h264", "r")
        self.ctx.flags |= Flags.low_delay
        self.need_keyframe = True

    def decode(self, data: bytes, keyframe: bool) -> list:
        if self.need_keyframe and not keyframe:
            return []
        try:
            frames = self.ctx.decode(av.Packet(data))
        except av.FFmpegError:
            self.need_keyframe = True
            return []
        self.need_keyframe = False
        return frames

    def close(self) -> None:
        self.pool.shutdown(wait=False)

    def describe(self, frame) -> str:
        """The colour details the phone's stream carries, for the log."""
        def name(table, value):
            value = int(value) if value is not None else 2
            return table.get(value, f"#{value}")
        ctx = self.ctx
        return ", ".join([
            f"{frame.width}x{frame.height} {frame.format.name}",
            "matrix " + name({1: "BT.709", 2: "unspecified", 5: "BT.601", 6: "BT.601", 9: "BT.2020"}, ctx.colorspace),
            name({0: "range unspecified", 1: "limited range", 2: "full range"}, ctx.color_range),
            "primaries " + name({1: "BT.709", 2: "unspecified", 5: "BT.601", 6: "BT.601", 9: "BT.2020",
                                 11: "DCI-P3", 12: "Display P3"}, ctx.color_primaries),
            "transfer " + name({1: "BT.709", 2: "unspecified", 6: "BT.601", 13: "sRGB", 14: "BT.2020",
                                16: "PQ (HDR)", 18: "HLG (HDR)"}, ctx.color_trc),
        ])


# --------------------------------------------------------------------------
# usbmuxd: the Linux daemon that tunnels TCP connections to an iPhone over USB
# --------------------------------------------------------------------------

def usbmuxd_socket() -> str | None:
    for p in USBMUXD_SOCKETS:
        if os.path.exists(p):
            return p
    return None


def _usbmux_packet(message: dict, tag: int) -> bytes:
    body = plistlib.dumps({**message, "ClientVersionString": "wispcam", "ProgName": "wispcam"})
    return struct.pack("<IIII", 16 + len(body), 1, 8, tag) + body


async def _usbmux_read(reader: asyncio.StreamReader) -> dict:
    length, _version, _kind, _tag = struct.unpack("<IIII", await reader.readexactly(16))
    return plistlib.loads(await reader.readexactly(length - 16))


async def usbmux_connect(device_id: int, port: int):
    path = usbmuxd_socket()
    if not path:
        raise ConnectionError("usbmuxd isn't running")
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(_usbmux_packet({"MessageType": "Connect", "DeviceID": device_id, "PortNumber": socket.htons(port)}, 1))
    reply = await _usbmux_read(reader)
    if reply.get("MessageType") != "Result" or reply.get("Number") != 0:
        writer.close()
        raise ConnectionRefusedError(f"usbmuxd: {reply.get('Number')}")
    return reader, writer


# --------------------------------------------------------------------------
# TLS with the pairing key
# --------------------------------------------------------------------------

def tls_context(identity: Identity) -> ssl.SSLContext:
    """Client side of the link's TLS: authenticated by the pairing key alone.

    No certificates are involved (verify_mode is CERT_NONE) because the only
    suite offered is a pre-shared key one: a phone that doesn't hold this
    computer's key can't complete the handshake, and connected() checks the
    suite again.
    """
    if not hasattr(ssl.SSLContext, "set_psk_client_callback"):
        raise SystemExit("WispCam needs Python 3.13 or later (for TLS with a pre-shared key).")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers(PSK_CIPHER)
    ctx.options |= ssl.OP_NO_COMPRESSION | ssl.OP_NO_RENEGOTIATION
    ctx.set_psk_client_callback(lambda _hint: (identity.id, identity.key))
    return ctx


def check_tls(writer: asyncio.StreamWriter) -> None:
    tls = writer.get_extra_info("ssl_object")
    if tls is None or tls.version() != "TLSv1.2" or (tls.cipher() or ("",))[0] != PSK_CIPHER:
        writer.close()
        raise ConnectionError("the phone didn't use the expected encryption")


class NotPaired(ConnectionError):
    """The phone answered but ended the TLS handshake: it doesn't hold this computer's key."""


# --------------------------------------------------------------------------
# One connection to the phone app
# --------------------------------------------------------------------------

class PhoneSession:
    def __init__(self, reader, writer, transport: str, label: str, identity: Identity, sink, audio: AudioSink,
                 status: StatusFile):
        self.reader, self.writer = reader, writer
        self.transport, self.label = transport, label
        self.identity, self.sink, self.audio, self.status = identity, sink, audio, status
        self.device = label
        self.decoder = Decoder()
        self.described = False
        self.last_key_request = 0.0
        self.retry = None  # seconds the phone suggested before trying again

    def send(self, kind: int, payload: bytes = b"") -> None:
        self.writer.write(struct.pack(">BI", kind, len(payload)) + payload)

    def request_keyframe(self) -> None:
        now = time.monotonic()
        if now - self.last_key_request > 1:
            self.last_key_request = now
            self.send(KEYFRAME_REQUEST)

    async def run(self) -> str:
        """Returns why it ended: "rejected", "unanswered", "silent" or "closed"."""
        wanted = getattr(self.sink, "fps", 30)
        hello = {"proto": PROTOCOL, "id": self.identity.id, "name": self.identity.name, "transport": self.transport,
                 "fps": wanted}
        self.send(HELLO, json.dumps(hello).encode())
        loop = asyncio.get_running_loop()
        welcomed = False
        try:
            await self.writer.drain()
            while True:
                timeout = STREAM_TIMEOUT if welcomed else FIRST_REPLY_TIMEOUT
                try:
                    header = await asyncio.wait_for(self.reader.readexactly(5), timeout)
                except asyncio.TimeoutError:
                    if not welcomed:
                        return "unanswered"
                    log.info("%s stopped sending (WispCam closed or in the background?)", self.device)
                    return "silent"
                kind, length = struct.unpack(">BI", header)
                if length > 16_000_000:
                    log.warning("%s sent an oversized message; disconnecting", self.label)
                    return "closed"
                body = await self.reader.readexactly(length)
                if kind == VIDEO:
                    keyframe = bool(body[8] & 1)
                    frames = await loop.run_in_executor(self.decoder.pool, self.decoder.decode, body[9:], keyframe)
                    if self.decoder.need_keyframe:
                        self.request_keyframe()
                    if frames and not self.described:
                        self.described = True
                        log.info("%s video: %s", self.device, self.decoder.describe(frames[0]))
                    for frame in frames:
                        self.sink.submit_phone_frame(frame)
                elif kind == AUDIO:
                    self.audio.write(body[8:])
                elif kind == WELCOME:
                    info = json.loads(body or b"{}")
                    self.device = clean_name(info.get("device")) or self.label
                    welcomed = True
                    via = "USB" if self.transport == "usb" else "Wi-Fi"
                    # The rate the phone's camera will run at: 30 from apps older than the setting.
                    fps = info.get("fps")
                    fps = fps if type(fps) is int and 1 <= fps <= 240 else 30
                    log.info("%s connected over %s, %d fps", self.device, via, fps)
                    fps_note = None
                    if fps < wanted:
                        fps_note = (f"{self.device} sends {fps} fps: its camera can't do {wanted} at this size"
                                    if "fps" in info else f"Update WispCam on {self.device} for {wanted} fps")
                        log.info("%s.", fps_note)
                    mark_paired()
                    self.status.update(state="connected", phone=self.device, via=self.transport, fps=fps,
                                       fps_note=fps_note, notice=None)
                elif kind == REJECT:
                    info = json.loads(body or b"{}")
                    retry = info.get("retry")
                    if isinstance(retry, (int, float)) and 0 < retry <= 300:
                        self.retry = retry
                    else:
                        log.warning("%s: %s", self.label, clean_name(info.get("reason")) or "refused")
                    return "rejected"
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
            if welcomed:
                log.info("%s disconnected", self.device)
            return "closed"
        finally:
            self.decoder.close()
            self.writer.close()


# --------------------------------------------------------------------------
# Finding phones and keeping one connected
# --------------------------------------------------------------------------

def clean_name(value) -> str:
    """A name or message from the phone, safe to print and show: one line, no control characters."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable())[:80].strip()


def _avahi_unescape(s: str) -> str:
    raw = re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1))), s)
    try:
        return raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return raw


class AppLink:
    def __init__(self, sink, identity: Identity, audio: AudioSink, manual: list[tuple[str, int]], status: StatusFile):
        self.sink, self.identity, self.audio, self.status = sink, identity, audio, status
        self.tls = tls_context(identity)
        self.manual = manual
        self.wifi: dict[str, tuple[str, int]] = {}   # Bonjour name -> (address, port)
        self.usb: dict[int, str] = {}                  # usbmuxd device id -> serial
        self.active: tuple[str, object] | None = None  # (transport, candidate key)
        self.active_task: asyncio.Task | None = None
        self.retry_after: dict[object, float] = {}
        self.tasks: list[asyncio.Task] = []
        self.unanswered: set = set()  # candidates already reported as not answering
        self.unpaired: set = set()    # ... or as not paired with this computer
        self.browser: asyncio.subprocess.Process | None = None

    def start(self) -> None:
        self.tasks = [
            asyncio.ensure_future(self.browse_wifi()),
            asyncio.ensure_future(self.watch_usb()),
            asyncio.ensure_future(self.connect_loop()),
        ]

    async def stop(self) -> None:
        tasks = self.tasks + ([self.active_task] if self.active_task else [])
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await end_process(self.browser)

    # -- discovery ------------------------------------------------------------

    async def browse_wifi(self) -> None:
        if not shutil.which("avahi-browse"):
            log.info("avahi-browse not found: connect over Wi-Fi with --phone ADDRESS")
            return
        while True:
            proc = self.browser = await asyncio.create_subprocess_exec(
                "avahi-browse", "--parsable", "--resolve", "--no-db-lookup", SERVICE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async for raw in proc.stdout:
                    fields = raw.decode(errors="replace").rstrip("\n").split(";")
                    if len(fields) >= 4 and fields[2] != "IPv4":
                        continue
                    if fields[0] == "=" and len(fields) >= 9:
                        name = clean_name(_avahi_unescape(fields[3]))
                        self.wifi[name] = (fields[7], int(fields[8]))
                    elif fields[0] == "-" and len(fields) >= 4:
                        self.wifi.pop(clean_name(_avahi_unescape(fields[3])), None)
            finally:
                _signal(proc, signal.SIGTERM)
            await proc.wait()
            await asyncio.sleep(5)

    async def watch_usb(self) -> None:
        while True:
            path = usbmuxd_socket()
            if not path:
                self.usb.clear()
                await asyncio.sleep(3)
                continue
            try:
                reader, writer = await asyncio.open_unix_connection(path)
                writer.write(_usbmux_packet({"MessageType": "Listen"}, 1))
                while True:
                    msg = await _usbmux_read(reader)
                    kind = msg.get("MessageType")
                    if kind == "Attached":
                        props = msg.get("Properties", {})
                        if props.get("ConnectionType") == "USB":
                            self.usb[msg["DeviceID"]] = props.get("SerialNumber", "")
                    elif kind == "Detached":
                        self.usb.pop(msg.get("DeviceID"), None)
            except (OSError, asyncio.IncompleteReadError, plistlib.InvalidFileException, ValueError):
                self.usb.clear()
                await asyncio.sleep(3)

    # -- connecting -----------------------------------------------------------

    def candidates(self):
        for device_id in list(self.usb):
            yield "usb", ("usb", device_id), "iPhone on USB"
        for name, (addr, port) in list(self.wifi.items()):
            yield "wifi", ("wifi", addr, port), name
        for addr, port in self.manual:
            yield "wifi", ("wifi", addr, port), addr

    async def open(self, key):
        """Connect, then do the TLS handshake (a failure there means the phone isn't paired with us)."""
        if key[0] == "usb":
            reader, writer = await asyncio.wait_for(usbmux_connect(key[1], APP_PORT), 4)
        else:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(key[1], key[2]), 4)
        try:
            await writer.start_tls(self.tls, ssl_handshake_timeout=4)
        except (ssl.SSLError, ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError) as e:
            writer.close()
            raise NotPaired(str(e)) from e
        except BaseException:
            writer.close()
            raise
        check_tls(writer)
        return reader, writer

    def not_paired(self, key, label: str) -> None:
        if key in self.unpaired:
            return
        self.unpaired.add(key)
        where = "USB" if key[0] == "usb" else key[1]
        found = label if label == where else f"{label} ({where})"
        log.info("Found %s, but it isn't paired with this computer. Pair it: open the WispCam window and "
                 "choose Pair a phone, or run wispcam --pair.", found)
        self.status.update(notice=f"Found {label}, but it isn't paired with this computer.")

    async def connect_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            busy = self.active_task is not None and not self.active_task.done()
            if busy and self.active and self.active[0] == "usb":
                continue
            for transport, key, label in self.candidates():
                if busy and transport != "usb":
                    continue  # already on Wi-Fi; only a USB cable is worth switching to
                if time.monotonic() < self.retry_after.get(key, 0):
                    continue
                try:
                    reader, writer = await self.open(key)
                except NotPaired:
                    self.not_paired(key, label)
                    self.retry_after[key] = time.monotonic() + 15
                    continue
                except (OSError, asyncio.TimeoutError, ConnectionError):
                    self.retry_after[key] = time.monotonic() + (2 if transport == "usb" else 4)
                    continue
                self.unpaired.discard(key)
                if busy and self.active_task:
                    self.active_task.cancel()
                session = PhoneSession(reader, writer, transport, label, self.identity, self.sink, self.audio,
                                       self.status)
                self.active = (transport, key)
                self.active_task = asyncio.ensure_future(self._run(session, key))
                break

    async def _run(self, session: PhoneSession, key) -> None:
        try:
            outcome = await session.run()
        except asyncio.CancelledError:
            session.writer.close()
            raise
        if self.active and self.active[1] == key:
            self.active = None
            self.status.update(state="waiting", phone=None, via=None, fps=None, fps_note=None)
        if outcome == "unanswered":
            if key not in self.unanswered:
                self.unanswered.add(key)
                where = "USB" if key[0] == "usb" else key[1]
                found = session.label if session.label == where else f"{session.label} ({where})"
                log.info("Found %s but it isn't answering. Is WispCam open on the phone?", found)
        else:
            self.unanswered.discard(key)
        # Don't keep asking a phone that refused (e.g. a different version).
        delay = session.retry or {"rejected": 60, "silent": 3, "unanswered": 5}.get(outcome, 2)
        self.retry_after[key] = time.monotonic() + delay
