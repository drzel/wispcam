"""Shared by the WispCam service and its window: paths, settings, pairing identity, status.

Standard library only, so the window starts without loading the video code.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import re
import secrets
import socket
import struct
import time
import urllib.parse
import uuid
from pathlib import Path

VERSION = "0.3.1"
APP_ID = "com.fishersghoststudios.WispCam"
CARD_LABEL = "WispCam"
SERVICE_UNIT = "wispcam.service"
PROTOCOL = 2
KEY_BYTES = 32

# The window's live picture. The service sends small RGB frames over a Unix
# socket in the private runtime directory, and only sends: each frame is this
# header (magic, width, height) followed by width*height*3 bytes.
PREVIEW_SOCKET = "preview.sock"
PREVIEW_HEADER = struct.Struct("!4sHH")
PREVIEW_MAGIC = b"WPV1"
PREVIEW_MAX = (1280, 720)

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "wispcam"
SETTINGS_FILE = CONFIG_DIR / "settings.json"

SIZES = ("1280x720", "1920x1080")
FRAME_RATES = (30, 60)
DEFAULT_SETTINGS = {
    "size": "1920x1080",
    "fps": 30,
    "fill": False,
    "mirror": False,
    "mic": True,
    # The browser page is the only part that listens on the network, so it's off unless asked for.
    "browser": False,
}


def runtime_dir() -> Path:
    """Private per-login directory for the status file and the one-copy lock."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    path = Path(base) / "wispcam" if base else CONFIG_DIR / "run"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def ensure_config_dir() -> None:
    """The config directory holds keys: only its owner may read it."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if CONFIG_DIR.stat().st_mode & 0o077:
        CONFIG_DIR.chmod(0o700)


@contextlib.contextmanager
def config_lock():
    """Copies starting at once take turns creating the files in CONFIG_DIR."""
    ensure_config_dir()
    with open(CONFIG_DIR / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def write_atomically(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Replace the file in one step, so a reader never sees half of it."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        stored = json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return settings
    if isinstance(stored, dict):
        for key, default in DEFAULT_SETTINGS.items():
            value = stored.get(key)
            if type(value) is type(default) and (key != "size" or re.fullmatch(r"\d+x\d+", value)) \
                    and (key != "fps" or value in FRAME_RATES):
                settings[key] = value
    return settings


def save_settings(settings: dict) -> None:
    ensure_config_dir()
    clean = {k: settings.get(k, v) for k, v in DEFAULT_SETTINGS.items()}
    write_atomically(SETTINGS_FILE, (json.dumps(clean, indent=2) + "\n").encode())


# --------------------------------------------------------------------------
# Pairing
# --------------------------------------------------------------------------

class Identity:
    """This computer as phones know it: a fixed id plus a secret key.

    A phone learns both by scanning the pairing code. Every connection is then
    TLS with that key (pre-shared key, plus ephemeral ECDH for forward secrecy),
    so the key itself never crosses the network, nothing without it can connect,
    and nothing on the network can watch or alter the stream. Call with
    config_lock() held.
    """

    def __init__(self):
        ensure_config_dir()
        self.name = socket.gethostname().split(".")[0][:64] or "Computer"
        self.id = self._load_id()
        self.key = self._load_key()

    @staticmethod
    def _load_id() -> str:
        p = CONFIG_DIR / "id"
        try:
            ident = str(uuid.UUID(p.read_text().strip()))
        except (OSError, ValueError):
            ident = str(uuid.uuid4())
            write_atomically(p, (ident + "\n").encode())
        return ident

    @staticmethod
    def _load_key() -> bytes:
        p = CONFIG_DIR / "link.key"
        try:
            key = p.read_bytes()
            if len(key) == KEY_BYTES:
                if p.stat().st_mode & 0o077:
                    p.chmod(0o600)
                return key
        except OSError:
            pass
        return Identity._new_key()

    @staticmethod
    def _new_key() -> bytes:
        key = secrets.token_bytes(KEY_BYTES)
        write_atomically(CONFIG_DIR / "link.key", key, 0o600)
        with contextlib.suppress(FileNotFoundError):
            (CONFIG_DIR / "paired").unlink()
        return key

    def forget_phones(self) -> None:
        """New key: every phone paired so far stops working until it scans the new code."""
        self.key = self._new_key()

    def pairing_code(self) -> str:
        """What the QR code holds. Anyone who has it can send video to this computer."""
        key = base64.urlsafe_b64encode(self.key).rstrip(b"=").decode()
        query = urllib.parse.urlencode({"v": PROTOCOL, "id": self.id, "k": key, "n": self.name})
        return f"wispcam://pair?{query}"


def mark_paired() -> None:
    """Remember that a phone has connected with the current key (the window stops suggesting pairing)."""
    with contextlib.suppress(OSError):
        (CONFIG_DIR / "paired").touch()


def has_paired() -> bool:
    return (CONFIG_DIR / "paired").exists()


# --------------------------------------------------------------------------
# One copy at a time, and its status for the window
# --------------------------------------------------------------------------

def take_instance_lock(attempts: int = 20):
    """The lock that says WispCam is running, or None if another copy holds it."""
    f = open(runtime_dir() / "instance.lock", "a")
    for _ in range(attempts):
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            time.sleep(0.1)  # the window checks the lock for an instant
    f.close()
    return None


def is_running() -> bool:
    path = runtime_dir() / "instance.lock"
    try:
        with open(path, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


class StatusFile:
    """What the running copy is doing, for the window to show."""

    def __init__(self):
        self.path = runtime_dir() / "status.json"
        self.data: dict = {"state": "starting"}

    def update(self, **changes) -> None:
        if all(self.data.get(k) == v for k, v in changes.items()):
            return
        self.data.update(changes)
        try:
            write_atomically(self.path, json.dumps(self.data).encode())
        except OSError:
            pass

    def clear(self) -> None:
        with contextlib.suppress(OSError):
            self.path.unlink()


def read_status() -> dict:
    try:
        data = json.loads((runtime_dir() / "status.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def find_loopback_device() -> str | None:
    """The /dev/videoN whose v4l2loopback card label is WispCam."""
    base = Path("/sys/class/video4linux")
    if not base.is_dir():
        return None
    for dev in sorted(base.iterdir(), key=lambda p: int(re.sub(r"\D", "", p.name) or 0)):
        try:
            name = (dev / "name").read_text().strip()
        except OSError:
            continue
        if name == CARD_LABEL:
            return f"/dev/{dev.name}"
    return None
