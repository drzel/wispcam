# WispCam app protocol (version 2)

How the `wispcam` command talks to the WispCam phone app. The phone is the server; the computer connects to it.

## Pairing

The computer has a stable random `id` (a UUID) and a random 256-bit `key`, kept in `~/.config/wispcam` (`id`, `link.key`, mode 0600). It shows them as a QR code (`wispcam --pair`, or **Pair a phone** in the window):

```
wispcam://pair?v=2&id=<uuid>&k=<key, base64url without padding>&n=<computer name>
```

The app scans it and stores the computer in the Keychain (`kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`). Scanning is the only way a computer gets paired: no secret is ever sent over the network. **Forget computers** in the app deletes them; **Unpair all phones** on the computer (`wispcam --forget-phones`) replaces the key, so every phone has to scan again.

## Finding the phone

- **Wi-Fi:** once at least one computer is paired, the app listens on TCP port **4848** and advertises Bonjour service `_wispcam._tcp`, named after the phone ("Sam's iPhone"). The computer browses with Avahi, or is given the address with `--phone`.
- **USB (iPhone):** the computer asks [usbmuxd](https://github.com/libimobiledevice/usbmuxd) for a TCP connection to port 4848 on the attached device. No Wi-Fi is needed. The computer prefers USB, and switches to it if a cable is plugged in while streaming over Wi-Fi.

## Encryption

Every connection starts with a TLS handshake, the computer as client:

- TLS 1.2 only, with exactly one cipher suite: `TLS_ECDHE_PSK_WITH_CHACHA20_POLY1305_SHA256` (0xCCAC). TLS 1.3 isn't used because Apple's Network framework doesn't support external pre-shared keys with it.
- PSK identity: the computer's `id`. PSK: its `key`. The phone loads one pre-shared key per paired computer.
- No certificates. The handshake succeeds only if both sides hold the same key, which authenticates both of them; the ephemeral ECDH gives forward secrecy. Both sides check the negotiated suite after the handshake.

A phone that doesn't hold the computer's key ends the handshake with an alert (`unknown_psk_identity`, or `bad_record_mac` for an old key); the computer reports it as not paired and tries again every 15 seconds.

## Framing

Inside TLS, every message in both directions is:

```
u8  type
u32 length      (big-endian, of the payload)
    payload
```

The phone accepts messages up to 64 KB; the computer accepts up to 16 MB.

## Computer → phone

| Type | Name | Payload |
|---|---|---|
| `0x01` | HELLO | JSON: `proto` (2), `id` (the computer's id; the phone shows the name it stored when pairing), `name` (host name), `transport` (`"wifi"` or `"usb"`), `fps` (frame rate wanted: 30 or 60; 30 when absent) |
| `0x02` | KEYFRAME | empty: send a keyframe soon (the decoder lost its place) |

## Phone → computer

| Type | Name | Payload |
|---|---|---|
| `0x81` | WELCOME | JSON: `proto`, `device` (phone name), `app` (version), `codec` (`"h264"`), `fps` (the rate the camera runs at: at most the one asked for, 30 if the camera has no faster mode at that size; absent from apps older than this field, which send 30), `audio` (`rate` 48000, `channels` 1, `format` `"s16le"`) |
| `0x82` | VIDEO | `u64` presentation time (µs, big-endian), `u8` flags (bit 0: keyframe), then one H.264 access unit in Annex B form. Keyframes carry SPS and PPS in front. |
| `0x83` | AUDIO | `u64` presentation time (µs), then 16-bit little-endian mono PCM at 48 kHz |
| `0x8F` | REJECT | JSON: `reason`, and `retry` (seconds) when trying again soon makes sense. Without `retry`, wait a minute before asking again. The phone closes the connection after sending it. |

Video and audio times share one clock. Names and reasons from the other side are shown with control characters removed.

One computer streams at a time. A new connection from a paired computer replaces the current one, and the phone starts it with a fresh keyframe. The phone drops connections that haven't finished the handshake and sent HELLO within 10 seconds.

## Flow control

The phone skips encoding new frames while more than about 700 KB is waiting to be sent, and drops sound beyond 2 MB, so a slow network causes a lower frame rate instead of growing delay. The computer treats 6 seconds without data as a lost connection (an iPhone app that goes to the background goes quiet without closing its connections) and reconnects when the app answers again.

## Changes from version 1

Version 1 had no encryption, and the phone trusted a computer by an `id` and `key` the computer sent in its HELLO, after asking "Connect this computer?" the first time. Anything on the network that advertised `_wispcam._tcp` could collect that key and use it to connect to the real phone, and the video and sound could be read on the network.
