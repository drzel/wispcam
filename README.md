# WispCam

Use your phone as a webcam and microphone on Linux. Free, open source, no watermark.

- **WispCam app (iPhone):** over Wi-Fi or a USB cable, with sound. Pair once by scanning a code; after that it connects by itself whenever the app is open.
- **Browser (any phone, no app):** optional. The phone sends its camera from a web page over WebRTC. Video only.

The video goes to a [v4l2loopback](https://github.com/umlaeute/v4l2loopback) device, which Zoom, Meet, Teams, Discord, OBS and every other app see as an ordinary webcam called **WispCam**. Sound from the app appears as an input called **WispCam Microphone**.

## Install (Debian 13 and later)

Download `wispcam_*_all.deb` from the [latest release](https://github.com/drzel/wispcam/releases/latest), then:

```sh
sudo apt install ./wispcam_*_all.deb
```

(apt may note that the download was done "unsandboxed as root": harmless, it only means apt's own user can't read your Downloads folder.) Or build the package yourself with `packaging/build-deb.sh`, which writes it to `dist/`.

The package brings in what WispCam needs (the v4l2loopback driver, Avahi, usbmuxd, PipeWire tools) and creates the WispCam webcam (`/dev/video10`, plus `/dev/video11` left free for OBS's own virtual camera).

Then open **WispCam** from your applications. It starts WispCam in the background (and at every login, unless you switch that off), and shows what it's doing.

## Pair your phone (once)

1. Install the WispCam app on the iPhone. It isn't on the App Store yet: build it yourself, see [The iPhone app](#the-iphone-app).
2. In the WispCam window choose **Pair a phone** (or run `wispcam --pair` in a terminal).
3. In the app tap **Scan pairing code** and point the phone at the code.

From then on, open the app and the WispCam webcam and microphone come alive, over Wi-Fi or a USB cable (plug it in any time; WispCam moves to the cable by itself). Until a phone connects, the webcam shows a grey placeholder, so apps can already pick it.

In the app you can pick the lens, 720p or 1080p, zoom (pinch), focus (tap), flashlight, microphone on or off, and dim the screen while streaming. Keep the app open: iPhones stop the camera of apps in the background.

If the phone isn't found automatically (some networks block Bonjour), give its address, shown in the app: `wispcam --phone 192.168.1.23`.

## The window

- Preview: while a phone is connected, a small live copy of what apps see (mirror and crop included). It pauses while the window is minimised.
- Status: waiting, connected (and how), or what needs doing, such as **Set Up Webcam** if the webcam device is missing (after a kernel update, say). That asks for your password and runs only the package's own setup helper.
- Settings: resolution, frame rate (30 or 60 fps), mirror, crop to fill, microphone, browser connections, start at login. Changes restart WispCam in a second.
- **Unpair all phones**: makes a new pairing key; every phone has to scan the new code.

## Using it in apps

Pick the **WispCam** camera (and **WispCam Microphone**) in any app. In OBS add a **Video Capture Device (V4L2)** source and choose WispCam.

- USB: plug the phone into the computer with a cable and WispCam moves the connection to it (charging the phone as well); unplug it and it goes back to Wi-Fi. If the phone asks whether to trust the computer, tap Trust.
- One app at a time: since v4l2loopback 0.14 only one app can stream from a virtual camera. Close the camera in one app (a browser tab, say) before another can show it. To use the picture in several places, add it to OBS and send OBS's **Virtual Camera** to the other apps.
- OBS on Debian crashed when adding a Video Capture Device while every camera on the computer was virtual (a bug in Debian's OBS patch for `/dev/v4l/by-id`). The package's udev rule (`70-wispcam.rules`) avoids it by giving the WispCam camera a `/dev/v4l/by-path` link.

## Security

- WispCam collects no data: no accounts, servers, analytics or tracking. See [PRIVACY.md](PRIVACY.md).
- Pairing hands the phone a random 256-bit key, through the QR code only. Every connection is then TLS 1.2 with that key plus ephemeral ECDH (`ECDHE-PSK-CHACHA20-POLY1305`): the key never crosses the network, nothing that lacks it can connect in either direction, and nobody on the network can watch or alter the video and sound, then or later. See [PROTOCOL.md](PROTOCOL.md).
- WispCam connects out to the phone; it doesn't listen on the network unless you switch on browser connections. The phone app listens only once it's paired with a computer.
- Keys stay on the devices: `~/.config/wispcam` (readable only by you) on the computer, the Keychain (this device only, not backed up) on the phone.
- The background service runs as you, sandboxed by systemd: read-only system and home, except its own config and runtime folders.
- The window's preview comes from the service over a local socket in your private runtime folder (`$XDG_RUNTIME_DIR/wispcam`); the service checks each connection comes from you and only ever sends on it.

## In a terminal

`wispcam` runs it in the foreground instead (stop the background copy first: `systemctl --user stop wispcam`). Options:

| Option | Default | |
|---|---|---|
| `--pair` | | Show the pairing code. |
| `--forget-phones` | | Unpair every phone and exit. |
| `--size WxH` | `1920x1080` | Webcam resolution. Phone video is scaled to it, keeping its shape. |
| `--fps N` | `30` | Frame rate to ask the phone for: 30 or 60. 60 is smoother for recordings, but uses more Wi-Fi, battery and CPU; video calls use 30. |
| `--fill` | off | Crop to fill the frame instead of adding black bars (e.g. for a portrait phone). |
| `--mirror` | off | Flip left-right. |
| `--no-mic` | off | Don't create the WispCam Microphone input. |
| `--phone ADDRESS[:PORT]` | | Connect to the app at this address too (repeatable). |
| `--device /dev/videoN` | the loopback device labelled WispCam | |
| `--browser` | off | Also serve the browser page (listens on the network). |
| `--port N` | `8443` | HTTPS port for the browser page. |
| `--no-app` | off | Don't look for the app. |

Defaults come from the window's settings (`~/.config/wispcam/settings.json`).

## Browser connections (no app)

Switch on **Browser connections** in the window (or run `wispcam --browser`) and show the browser code. Scan it with the phone's camera, tap **Start camera**, and the WispCam webcam comes alive.

The first time, the browser warns about the certificate (phones only allow camera access on `https://` pages, and a home computer can't get a public certificate). Tap through it (Safari: *Show Details › visit this website*; Chrome: *Advanced › Proceed*), or install WispCam's certificate: the page links to the steps. That certificate is limited to private network addresses and `.local` names (X.509 name constraints), so trusting it can't let anyone impersonate a real website. The link carries a random token (`~/.config/wispcam/token`); devices without it can't send video.

## Without the package

Python 3.13 or later (for TLS with a pre-shared key), then:

```sh
sudo apt install v4l2loopback-dkms avahi-utils usbmuxd pipewire-bin
sudo tee /etc/modprobe.d/wispcam.conf <<'EOF'
options v4l2loopback devices=2 video_nr=10,11 card_label="WispCam,OBS Virtual Camera" exclusive_caps=1,1
EOF
echo v4l2loopback | sudo tee /etc/modules-load.d/wispcam.conf
sudo modprobe -r v4l2loopback; sudo modprobe v4l2loopback
uv sync && uv run wispcam --pair
```

## The iPhone app

The app is in `ios/`: SwiftUI, iOS 17 or later, no third-party code. To put it on your own phone, open `ios/WispCam.xcodeproj` in Xcode, choose your own team (and a bundle identifier of your own) under Signing & Capabilities, plug the phone in and press Run. `ios/build_ios.sh` is for App Store Connect builds from another computer over ssh.

## How it works

- The app (`ios/`) encodes with the iPhone's hardware H.264 encoder in its low-latency mode and sends video and sound over one TLS connection; see [PROTOCOL.md](PROTOCOL.md). `wispcam_link.py` finds the phone (Avahi or usbmuxd), decodes with libavcodec, and plays the sound into a PipeWire source.
- `wispcam.py` scales frames into the fixed webcam size on a worker thread and writes them to the loopback device as I420. Frames that arrive while one is being written wait in a one-frame slot (newest wins) instead of a queue, so latency stays low.
- `wispcam_browser.py` (browser connections) serves `static/index.html` over HTTPS and answers the phone's WebRTC offer with [aiortc](https://github.com/aiortc/aiortc), with no STUN servers because both devices are on the same network. aiortc announces H.264 level 3.1 (720p) by default and ramps up a sender's bitrate slowly; WispCam announces level 5.2 and gives the phone a generous bandwidth estimate unless it sees the network queueing up.
- `wispcam_window.py` is the GTK window; the service is `wispcam --service` under systemd (`packaging/wispcam.service`).

## Android alternative over USB

With an Android 12+ phone and adb, [scrcpy](https://github.com/Genymobile/scrcpy) can feed the same device over USB or wireless debugging:

```sh
scrcpy --video-source=camera --camera-facing=back --camera-size=1920x1080 \
       --v4l2-sink=/dev/video10 --no-playback --no-audio
```

(Stop WispCam first, `systemctl --user stop wispcam`: only one program can feed the webcam.)

## Licence

MIT
