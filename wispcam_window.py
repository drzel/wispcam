#!/usr/bin/env python3
"""The WispCam window: what the background service is doing, pairing, and settings.

WispCam itself runs as a systemd user service (wispcam.service). This window
reads its status file, starts it, restarts it when a setting changes, shows
the pairing code, and shows a small live copy of the webcam picture. It never runs anything as root except the package's
webcam setup helper, through pkexec, when you press Set up webcam.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

import wispcam_common as common  # noqa: E402

SETUP_HELPER = "/usr/libexec/wispcam/setup-webcam"
SIZES = [("1280x720", "1280 × 720"), ("1920x1080", "1920 × 1080")]
VIA = {"usb": "USB cable", "wifi": "Wi-Fi", "browser": "browser"}
CSS = ".preview { border-radius: 12px; background: black; }"


def systemctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def qr_code(text: str, size: int = 264) -> Gtk.Widget:
    """A QR code drawn black on white (whatever the theme), with its quiet zone."""
    import qrcode

    qr = qrcode.QRCode(border=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    n = len(matrix)

    def draw(_area, cr, width, height):
        cell = max(1, min(width, height) // n)
        ox, oy = (width - cell * n) // 2, (height - cell * n) // 2
        cr.set_source_rgb(1, 1, 1)
        cr.paint()
        cr.set_source_rgb(0, 0, 0)
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    cr.rectangle(ox + x * cell, oy + y * cell, cell, cell)
        cr.fill()

    area = Gtk.DrawingArea(content_width=size, content_height=size, halign=Gtk.Align.CENTER)
    area.set_draw_func(draw)
    area.set_accessible_role(Gtk.AccessibleRole.IMG)
    area.update_property([Gtk.AccessibleProperty.LABEL], ["Pairing code"])
    return area


def recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray(size)
    view, got = memoryview(buf), 0
    while got < size:
        n = sock.recv_into(view[got:])
        if n == 0:
            raise EOFError
        got += n
    return bytes(buf)


class PreviewPicture(Gtk.Picture):
    """The live picture: as wide as the window allows, always 16:9 like the webcam.

    A plain Gtk.Picture that may shrink asks for no height at all, and in a
    scrolling page that's what it gets.
    """

    def do_measure(self, orientation: Gtk.Orientation, for_size: int):
        if orientation == Gtk.Orientation.VERTICAL:
            height = for_size * 9 // 16 if for_size > 0 else 360
            return height, height, -1, -1
        return 0, 640, -1, -1


class PreviewReader:
    """Shows the service's small copies of the webcam picture in a Gtk.Picture.

    A thread reads them from the service's socket, which is in the private
    runtime directory, and the newest one is drawn on the main loop. Frames
    that arrive faster than GTK draws them are skipped. Anything that doesn't
    look like a preview frame ends the connection.
    """

    def __init__(self, picture: Gtk.Picture, on_change):
        self.picture = picture
        self.on_change = on_change
        self.sock: socket.socket | None = None
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.latest = None
        self.scheduled = False
        self.has_frame = False

    def start(self) -> None:
        if self.sock is not None or (self.thread and self.thread.is_alive()):
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2)
        try:
            sock.connect(str(common.runtime_dir() / common.PREVIEW_SOCKET))
        except OSError:
            sock.close()
            return
        sock.settimeout(None)
        self.sock = sock
        self.thread = threading.Thread(target=self._read, args=(sock,), name="preview", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)  # wakes the thread, which closes it
            except OSError:
                pass
            self.sock = None
        self.has_frame = False
        self.picture.set_paintable(None)

    def _read(self, sock: socket.socket) -> None:
        header = common.PREVIEW_HEADER
        max_w, max_h = common.PREVIEW_MAX
        try:
            while True:
                magic, w, h = header.unpack(recv_exact(sock, header.size))
                if magic != common.PREVIEW_MAGIC or not (0 < w <= max_w and 0 < h <= max_h):
                    break
                frame = (sock, w, h, recv_exact(sock, w * h * 3))
                with self.lock:
                    self.latest = frame
                    if self.scheduled:
                        continue
                    self.scheduled = True
                GLib.idle_add(self._show)
        except (OSError, EOFError):
            pass
        finally:
            sock.close()
            GLib.idle_add(self._ended, sock)

    def _show(self) -> bool:
        with self.lock:
            frame, self.latest, self.scheduled = self.latest, None, False
        if frame is None or frame[0] is not self.sock:
            return False
        _sock, w, h, data = frame
        self.picture.set_paintable(Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(data), w * 3))
        if not self.has_frame:
            self.has_frame = True
            self.on_change()
        return False

    def _ended(self, sock: socket.socket) -> bool:
        if sock is self.sock:  # the service went away (restarted, say): try again on the next refresh
            self.stop()
            self.on_change()
        return False


class Window(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="WispCam", default_width=480, default_height=760)
        self.installed = systemctl("cat", common.SERVICE_UNIT).returncode == 0
        first_run = not common.SETTINGS_FILE.exists()
        self.settings = common.load_settings()
        if first_run:
            common.save_settings(self.settings)
        self.restart_timer = 0
        self.pair_dialog: Adw.Dialog | None = None
        self.pair_dialog_phone = None
        self.setting_up = False
        self.last_state = None

        self.toasts = Adw.ToastOverlay()
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        menu = Gio.Menu()
        menu.append("Stop WispCam", "win.stop")
        menu.append("About WispCam", "win.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Menu"))
        view.add_top_bar(header)
        self.toasts.set_child(view)
        self.set_content(self.toasts)
        for name, handler in (("stop", self.on_stop), ("about", self.on_about)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24, margin_top=12, margin_bottom=24,
                       margin_start=12, margin_end=12)
        clamp = Adw.Clamp(maximum_size=560, child=page)
        view.set_content(Gtk.ScrolledWindow(child=clamp, hscrollbar_policy=Gtk.PolicyType.NEVER))

        page.append(self.build_status())
        page.append(self.build_phone_group())
        page.append(self.build_webcam_group())
        page.append(self.build_browser_group())
        page.append(self.build_startup_group())

        if self.installed and not common.is_running():
            systemctl("enable", "--now", common.SERVICE_UNIT) if first_run else systemctl("start", common.SERVICE_UNIT)
        self.connect("notify::suspended", lambda *_: self.refresh())
        self.refresh()
        GLib.timeout_add_seconds(1, self.refresh)

    # -- building -------------------------------------------------------------

    def build_status(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=12)
        self.preview = PreviewPicture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, visible=False,
                                      overflow=Gtk.Overflow.HIDDEN, margin_bottom=4, css_classes=["preview"])
        self.preview.set_accessible_role(Gtk.AccessibleRole.IMG)
        self.preview.update_property([Gtk.AccessibleProperty.LABEL], ["Webcam preview"])
        self.preview_reader = PreviewReader(self.preview, self.show_preview)
        box.append(self.preview)
        self.status_icon = Gtk.Image(pixel_size=64, margin_bottom=4)
        self.status_title = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, css_classes=["title-1"])
        self.status_text = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, css_classes=["body"])
        self.status_notice = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, css_classes=["caption", "warning"])
        self.status_button = Gtk.Button(halign=Gtk.Align.CENTER, margin_top=8, css_classes=["pill", "suggested-action"])
        self.status_button.connect("clicked", self.on_status_button)
        for w in (self.status_icon, self.status_title, self.status_text, self.status_notice, self.status_button):
            box.append(w)
        return box

    def build_phone_group(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup(title="Phones")
        pair = Adw.ActionRow(title="Pair a phone", subtitle="Show the code to scan with the WispCam app")
        button = Gtk.Button(label="Show Code", valign=Gtk.Align.CENTER)
        button.connect("clicked", self.on_pair)
        pair.add_suffix(button)
        pair.set_activatable_widget(button)
        group.add(pair)
        forget = Adw.ActionRow(title="Unpair all phones", subtitle="They connect again only after scanning a new code")
        button = Gtk.Button(label="Unpair…", valign=Gtk.Align.CENTER, css_classes=["destructive-action"])
        button.connect("clicked", self.on_forget)
        forget.add_suffix(button)
        group.add(forget)
        return group

    def build_webcam_group(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup(title="Webcam and Microphone")
        sizes = Gtk.StringList.new([label for _, label in SIZES])
        self.size_row = Adw.ComboRow(title="Resolution", model=sizes)
        keys = [k for k, _ in SIZES]
        self.size_row.set_selected(keys.index(self.settings["size"]) if self.settings["size"] in keys else 1)
        self.size_row.connect("notify::selected", lambda row, _p: self.change("size", keys[row.get_selected()]))
        group.add(self.size_row)
        rates = list(common.FRAME_RATES)
        self.fps_row = Adw.ComboRow(title="Frame rate", subtitle="60 is smoother for recordings. Video calls use 30.",
                                    model=Gtk.StringList.new([f"{r} fps" for r in rates]))
        self.fps_row.set_selected(rates.index(self.settings["fps"]) if self.settings["fps"] in rates else 0)
        self.fps_row.connect("notify::selected", lambda row, _p: self.change("fps", rates[row.get_selected()]))
        group.add(self.fps_row)
        group.add(self.switch("mirror", "Mirror", "Flip the picture left to right"))
        group.add(self.switch("fill", "Fill the frame", "Crop the picture instead of adding black bars"))
        group.add(self.switch("mic", "Microphone", "Sound from the phone, as “WispCam Microphone”"))
        return group

    def build_browser_group(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup(
            title="Phones Without the App",
            description="Any phone can send video from its web browser. This opens a page on this computer "
            "to devices on your network, protected by a secret link.",
        )
        group.add(self.switch("browser", "Browser connections", "Off unless you need it"))
        self.browser_row = Adw.ActionRow(title="Browser link", subtitle="Scan it with the phone’s camera")
        button = Gtk.Button(label="Show Code", valign=Gtk.Align.CENTER)
        button.connect("clicked", self.on_browser_code)
        self.browser_row.add_suffix(button)
        self.browser_row.set_activatable_widget(button)
        group.add(self.browser_row)
        return group

    def build_startup_group(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup()
        self.autostart = Adw.SwitchRow(title="Start at login", subtitle="Wait for your phone in the background")
        if self.installed:
            self.autostart.set_active(systemctl("is-enabled", common.SERVICE_UNIT).stdout.strip() == "enabled")
        else:
            self.autostart.set_sensitive(False)
            self.autostart.set_subtitle("Available when WispCam is installed as a package")
        self.autostart.connect("notify::active", self.on_autostart)
        group.add(self.autostart)
        return group

    def switch(self, key: str, title: str, subtitle: str) -> Adw.SwitchRow:
        row = Adw.SwitchRow(title=title, subtitle=subtitle, active=bool(self.settings[key]))
        row.connect("notify::active", lambda r, _p: self.change(key, r.get_active()))
        return row

    # -- status ---------------------------------------------------------------

    def refresh(self) -> bool:
        running = common.is_running()
        status = common.read_status()
        state = status.get("state") if running else ("error" if status.get("state") == "error" else "off")
        paired = common.has_paired()
        icon, title, text, button = "camera-web-symbolic", "", "", None

        if state == "off":
            icon, title = "media-playback-stop-symbolic", "WispCam is off"
            text = "Start it to use your phone as a webcam." if self.installed else "Run wispcam in a terminal to start it."
            button = "Start" if self.installed else None
        elif state == "error":
            icon, title = "dialog-warning-symbolic", "WispCam stopped"
            text = status.get("message") or "Something went wrong."
            button = "Start" if self.installed else None
        elif state == "starting":
            title, text = "Starting…", ""
        elif state == "no-device":
            icon, title = "dialog-warning-symbolic", "Set up the webcam"
            text = "WispCam needs its virtual webcam device. Setting it up asks for your password."
            button = "Setting Up…" if self.setting_up else "Set Up Webcam"
        elif state == "connected":
            icon, title = "camera-video-symbolic", "Connected"
            text = f"{status.get('phone') or 'Phone'} · {VIA.get(status.get('via'), 'Wi-Fi')}"
            if status.get("fps"):
                text += f" · {status['fps']} fps"
            if status.get("webcam"):
                text += f"\nApps can use the “{common.CARD_LABEL}” camera"
                if status.get("mic"):
                    text += " and microphone"
                text += "."
        elif not paired:
            icon, title = "phone-symbolic", "Pair your phone"
            text = ("Install WispCam on your iPhone, tap Scan pairing code, and point the phone at the code. "
                    "You only do this once.")
            button = "Pair a Phone"
        else:
            title = "Ready"
            text = "Open WispCam on your phone. It connects by itself over Wi-Fi or a USB cable."

        # The live picture, while a phone is connected and the window can be seen.
        if state == "connected" and not self.props.suspended:
            self.preview_reader.start()
        else:
            self.preview_reader.stop()
        self.show_preview()
        self.status_icon.set_from_icon_name(icon)
        self.status_title.set_label(title)
        self.status_text.set_label(text)
        self.status_text.set_visible(bool(text))
        notice = status.get("notice") if running and state != "connected" else None
        if running and state == "connected":
            notice = status.get("fps_note")
        self.status_notice.set_label(notice or "")
        self.status_notice.set_visible(bool(notice))
        self.status_button.set_visible(button is not None)
        if button:
            self.status_button.set_label(button)
            self.status_button.set_sensitive(not self.setting_up)

        self.browser_url = status.get("browser_url") if running else None
        self.browser_row.set_visible(bool(self.browser_url))

        if self.pair_dialog is not None and state == "connected" and status.get("phone") != self.pair_dialog_phone:
            self.pair_dialog.close()
            self.toast(f"Paired with {status.get('phone') or 'your phone'}")
        self.last_state = state
        return True

    def show_preview(self) -> None:
        live = self.preview_reader.has_frame
        self.preview.set_visible(live)
        self.status_icon.set_visible(not live)

    def on_status_button(self, _button) -> None:
        label = self.status_button.get_label()
        if label == "Start":
            result = systemctl("start", common.SERVICE_UNIT)
            if result.returncode != 0:
                self.toast("Couldn’t start WispCam: " + (result.stderr.strip() or "unknown error"))
        elif label == "Set Up Webcam":
            self.setup_webcam()
        elif label == "Pair a Phone":
            self.on_pair()
        GLib.timeout_add(300, lambda: self.refresh() and False)

    # -- actions --------------------------------------------------------------

    def change(self, key: str, value) -> None:
        if self.settings.get(key) == value:
            return
        self.settings[key] = value
        common.save_settings(self.settings)
        if self.restart_timer:
            GLib.source_remove(self.restart_timer)
        self.restart_timer = GLib.timeout_add(700, self.apply_settings)

    def apply_settings(self) -> bool:
        self.restart_timer = 0
        if self.installed and common.is_running():
            systemctl("try-restart", common.SERVICE_UNIT)
            self.toast("Settings applied")
        elif common.is_running():
            self.toast("Restart wispcam to apply the change")
        return False

    def on_autostart(self, row, _param) -> None:
        verb = "enable" if row.get_active() else "disable"
        result = systemctl(verb, common.SERVICE_UNIT)
        if result.returncode != 0:
            self.toast(f"Couldn’t {verb} start at login")

    def on_pair(self, *_args) -> None:
        with common.config_lock():
            code = common.Identity().pairing_code()
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin_top=12, margin_bottom=24,
                          margin_start=24, margin_end=24)
        content.append(Gtk.Label(
            label="In the WispCam app on your phone, tap Scan pairing code and point the phone at this code.",
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=40))
        frame = Gtk.Frame(child=qr_code(code), halign=Gtk.Align.CENTER, css_classes=["view"])
        content.append(frame)
        content.append(Gtk.Label(
            label="Keep it private: whoever scans it can send video and sound to this computer.",
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=40, css_classes=["caption", "dim-label"]))
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(Adw.HeaderBar())
        dialog = Adw.Dialog(title="Pair a Phone", child=view, content_width=380)
        self.pair_dialog = dialog
        self.pair_dialog_phone = common.read_status().get("phone")
        dialog.connect("closed", lambda _d: setattr(self, "pair_dialog", None))
        dialog.present(self)

    def on_browser_code(self, *_args) -> None:
        if not self.browser_url:
            return
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin_top=12, margin_bottom=24,
                          margin_start=24, margin_end=24)
        content.append(Gtk.Label(label="Scan with the phone’s camera, then allow the camera in the browser.",
                                 wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=40))
        content.append(Gtk.Frame(child=qr_code(self.browser_url), halign=Gtk.Align.CENTER, css_classes=["view"]))
        content.append(Gtk.Label(
            label="The first time, the browser warns about the certificate: tap Show Details › visit this "
            "website (Safari) or Advanced › Proceed (Chrome).",
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=40, css_classes=["caption", "dim-label"]))
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(Adw.HeaderBar())
        Adw.Dialog(title="Browser Link", child=view, content_width=380).present(self)

    def on_forget(self, _button) -> None:
        dialog = Adw.AlertDialog(
            heading="Unpair all phones?",
            body="Phones paired with this computer stop connecting until they scan the new pairing code.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("unpair", "Unpair")
        dialog.set_response_appearance("unpair", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self.on_forget_response)
        dialog.present(self)

    def on_forget_response(self, _dialog, response: str) -> None:
        if response != "unpair":
            return
        with common.config_lock():
            common.Identity().forget_phones()
        if self.installed and common.is_running():
            systemctl("restart", common.SERVICE_UNIT)
        elif common.is_running():
            self.toast("Restart wispcam for the change to take effect")
        self.toast("All phones unpaired")
        self.refresh()

    def setup_webcam(self) -> None:
        if not os.path.exists(SETUP_HELPER):
            self.toast("The webcam setup comes with the WispCam package")
            return
        self.setting_up = True
        self.refresh()
        flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE
        try:
            proc = Gio.Subprocess.new(["pkexec", SETUP_HELPER], flags)
        except GLib.Error as e:
            self.setting_up = False
            self.toast(f"Couldn’t run the setup: {e.message}")
            return
        proc.communicate_utf8_async(None, None, self.on_setup_done)

    def on_setup_done(self, proc: Gio.Subprocess, result) -> None:
        self.setting_up = False
        try:
            _ok, out, _err = proc.communicate_utf8_finish(result)
        except GLib.Error as e:
            out = e.message
        code = proc.get_exit_status()
        lines = [line for line in (out or "").splitlines() if line.strip()]
        if code == 0:
            self.toast(lines[-1] if lines else "The webcam is ready")
        elif code in (126, 127):  # pkexec: dialog dismissed or not authorised
            self.toast("Webcam setup cancelled")
        else:
            alert = Adw.AlertDialog(heading="Couldn’t set up the webcam", body="\n".join(lines) or f"Error {code}")
            alert.add_response("close", "Close")
            alert.present(self)
        self.refresh()

    def on_stop(self, *_args) -> None:
        if self.installed:
            systemctl("stop", common.SERVICE_UNIT)
            self.toast("WispCam stopped. It starts again at your next login if Start at login is on.")
        else:
            self.toast("Stop wispcam in its terminal with Ctrl+C")
        self.refresh()

    def on_about(self, *_args) -> None:
        Adw.AboutDialog(
            application_name="WispCam",
            application_icon=common.APP_ID,
            version=common.VERSION,
            developer_name="drzel",
            license_type=Gtk.License.MIT_X11,
            website="https://github.com/drzel/wispcam",
            comments="Use your phone as a webcam and microphone. Free, open source, no watermark.",
        ).present(self)

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=common.APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self) -> None:
        window = self.get_active_window() or Window(self)
        window.present()


def main() -> int:
    Gtk.Window.set_default_icon_name(common.APP_ID)
    return App().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
