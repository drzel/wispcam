#!/usr/bin/env python3
"""WispCam: use your phone as a webcam and microphone on Linux.

The WispCam phone app sends its camera and microphone over Wi-Fi or a USB
cable, encrypted with the key from the pairing code. This program writes the
video to a v4l2loopback device, which every app on the computer sees as a
normal webcam, and the sound to a "WispCam Microphone" input. Phones without
the app can use the browser page instead (--browser). No watermark, no
resolution paywall.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import fcntl
import logging
import os
import re
import signal
import socket
import stat
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from wispcam_common import (
    CARD_LABEL, DEFAULT_SETTINGS, FRAME_RATES, PREVIEW_HEADER, PREVIEW_MAGIC, PREVIEW_SOCKET, VERSION, Identity,
    StatusFile, config_lock, find_loopback_device, has_paired, is_running, load_settings, runtime_dir,
    take_instance_lock,
)
from wispcam_link import APP_PORT, AppLink, AudioSink

log = logging.getLogger("wispcam")


# --------------------------------------------------------------------------
# v4l2loopback output
# --------------------------------------------------------------------------

def _fourcc(code: str) -> int:
    a, b, c, d = (ord(ch) for ch in code)
    return a | (b << 8) | (c << 16) | (d << 24)


V4L2_BUF_TYPE_VIDEO_OUTPUT = 2
V4L2_FIELD_NONE = 1
V4L2_PIX_FMT_YUV420 = _fourcc("YU12")
# The phone's video is plain HD colour: BT.709, limited (TV) range.
V4L2_COLORSPACE_REC709 = 3
V4L2_YCBCR_ENC_709 = 2
V4L2_QUANTIZATION_LIM_RANGE = 2
V4L2_XFER_FUNC_709 = 1
# _IOWR('V', 5, struct v4l2_format); sizeof(struct v4l2_format) is 208 on 64-bit Linux.
VIDIOC_S_FMT = 0xC0D05605
# _IOWR('V', 22, struct v4l2_streamparm); sizeof(struct v4l2_streamparm) is 204.
VIDIOC_S_PARM = 0xC0CC5616



class Sink:
    """Writes fixed-size I420 frames to a v4l2loopback device.

    Every frame from the phone is scaled (keeping its shape) into one fixed
    output size, because a webcam can't change resolution while apps use it.
    Work happens on one background thread so it never stalls the network side.
    Frames that arrive while one is being written wait in a one-frame slot,
    newest wins, which keeps latency low after a burst.
    """

    def __init__(self, path: str, width: int, height: int, fill: bool, mirror: bool, fps: int = 30):
        self.path, self.w, self.h, self.fill, self.mirror, self.fps = path, width, height, fill, mirror, fps
        self.size = width * height * 3 // 2
        self.canvas = np.empty(self.size, dtype=np.uint8)
        self.geometry = None  # (src w, src h) the canvas layout was computed for
        self.layout = None
        self.idle_frame = make_idle_frame(width, height)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sink")
        self.busy = False
        self.pending = None
        self.last_phone_frame = 0.0
        self.frames = 0
        self.dropped = 0
        self.write_error = None
        self.is_device = False
        self.preview: Preview | None = None
        self.fd = self._open()

    def _open(self) -> int:
        st = os.stat(self.path) if os.path.exists(self.path) else None
        if st is not None and stat.S_ISCHR(st.st_mode):
            fd = os.open(self.path, os.O_RDWR)
            pix = struct.pack(
                "=12I",
                self.w, self.h, V4L2_PIX_FMT_YUV420, V4L2_FIELD_NONE,
                self.w, self.size, V4L2_COLORSPACE_REC709, 0, 0,
                V4L2_YCBCR_ENC_709, V4L2_QUANTIZATION_LIM_RANGE, V4L2_XFER_FUNC_709,
            )
            buf = bytearray(struct.pack("=I4x", V4L2_BUF_TYPE_VIDEO_OUTPUT) + pix)
            buf += bytes(208 - len(buf))
            try:
                fcntl.ioctl(fd, VIDIOC_S_FMT, buf)
            except OSError as e:
                os.close(fd)
                if e.errno == errno.EBUSY:
                    raise SystemExit(
                        f"{self.path} is busy: another program is writing to it, or an app "
                        "is still reading it at a different size. Close that app and retry."
                    )
                raise SystemExit(f"{self.path} doesn't accept {self.w}x{self.h} video: {e}")
            # The frame rate apps are told to expect (what they list for the camera).
            parm = struct.pack("=I6I", V4L2_BUF_TYPE_VIDEO_OUTPUT, 0, 0, 1, self.fps, 0, 0)
            try:
                fcntl.ioctl(fd, VIDIOC_S_PARM, bytearray(parm + bytes(204 - len(parm))))
            except OSError as e:
                log.warning("Couldn't set the webcam's frame rate to %d fps: %s", self.fps, e)
            self.is_device = True
            return fd
        # Anything else is treated as a plain file holding the latest frame (for testing).
        return os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)

    # -- called on the event loop --------------------------------------------

    def submit_phone_frame(self, frame) -> None:
        self.last_phone_frame = time.monotonic()
        if self.busy:
            if self.pending is not None:
                self.dropped += 1
            self.pending = frame
            return
        self._run(self._write_phone_frame, frame)

    def submit_idle_frame(self) -> None:
        if not self.busy:
            self._run(self._write, self.idle_frame)

    def _run(self, fn, arg) -> None:
        self.busy = True
        fut = asyncio.get_running_loop().run_in_executor(self.pool, fn, arg)
        fut.add_done_callback(self._done)

    def _done(self, fut) -> None:
        self.busy = False
        if fut.cancelled():
            return
        err = fut.exception()
        if err is not None and repr(err) != self.write_error:
            self.write_error = repr(err)
            log.error("Couldn't write a frame to %s: %s", self.path, err)
        if self.pending is not None:
            frame, self.pending = self.pending, None
            self._run(self._write_phone_frame, frame)

    # -- called on the sink thread -------------------------------------------

    def _write_phone_frame(self, frame) -> None:
        self._write(self._render(frame))
        self.frames += 1

    def _write(self, data) -> None:
        if self.is_device:
            os.write(self.fd, data)
        else:
            os.pwrite(self.fd, data, 0)
        if self.preview is not None and self.preview.clients:
            self.preview.offer(data, self.w, self.h)

    def _render(self, frame) -> memoryview:
        W, H = self.w, self.h
        if (frame.width, frame.height) != self.geometry:
            self.geometry = (frame.width, frame.height)
            self.layout = fit_layout(frame.width, frame.height, W, H, self.fill)
            self.canvas[: W * H] = 16  # black in limited-range YUV
            self.canvas[W * H :] = 128
            log.info("Phone video is %dx%d, sent out as %dx%d", frame.width, frame.height, W, H)
        sw, sh, (sx, sy, dx, dy, cw, ch) = self.layout

        if (frame.width, frame.height) == (W, H) and frame.format.name == "yuv420p" and not self.mirror:
            return memoryview(frame_to_i420(frame))

        small = frame.reformat(width=sw, height=sh, format="yuv420p")
        src = frame_to_i420(small)
        for plane, div in ((0, 1), (1, 2), (2, 2)):
            s = plane_view(src, sw, sh, plane)
            d = plane_view(self.canvas, W, H, plane)
            part = s[sy // div : (sy + ch) // div, sx // div : (sx + cw) // div]
            if self.mirror:
                part = part[:, ::-1]
            d[dy // div : (dy + ch) // div, dx // div : (dx + cw) // div] = part
        return memoryview(self.canvas)

    def close(self) -> None:
        self.pool.shutdown(wait=True)
        os.close(self.fd)


# --------------------------------------------------------------------------
# Preview for the WispCam window
# --------------------------------------------------------------------------

PREVIEW_WIDTH = 640
PREVIEW_FPS = 15
PREVIEW_CLIENTS = 4


def preview_rgb(data, W: int, H: int, reformatter=None) -> tuple[int, int, bytes]:
    """A small RGB copy of an I420 frame, 640 wide (about 4 ms for 1080p)."""
    import av
    from av.video.reformatter import VideoReformatter

    w = min(PREVIEW_WIDTH, W)
    h = even(H * w / W)
    frame = av.VideoFrame.from_ndarray(np.frombuffer(data, dtype=np.uint8).reshape(H * 3 // 2, W), format="yuv420p")
    small = (reformatter or VideoReformatter()).reformat(frame, w, h, "rgb24", src_colorspace="ITU709",
                                                         interpolation="FAST_BILINEAR")
    return w, h, small.to_ndarray().tobytes()


class Preview:
    """Sends small copies of the webcam picture to the WispCam window.

    The socket sits in the private runtime directory (only this user can open
    it), and each connection is checked to come from this user too. The
    service only sends: it never acts on anything a window writes. Frames are
    made only while a window is connected, at most 15 a second, and a window
    that falls behind misses frames rather than piling them up.
    """

    def __init__(self, sink: Sink):
        self.sink = sink
        self.path = runtime_dir() / PREVIEW_SOCKET
        self.clients: set[asyncio.StreamWriter] = set()
        self.server = None
        self.loop = None
        self.last = 0.0
        self.reformatter = None

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.path.unlink(missing_ok=True)
        old = os.umask(0o077)
        try:
            self.server = await asyncio.start_unix_server(self._client, path=str(self.path), limit=4096)
        finally:
            os.umask(old)
        self.sink.preview = self

    async def stop(self) -> None:
        self.sink.preview = None
        if self.server:
            self.server.close()
        for writer in list(self.clients):
            writer.close()
        self.clients.clear()
        self.path.unlink(missing_ok=True)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        try:
            _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        except OSError:
            uid = -1
        if uid != os.getuid() or len(self.clients) >= PREVIEW_CLIENTS:
            writer.close()
            return
        self.clients.add(writer)
        try:
            while await reader.read(4096):
                pass  # nothing is expected from the window: discard it
        except (ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    def offer(self, data, W: int, H: int) -> None:
        """Called on the sink thread after each frame is written."""
        now = time.monotonic()
        if now - self.last < 0.8 / PREVIEW_FPS:  # slack for frames arriving a little early
            return
        self.last = now
        if self.reformatter is None:
            from av.video.reformatter import VideoReformatter
            self.reformatter = VideoReformatter()
        w, h, rgb = preview_rgb(data, W, H, self.reformatter)
        message = PREVIEW_HEADER.pack(PREVIEW_MAGIC, w, h) + rgb
        self.loop.call_soon_threadsafe(self._send, message)

    def _send(self, message: bytes) -> None:
        for writer in list(self.clients):
            if writer.is_closing():
                self.clients.discard(writer)
            elif writer.transport.get_write_buffer_size() < len(message):
                writer.write(message)


def even(n: float) -> int:
    return max(2, int(round(n / 2)) * 2)


def fit_layout(fw: int, fh: int, W: int, H: int, fill: bool):
    """Scale fw x fh into W x H keeping the shape: with bars (fit) or cropped (fill).

    Returns the scaled size and the rectangle to copy: source x/y, destination
    x/y and width/height. All even, so the half-size colour planes line up.
    """
    scale = (max if fill else min)(W / fw, H / fh)
    sw, sh = even(fw * scale), even(fh * scale)
    cw, ch = min(sw, W), min(sh, H)
    sx, sy = even((sw - cw) / 2) if sw > cw else 0, even((sh - ch) / 2) if sh > ch else 0
    dx, dy = even((W - cw) / 2) if W > cw else 0, even((H - ch) / 2) if H > ch else 0
    sx, sy = min(sx, sw - cw), min(sy, sh - ch)
    dx, dy = min(dx, W - cw), min(dy, H - ch)
    return sw, sh, (sx, sy, dx, dy, cw, ch)


def frame_to_i420(frame) -> np.ndarray:
    """The frame's Y, U and V planes packed tightly (no row padding)."""
    w, h = frame.width, frame.height
    out = np.empty(w * h * 3 // 2, dtype=np.uint8)
    for i, (pw, ph) in enumerate(((w, h), (w // 2, h // 2), (w // 2, h // 2))):
        plane = frame.planes[i]
        rows = np.frombuffer(plane, dtype=np.uint8).reshape(-1, plane.line_size)[:ph, :pw]
        plane_view(out, w, h, i)[:] = rows
    return out


def plane_view(buf: np.ndarray, w: int, h: int, plane: int) -> np.ndarray:
    ysize, csize = w * h, (w // 2) * (h // 2)
    if plane == 0:
        return buf[:ysize].reshape(h, w)
    start = ysize + (plane - 1) * csize
    return buf[start : start + csize].reshape(h // 2, w // 2)


def make_idle_frame(W: int, H: int) -> bytes:
    """Dark grey frame with a simple camera outline: shown while no phone is connected."""
    y = np.full((H, W), 28, dtype=np.uint8)
    s = min(W, H) / 1080
    cx, cy = W / 2, H / 2
    yy, xx = np.mgrid[0:H, 0:W]
    bw, bh, r = 300 * s, 200 * s, 30 * s
    # camera body: rounded rectangle outline
    qx = np.clip(np.abs(xx - cx) - (bw / 2 - r), 0, None)
    qy = np.clip(np.abs(yy - cy) - (bh / 2 - r), 0, None)
    d_body = np.hypot(qx, qy) - r
    t = 10 * s
    y[(d_body <= 0) & (d_body > -t)] = 90
    # lens
    d_lens = np.hypot(xx - cx, yy - cy)
    y[(d_lens <= 62 * s) & (d_lens > 62 * s - t)] = 90
    # viewfinder bump
    bump = (np.abs(xx - (cx - bw / 4)) < 40 * s) & (yy > cy - bh / 2 - 36 * s) & (yy <= cy - bh / 2)
    y[bump] = 90
    uv = np.full(W * H // 2, 128, dtype=np.uint8)
    return y.tobytes() + uv.tobytes()



async def idle_loop(sink: Sink) -> None:
    """Keep the webcam alive with a placeholder picture while no phone is sending."""
    while True:
        await asyncio.sleep(1 / 15)
        if time.monotonic() - sink.last_phone_frame > 1.5:
            sink.submit_idle_frame()


async def stats_loop(sink: Sink) -> None:
    last = (time.monotonic(), 0, 0)
    while True:
        await asyncio.sleep(10)
        now, frames, dropped = time.monotonic(), sink.frames, sink.dropped
        fps = (frames - last[1]) / (now - last[0])
        if fps > 0:
            extra = f", skipped {dropped - last[2]} to keep latency low" if dropped > last[2] else ""
            log.info("Receiving %.0f fps%s", fps, extra)
        last = (now, frames, dropped)


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------

def print_qr(text: str) -> None:
    import qrcode

    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
    qr.add_data(text)
    qr.make(fit=True)
    qr.print_ascii(invert=True)
    sys.stdout.flush()


def print_pairing_code(identity: Identity) -> None:
    print()
    print("  Pair a phone: in the WispCam app, tap Scan pairing code and point the phone at this code.")
    print_qr(identity.pairing_code())
    print("  Keep it private: whoever scans it can send video and sound to this computer.")
    print("  (wispcam --forget-phones unpairs every phone.)\n", flush=True)


def print_banner(device: str, size: str, app: bool, mic: bool, browser) -> None:
    print()
    print(f"  Webcam:      {device}  ({size}, shows up as \"{CARD_LABEL}\" in apps)")
    if mic:
        print("  Microphone:  \"WispCam Microphone\" (from the phone app)")
    if app:
        print("  Phone app:   open WispCam on the phone. It connects by itself over Wi-Fi or a USB cable.")
        if not has_paired():
            print("               Not paired yet? Run  wispcam --pair  (or Pair a phone in the WispCam window).")
    if browser is not None:
        print("  Browser:     no app? Scan this with the phone's camera (video only):")
        print_qr(browser.url)
        print(f"    {browser.url}")
        for u in browser.alt_urls:
            print(f"    {u}")
        print("  The first time, the browser warns about the certificate: tap Show Details >")
        print("  visit this website (Safari) or Advanced > Proceed (Chrome).")
    print("  Ctrl+C stops.\n", flush=True)


def parse_size(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d+)x(\d+)", s)
    if not m:
        raise argparse.ArgumentTypeError("use WIDTHxHEIGHT, e.g. 1920x1080")
    w, h = int(m.group(1)), int(m.group(2))
    if w % 4 or h % 4 or not (160 <= w <= 4096 and 120 <= h <= 4096):
        raise argparse.ArgumentTypeError("width and height must be multiples of 4, at most 4096")
    return w, h


def parse_phone(spec: str) -> tuple[str, int]:
    host, _, port = spec.rpartition(":") if spec.count(":") == 1 else (spec, "", "")
    return host or spec, int(port) if port.isdigit() else APP_PORT


SETUP_HELP = f"""No "{CARD_LABEL}" webcam device found. The WispCam package sets it up; open the
WispCam window and choose Set up webcam. Without the package, set it up once with:

  sudo tee /etc/modprobe.d/wispcam.conf <<'EOF'
options v4l2loopback devices=2 video_nr=10,11 card_label="{CARD_LABEL},OBS Virtual Camera" exclusive_caps=1,1
EOF
  echo v4l2loopback | sudo tee /etc/modules-load.d/wispcam.conf
  sudo modprobe -r v4l2loopback; sudo modprobe v4l2loopback

(Or pass --device /dev/videoN to use a loopback device you already have.)"""


async def run(args, sink: Sink, status: StatusFile, identity: Identity, device: str) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    audio = AudioSink()
    link = browser = None
    tasks = [asyncio.create_task(idle_loop(sink)), asyncio.create_task(stats_loop(sink))]
    preview = Preview(sink)
    try:
        try:
            await preview.start()
        except OSError as e:
            log.warning("No preview for the WispCam window: %s", e)
        status.update(state="waiting", webcam=device)
        if not args.no_app:
            if not args.no_mic:
                await audio.start()
            link = AppLink(sink, identity, audio, [parse_phone(p) for p in args.phone], status)
            link.start()
        if args.browser:
            try:
                from wispcam_browser import BrowserMode
            except ImportError as e:
                raise SystemExit(f"Browser mode needs {e.name}: sudo apt install python3-aiortc python3-aiohttp")
            browser = BrowserMode(args, sink, status)
            try:
                await browser.start()
            except OSError as e:
                raise SystemExit(f"Couldn't serve the browser page on port {args.port}: {e.strerror or e}")
        mic = link is not None and not args.no_mic
        if args.service:
            parts = [f"webcam {device} ({sink.w}x{sink.h}, {sink.fps} fps)", "microphone" if mic else "no microphone"]
            if browser:
                parts.append(f"browser page on port {args.port}")
            log.info("WispCam %s running: %s", VERSION, ", ".join(parts))
        else:
            print_banner(device, f"{sink.w}x{sink.h}, {sink.fps} fps", app=link is not None, mic=mic, browser=browser)
        await stop.wait()
    finally:
        # The signal handlers stay until everything is closed, and further stop
        # signals are then ignored: a second Ctrl+C (or a signal sent twice)
        # mustn't interrupt the rest of the cleanup with a traceback.
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await preview.stop()
        if link:
            await link.stop()
        await audio.stop()
        if browser:
            await browser.stop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
            signal.signal(sig, signal.SIG_IGN)


def main() -> None:
    settings = load_settings()
    try:
        default_size = parse_size(settings["size"])
    except argparse.ArgumentTypeError:
        default_size = parse_size(DEFAULT_SETTINGS["size"])

    ap = argparse.ArgumentParser(description="Use your phone as a webcam and microphone, with the WispCam app (or a browser).")
    ap.add_argument("--pair", action="store_true", help="show the code that pairs a phone with this computer")
    ap.add_argument("--forget-phones", action="store_true", help="unpair every phone (they have to scan a new code) and exit")
    ap.add_argument("--device", help=f'v4l2loopback device (default: the one labelled "{CARD_LABEL}")')
    ap.add_argument("--size", type=parse_size, default=default_size, help="webcam resolution (default 1920x1080)")
    ap.add_argument("--fps", type=int, choices=FRAME_RATES, default=settings["fps"],
                    help="frame rate to ask the phone for (default 30; 60 needs an up-to-date phone app)")
    ap.add_argument("--fill", action="store_true", default=settings["fill"], help="crop to fill the frame instead of adding black bars")
    ap.add_argument("--mirror", action="store_true", default=settings["mirror"], help="flip the picture left-right")
    ap.add_argument("--no-mic", action="store_true", default=not settings["mic"], help="don't create the WispCam Microphone input")
    ap.add_argument("--phone", action="append", default=[], metavar="ADDRESS",
                    help="connect to the phone app at this address (when it isn't found automatically)")
    ap.add_argument("--no-app", action="store_true", help="don't look for the phone app")
    ap.add_argument("--browser", action="store_true", default=settings["browser"],
                    help="also serve the browser page, for phones without the app (listens on the network)")
    ap.add_argument("--port", type=int, default=8443, help="HTTPS port for the browser page (default 8443)")
    ap.add_argument("--service", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--start-kbps", type=int, default=3000, help=argparse.SUPPRESS)
    ap.add_argument("--max-kbps", type=int, default=12000, help=argparse.SUPPRESS)
    ap.add_argument("-v", "--verbose", action="store_true", help="show debug logging")
    ap.add_argument("--version", action="version", version=f"WispCam {VERSION}")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s" if args.service else "%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
    )
    if not args.verbose:
        for noisy in ("aiortc", "aioice", "aiohttp.access"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    with config_lock():
        identity = Identity()
        if args.forget_phones:
            identity.forget_phones()
    if args.forget_phones:
        print("Done: phones paired before can't connect any more. Pair them again with  wispcam --pair")
        if is_running():
            print("WispCam is running: restart it to use the new key (systemctl --user restart wispcam).")
        return
    if args.no_app and not args.browser:
        sys.exit("Nothing to do: --no-app without --browser.")

    instance = take_instance_lock()
    if instance is None:
        if args.pair:
            print_pairing_code(identity)
            print("  WispCam is already running: it connects once the phone has scanned the code.\n")
            return
        if args.service:
            log.info("WispCam is already running in a terminal; trying again shortly.")
            sys.exit(75)
        sys.exit("WispCam is already running (in the background, or in another terminal).\n"
                 "Open the WispCam window to see it, or stop the background copy: systemctl --user stop wispcam")
    if args.pair:
        print_pairing_code(identity)

    w, h = args.size
    status = StatusFile()
    status.data = {"state": "starting"}
    status.update(size=f"{w}x{h}", mic=not args.no_mic and not args.no_app, browser_url=None,
                  phone=None, via=None, fps=None, fps_note=None, notice=None, webcam=None, message=None)
    device = args.device or find_loopback_device()
    if not device:
        if not args.service:
            sys.exit(SETUP_HELP)
        log.info("Waiting for the WispCam webcam device: set it up from the WispCam window.")
        status.update(state="no-device")
        # systemd stops services with SIGTERM: leave quietly, like Ctrl+C.
        signal.signal(signal.SIGTERM, lambda _sig, _frame: sys.exit(0))
        try:
            while not (device := find_loopback_device()):
                time.sleep(2)
        except (KeyboardInterrupt, SystemExit):
            status.clear()
            return

    try:
        sink = Sink(device, w, h, args.fill, args.mirror, args.fps)
    except SystemExit as e:
        status.update(state="error", message=str(e.code))
        raise
    try:
        asyncio.run(run(args, sink, status, identity, device))
    except SystemExit as e:
        if isinstance(e.code, str):
            status.update(state="error", message=e.code)
        raise
    finally:
        sink.close()
    status.clear()
    instance.close()


if __name__ == "__main__":
    main()
