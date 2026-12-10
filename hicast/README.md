# hicast — screen mirroring to Hisense / EShare receivers on Linux

`hicast` mirrors your Ubuntu desktop (video and system audio) to Hisense smart boards and TVs that
run the **Hi投屏 / EShare** receiver. It does the same job as the official "Hi投屏助手" client,
which has no Linux version.

It speaks the receiver's native EShare protocol. The protocol was reverse-engineered from the
official Android, Windows and macOS clients for interoperability with your own device; see
[`../analysis/PROTOCOL.md`](../analysis/PROTOCOL.md):

| Step | Port | Format |
|---|---|---|
| Discovery | UDP 48689 broadcast | `Hisense516Pro` probe / `Hisense516Pro:<name>:…` reply |
| Session | TCP 51040 | RTSP-like `SETUP` / `OPTIONS` (1 s keep-alive) / `TEARDOWN`, binary-plist bodies |
| Video | TCP 51030 | 128-byte header + H.264 Annex-B (type 256 = SPS/PPS, 257 = frame) |
| Audio | UDP (port from audio SETUP) | 12-byte RTP-like header + AAC-ELD 44.1 kHz stereo, 480 samples |

No PIN is needed. The 8-digit or 8-letter "code" on the receiver screen only encodes its IP
address, and hicast accepts it as a convenience.

## Why not AirPlay / Google Cast?

The board also advertises AirPlay and Google Cast. Sending to them from Linux needs Apple
FairPlay/pairing or the Cast mirroring receiver (WebRTC + device authentication). No mature
open-source sender exists for either. The native EShare protocol is unencrypted, documented in
`PROTOCOL.md` and simple, so hicast implements it directly in pure Python. GStreamer does
capture and encoding, and libfdk-aac does the AAC-ELD audio.

## Install

```bash
cd hicast
./install.sh            # installs apt packages (sudo), then hicast into ~/.local
# ./install.sh --no-apt # if you installed apt-packages.txt yourself
# ./install.sh --uninstall
```

The system packages are listed in `apt-packages.txt`. hicast needs no pip packages beyond
PyGObject from apt (see `requirements.txt`). After installing, "hicast Screen Share" appears in
the app menu.

You can run hicast from the source tree without installing: `./bin/hicast …`.

## Usage

### Window or top bar only

```bash
hicast
```

hicast has two modes:

- **Window mode** (default): a small window (receivers, sound, options, Connect/Disconnect) plus the
  hicast menu in the top bar. Closing the window keeps mirroring; reopen it from the top bar.
- **Top bar only**: no window; everything is done from the top-bar menu. Turn it on with
  *Top bar only (no window)* in the window or the menu; turn it off the same way, or use
  *Open window*.

The top-bar menu (on Ubuntu via the AppIndicator extension) has:

- **Receivers** (e.g. 1-XONA, 2-XONA): click one to start mirroring to it, or to switch to it. The
  list refreshes by itself every 15 s while idle. On Wayland, GNOME asks once which screen to share;
  the choice is remembered (portal restore token in `~/.config/hicast/`).
- **Pause (freeze the board)** / **Resume**: shown while mirroring. The board keeps showing your
  screen as it was 2–3 s before you pressed Pause (so not the menu or the hicast window), while
  you keep working on the laptop. The stream stays connected; Resume goes back to live at once.
  Pressing Pause in the window minimizes the window first, then freezes on the screen behind it.
- **Disconnect**: shown while mirroring. The receiver gets a proper `TEARDOWN`.
- **Sound on the board** / **Sound on the laptop**: while mirroring, hicast always sends the monitor
  of a private null sink (`hicast-board`). With *board*, that sink is the default output, so sound
  plays only on the board; with *laptop*, the speakers are the default again and the board gets
  silence. Switching is instant and does not restart the stream. The speakers are restored on
  disconnect or quit.
- **Show mouse pointer**, **Touch control**. With touch control the board works like a phone:
  **swipe** to scroll, **tap** to click, **hold, then drag** to select text or move things,
  **long press** for a right click.
- **Open window**, **Top bar only (no window)**.
- **Quit** (disconnects, then exits).

Quality is fixed at the maximum: up to 1920×1080, 60 fps, CRF 18, 20 Mbit/s cap, automatic encoder.
Use the CLI for other settings.

### Updates

hicast checks GitHub for a newer release 10 s after start, then every hour, and also when you click
the top-bar icon or open the window (at most every 2 minutes). When one exists,
an **⬆ Update to X.Y.Z** item appears at the top of the menu (and a button in the window):

1. Click it: the release `.deb` is downloaded and checked against the release's `SHA256SUMS`.
   - Installed from the `.deb` (`/usr/share/hicast`): installed with `pkexec apt-get`, so Ubuntu asks
     for your password.
   - Installed with `install.sh` (`~/.local/share/hicast`): the new code is swapped in place, no
     password needed.
2. Click **⟳ Restart to finish update**: hicast disconnects and restarts on the new version.

The check only reads the public `releases/latest` page on GitHub (the API is only a fallback, since it
allows just 60 requests per hour per network); nothing about you or your screen is sent.

### CLI

```bash
hicast --list                               # discover receivers
hicast --connect 192.168.1.2                # mirror screen + audio
hicast --connect 2-XONA                     # by receiver name
hicast --connect 12345678                   # by the code shown on the receiver
hicast --connect 192.168.1.2 --test-pattern --audio-test   # color bars + 440 Hz tone
hicast --connect 192.168.1.2 --fps 60 --quality 18 --no-audio -v
hicast --connect 2-XONA --touch             # touches on the board control this computer
```

Useful options:

| Option | Meaning |
|---|---|
| `-v` / `-vv` | Log statistics / protocol dumps |
| `--encoder x264\|va\|valp` | `auto` = x264 |
| `--width/--height` | Max resolution (default 1920×1080) |
| `--fps` | Frame rate (default 30) |
| `--quality` | x264 CRF, 18 (sharpest) … 28 (softest); default 21 |
| `--bitrate` | Max bitrate in kbit/s (default 20000). Static screens use far less |
| `--touch` | Touch-back: tapping or dragging on the board clicks and drags on this computer |
| `--touch-mode pointer\|touch` | Inject as mouse clicks (default) or as touchscreen events |
| `--audio-codec eld\|lc` | AAC-ELD is what the original client uses |
| `--backend wayland\|x11` | Force the capture method |
| `--host-channel` | Also open the 57395 JSON channel (moderator/approval mode) |
| `--no-reconnect` | Exit on errors instead of retrying |
| `--duration N` | Stop after N seconds |

Ctrl+C stops cleanly.

## How it works

```
pipewiresrc (xdg-desktop-portal ScreenCast)  ─┐
ximagesrc (X11) / videotestsrc               ─┴─> videoconvert ! videoscale ! videorate
     ! x264enc tune=zerolatency superfast CRF 21, VBV cap 20 Mbit/s (or vah264enc) ! h264parse ! appsink
     -> split SPS/PPS vs. frame -> 128-byte header -> TCP 51030
pulsesrc @DEFAULT_MONITOR@ -> 44.1 kHz S16 -> libfdk-aac AAC-ELD (ctypes) -> UDP
TCP 51040: SETUP video, SETUP audio, OPTIONS every second (IDR requests, receiver stats), TEARDOWN
```

Modules:

| File | Role |
|---|---|
| `discovery.py` | UDP discovery, code → IP |
| `protocol.py` | All wire formats |
| `capture.py` | Portal / X11 / test sources, audio monitor |
| `aac.py` | libfdk-aac ctypes wrapper |
| `streamer.py` | GStreamer pipelines and session state machine (keep-alive, IDR, watchdog, reconnect) |
| `ui.py` | Controller and top-bar (tray) menu |
| `window.py` | Optional GTK4 window (window mode) |
| `audio_route.py` | Sends sound to the board only (null-sink routing) |
| `main.py` | CLI |

`tools/fake_receiver.py` is a localhost receiver for testing without the board
(`--out file.h264` saves the stream, `--stall-after N` simulates a hung receiver).

## Measured performance

Measured on an i5 Raptor Lake laptop over Wi-Fi to the 2-XONA board, 1920×1080 at 30 fps:

| Stage | Time |
|---|---|
| Encode with x264 (superfast, zerolatency, CRF 21) | ~2–4 ms per frame |
| Picture quality on scrolling text, 1080p30 | 42.5 dB PSNR (the old 6 Mbit/s CBR: 26 dB, visibly blurry after scrolling or window switches) |
| Bandwidth | ~0.5 Mbit/s on a static screen, up to the 20 Mbit/s cap during motion |
| Encode with VA-API `vah264enc` | ~120–150 ms (the encoder queues about 4 frames), so it is not the default |
| Send to socket | < 1 ms per frame |
| Receiver frame counter (OPTIONS `Video-Audio` header) | Matched the frames sent |

The end-to-end latency also includes the board's decoder and display pipeline. See the
troubleshooting section for how to measure it.

## Troubleshooting

- **No receivers found.**
  - The laptop and receiver must be on the same subnet.
  - Guest Wi-Fi or "AP isolation" blocks UDP broadcasts. Connect by IP instead.
  - Check the firewall: `sudo ufw allow 48689/udp`.
- **Connect fails / timed out.**
  - Run `nc -vz <ip> 51040 51030`. The EShare receiver app on the board must be running.
  - Right after a stop, the board needs about 1 s before it accepts a new session. hicast retries automatically.
- **Black screen or the portal dialog does not appear.**
  - Install `xdg-desktop-portal-gnome` (or `-kde`/`-wlr` for your desktop).
  - Delete `~/.config/hicast/portal_restore_token` to choose the screen again.
  - On X11, use `--backend x11`.
- **No sound on the board.**
  - hicast captures the monitor of the *default output*. Play something locally, and check
    `pactl get-default-sink`.
  - Try `--audio-codec lc`.
  - You will hear the sound on both devices. Mute the laptop's speakers or headphones if that is distracting.
- **Choppy video on weak Wi-Fi.** Lower the cap (`--bitrate 8000`), raise the CRF (`--quality 25`), or lower the resolution (`--width 1280 --height 720`).
- **Blurry picture after scrolling.** Use a lower CRF (`--quality 18`) and/or a higher cap.
- **Touch control.**
  - The first time, GNOME asks to share the screen **and** allow remote control. Allow both.
  - Delete `~/.config/hicast/portal_restore_token_remote` to be asked again.
  - The board only sends touches while it shows this computer's stream.
  - For apps with native touch support you can send raw touchscreen events instead of gestures:
    `hicast --touch-mode touch`.
  - Scrolling too fast or too slow: set `"scroll_speed"` in `~/.config/hicast/settings.json`
    (default `0.4`; lower is slower), then reconnect.
- **"Another device may be casting".** The board drops a sender when another device starts casting. hicast stops instead of fighting that device for the screen.
- **High CPU.** Use `--encoder va` (Intel/AMD VA-API). It saves CPU but adds about 130 ms of latency.
- **Measure the end-to-end latency.** Run a millisecond clock on the laptop, for example
  `watch -n0.01 date +%T.%N` or an online stopwatch. Mirror it, then take one phone photo that
  shows both screens. The difference between the two clocks is the glass-to-glass latency.
- **Debug log.** Run `hicast -vv --connect <ip> 2> hicast.log`. It shows every protocol message.

## Known limitations / open points

- The 57395 JSON channel is off by default. Plain mirroring works without it. Boards in
  moderator/approval mode may need `--host-channel`, which is untested.
- Touch-back supports a single finger: tap = left click, drag = drag. Multi-touch, right click and keyboard input from the board are not implemented.
- A password-protected receiver mode exists in the Windows client. It is not supported because it
  has not been observed.
- The receiver asks for 3840×2160 at 60 fps. hicast caps the stream at the configured maximum
  (default 1080p30), as the Android client does.
