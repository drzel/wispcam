"""WispCam's browser mode: a phone opens a web page and sends its camera over WebRTC.

For phones without the WispCam app. It is the only part of WispCam that
listens on the network, so it runs only when switched on (--browser or the
window's "Browser connections"). The page is served over HTTPS with a local
certificate authority limited to private addresses, and a WebRTC offer is
only answered with the secret token from the link (QR code).
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import ipaddress
import json
import logging
import re
import secrets
import socket
import ssl
import subprocess
from pathlib import Path

from aiohttp import web
import aiortc.rtcrtpreceiver
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.codecs import CODECS
from aiortc.mediastreams import MediaStreamError
from aiortc.rate import BandwidthUsage, RemoteBitrateEstimator
from aiortc.rtcrtpparameters import RTCRtpCodecParameters

from wispcam_common import CONFIG_DIR, StatusFile, config_lock, write_atomically

log = logging.getLogger("wispcam")

STATIC = Path(__file__).resolve().parent / "static"


# --------------------------------------------------------------------------
# HTTPS certificate
# --------------------------------------------------------------------------

def local_ipv4s() -> list[str]:
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True, text=True, check=True).stdout
        addrs = [a["local"] for i in json.loads(out) for a in i.get("addr_info", [])]
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        addrs = []
    return [a for a in addrs if not a.startswith("127.")]


def primary_ipv4() -> str | None:
    """The address this computer uses to reach the LAN/internet (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            return None


PRIVATE_NETS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8"]


def ensure_certificates(hostname: str, ips: list[str]) -> tuple[Path, Path, Path]:
    """A small local certificate authority plus a server certificate signed by it.

    Phones only allow camera access on https pages. The authority is limited
    (X.509 name constraints) to private IP ranges and *.local names, so even if
    you trust it on your phone it can't vouch for any real website. The server
    certificate is remade whenever this computer's addresses change.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    ca_key_p, ca_crt_p = CONFIG_DIR / "ca.key", CONFIG_DIR / "ca.crt"
    key_p, crt_p = CONFIG_DIR / "server.key", CONFIG_DIR / "server.crt"
    now = datetime.datetime.now(datetime.timezone.utc)

    def write_key(path: Path, key) -> None:
        data = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        write_atomically(path, data, 0o600)

    def same_key(key, crt) -> bool:
        spki = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return key.public_key().public_bytes(*spki) == crt.public_key().public_bytes(*spki)

    def load_pair(key_path: Path, crt_path: Path):
        """The key and certificate in these files, or (None, None) if missing, unreadable or mismatched."""
        try:
            key = serialization.load_pem_private_key(key_path.read_bytes(), None)
            crt = x509.load_pem_x509_certificate(crt_path.read_bytes())
        except (OSError, ValueError, TypeError):
            return None, None
        return (key, crt) if same_key(key, crt) else (None, None)

    ca_key, ca_crt = load_pair(ca_key_p, ca_crt_p)
    if ca_key is None:
        ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"WispCam on {hostname}")])
        ca_crt = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True
            )
            .add_extension(
                x509.NameConstraints(
                    permitted_subtrees=[x509.IPAddress(ipaddress.ip_network(n)) for n in PRIVATE_NETS]
                    + [x509.DNSName("local"), x509.DNSName("localhost")],
                    excluded_subtrees=None,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        write_key(ca_key_p, ca_key)
        write_atomically(ca_crt_p, ca_crt.public_bytes(serialization.Encoding.PEM))

    wanted_ips = {ipaddress.ip_address(a) for a in ips + ["127.0.0.1"]}
    wanted_dns = {f"{hostname}.local", "localhost"}
    need_new = True
    _, crt = load_pair(key_p, crt_p)
    if crt is not None:
        try:
            san = crt.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            have_ips = set(san.get_values_for_type(x509.IPAddress))
            have_dns = set(san.get_values_for_type(x509.DNSName))
            need_new = (
                not wanted_ips <= have_ips
                or not wanted_dns <= have_dns
                or crt.not_valid_after_utc - now < datetime.timedelta(days=30)
                or crt.issuer != ca_crt.subject
            )
        except x509.ExtensionNotFound:
            pass
    if need_new:
        key = ec.generate_private_key(ec.SECP256R1())
        crt = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{hostname}.local")]))
            .issuer_name(ca_crt.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            # Apple devices refuse server certificates valid for more than 825 days.
            .not_valid_after(now + datetime.timedelta(days=397))
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(d) for d in sorted(wanted_dns)] + [x509.IPAddress(i) for i in sorted(wanted_ips)]
                ),
                critical=False,
            )
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
            )
            .sign(ca_key, hashes.SHA256())
        )
        write_key(key_p, key)
        write_atomically(
            crt_p, crt.public_bytes(serialization.Encoding.PEM) + ca_crt.public_bytes(serialization.Encoding.PEM)
        )
    return ca_crt_p, crt_p, key_p


def load_token() -> str:
    """A secret that goes in the QR code link, so other devices on your network can't send video."""
    p = CONFIG_DIR / "token"
    if p.exists():
        tok = p.read_text().strip()
        if len(tok) >= 16:
            return tok
    tok = secrets.token_urlsafe(12)
    write_atomically(p, (tok + "\n").encode(), 0o600)
    return tok



# --------------------------------------------------------------------------
# WebRTC
# --------------------------------------------------------------------------

def tune_codecs() -> None:
    """Let the phone send H.264 above 720p and in its Constrained High profile.

    aiortc announces H.264 level 3.1 (720p30) by default; the decoder
    (libavcodec) has no such limit, so announce level 5.2 instead.
    """
    video = CODECS["video"]
    for c in video:
        if c.mimeType == "video/H264":
            c.parameters["profile-level-id"] = str(c.parameters["profile-level-id"])[:4] + "34"
    base = next((c for c in video if c.mimeType == "video/H264"), None)
    if base is None or any(str(c.parameters.get("profile-level-id", "")).startswith("640c") for c in video):
        return
    used = {c.payloadType for c in video}
    pt = next(p for p in range(96, 127) if p not in used and p + 1 not in used)
    high = copy.deepcopy(base)
    high.payloadType = pt
    high.parameters = {**base.parameters, "profile-level-id": "640c34"}
    video.append(high)
    video.append(RTCRtpCodecParameters(mimeType="video/rtx", clockRate=90000, payloadType=pt + 1, parameters={"apt": pt}))


class HomeNetworkEstimator(RemoteBitrateEstimator):
    """Bandwidth feedback (REMB) that lets the phone use a home network's bandwidth.

    aiortc's estimator never reports much more than 1.5x what is already
    arriving, and browsers can only probe for more bandwidth with
    transport-wide feedback, which aiortc doesn't implement. So the picture
    would start at ~300 kbps and take a minute to look good. Instead, report
    a generous ceiling unless aiortc sees the network queueing up (rising
    delay), when its lower figure is passed on. The browser still backs off
    on packet loss by itself, and never exceeds the page's own bitrate cap.
    """

    ceiling_bps = 12_000_000

    def __init__(self) -> None:
        super().__init__()
        self._sent_first = False

    def add(self, arrival_time_ms, abs_send_time, payload_size, ssrc):
        result = super().add(arrival_time_ms, abs_send_time, payload_size, ssrc)
        if self.detector.state() == BandwidthUsage.OVERUSING:
            return result
        if result is None and self._sent_first:
            return None
        self._sent_first = True
        ssrcs = result[1] if result else list(self.ssrcs.keys())
        return max(result[0] if result else 0, self.ceiling_bps), ssrcs


def hint_bitrate(sdp: str, start_kbps: int, max_kbps: int) -> str:
    """Ask the phone's WebRTC stack to start at a decent bitrate instead of ramping up from ~300 kbps."""
    hint = f"x-google-start-bitrate={start_kbps};x-google-max-bitrate={max_kbps}"
    video_pts: set[str] = set()
    in_video = False
    lines = sdp.split("\r\n")
    for line in lines:
        if line.startswith("m="):
            in_video = line.startswith("m=video")
        elif in_video and line.startswith("a=rtpmap:"):
            pt, enc = line[len("a=rtpmap:") :].split(" ", 1)
            if enc.split("/")[0].upper() in ("H264", "VP8", "VP9", "AV1"):
                video_pts.add(pt)
    out = []
    for line in lines:
        m = re.match(r"a=fmtp:(\d+) ", line)
        if m and m.group(1) in video_pts:
            line = f"{line};{hint}"
            video_pts.discard(m.group(1))
        out.append(line)
        if line.startswith("a=rtpmap:"):
            pt = line[len("a=rtpmap:") :].split(" ", 1)[0]
            if pt in video_pts and not any(l.startswith(f"a=fmtp:{pt} ") for l in lines):
                out.append(f"a=fmtp:{pt} {hint}")
                video_pts.discard(pt)
    return "\r\n".join(out)


class Server:
    def __init__(self, args, sink, token: str, ca_path: Path, status: StatusFile):
        self.args, self.sink, self.token, self.ca_path, self.status = args, sink, token, ca_path, status
        self.pc: RTCPeerConnection | None = None
        self.tasks: set[asyncio.Task] = set()  # strong references, or asyncio may drop them

    async def index(self, request: web.Request) -> web.StreamResponse:
        resp = web.FileResponse(STATIC / "index.html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def ca(self, request: web.Request) -> web.Response:
        return web.Response(
            body=self.ca_path.read_bytes(),
            content_type="application/x-x509-ca-cert",
            headers={"Content-Disposition": 'attachment; filename="WispCam.crt"'},
        )

    async def offer(self, request: web.Request) -> web.Response:
        try:
            params = await request.json()
            sdp, kind = str(params["sdp"]), str(params["type"])
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest(text="bad offer")
        if not secrets.compare_digest(str(params.get("token", "")), self.token):
            log.warning("Refused a phone at %s: wrong or missing link key", request.remote)
            raise web.HTTPForbidden(text="wrong key: scan the QR code again")

        if self.pc is not None:
            log.info("New connection from %s replaces the current one", request.remote)
            await self.pc.close()

        # No STUN/TURN servers: phone and computer are on the same network.
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.pc = pc
        who = request.remote or "phone"
        ua = request.headers.get("User-Agent", "")
        device = "iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua else "browser"

        @pc.on("track")
        def on_track(track):
            if track.kind == "video":
                task = asyncio.ensure_future(self.consume(track, pc))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)

        @pc.on("connectionstatechange")
        async def on_state():
            state = pc.connectionState
            if state == "connected":
                log.info("%s at %s connected", device, who)
                self.status.update(state="connected", phone=f"{device} browser", via="browser", notice=None)
            elif state in ("failed", "closed"):
                if state == "failed":
                    log.info("%s at %s lost the connection", device, who)
                await pc.close()
                if self.pc is pc:
                    self.pc = None
                    if self.status.data.get("via") == "browser":
                        self.status.update(state="waiting", phone=None, via=None)

        await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=kind))
        await pc.setLocalDescription(await pc.createAnswer())
        answer = hint_bitrate(pc.localDescription.sdp, self.args.start_kbps, self.args.max_kbps)
        return web.json_response({"sdp": answer, "type": pc.localDescription.type})

    async def consume(self, track, pc: RTCPeerConnection) -> None:
        while True:
            try:
                frame = await track.recv()
            except MediaStreamError:
                return
            if self.pc is not pc:
                return
            self.sink.submit_phone_frame(frame)

    async def shutdown(self, app) -> None:
        if self.pc is not None:
            await self.pc.close()



class BrowserMode:
    """The HTTPS server for browser mode."""

    def __init__(self, args, sink, status: StatusFile):
        self.args, self.sink, self.status = args, sink, status
        self.runner: web.AppRunner | None = None
        self.url: str | None = None
        self.alt_urls: list[str] = []

    async def start(self) -> None:
        hostname = socket.gethostname().split(".")[0]
        ips = local_ipv4s()
        with config_lock():
            ca_p, crt_p, key_p = ensure_certificates(hostname, ips)
            token = load_token()
        tune_codecs()
        HomeNetworkEstimator.ceiling_bps = self.args.max_kbps * 1000
        aiortc.rtcrtpreceiver.RemoteBitrateEstimator = HomeNetworkEstimator

        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(crt_p, key_p)

        server = Server(self.args, self.sink, token, ca_p, self.status)
        app = web.Application(client_max_size=256 * 1024)
        app.router.add_get("/", server.index)
        app.router.add_get("/WispCam.crt", server.ca)
        app.router.add_post("/offer", server.offer)
        app.on_shutdown.append(server.shutdown)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, port=self.args.port, ssl_context=ctx).start()

        primary = primary_ipv4() or (ips[0] if ips else "127.0.0.1")
        self.url = f"https://{primary}:{self.args.port}/#k={token}"
        self.alt_urls = [f"https://{hostname}.local:{self.args.port}/#k={token}"]
        self.status.update(browser_url=self.url)

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
        self.status.update(browser_url=None)
