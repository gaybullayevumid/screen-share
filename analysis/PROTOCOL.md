# Hi投屏助手 (Hisense Hi Screen Share Assistant) — Protocol Analysis

Date: 2026-12-10. Sources: `SX/Hi投屏助手.apk` (jadx → `analysis/apk_src`),
`SX/Hi投屏助手.exe` (NSIS → `analysis/exe_x/ScreenShare.exe`), `SX/Hi投屏助手.dmg`
(→ `analysis/dmg_payload/Applications/ScreenShare.app`), plus a live scan of the
target receiver **2-XONA (192.168.1.2)**. The receiver `1-XONA (192.168.1.5)` is off-limits.

Confidence levels:
**HIGH** = read in decompiled code and confirmed live or by all three clients;
**MEDIUM** = read in code but not yet confirmed on the wire;
**LOW / ASSUMPTION** = inferred, must be tested.

---

## 0. Summary

The app is **not** Lebo/hpplay, DLNA, Miracast or Google Cast. It is a white-label build of
**EShare** (ECloud / EShare Technology Co., Ltd.; packages `com.eshare.*`, `com.ecloud.*`;
EXE signed by "EShare Technology Co., Ltd.", macOS source path
`/Users/eshare/Dev/Cooperate/hisense/...`).

Screen mirroring uses a **proprietary, AirPlay-mirroring-inspired protocol without encryption**:

| Purpose | Transport | Port | Confidence |
|---|---|---|---|
| Discovery | UDP broadcast, magic `Hisense516Pro` | 48689 | HIGH (live) |
| Legacy control / "auth" | TCP, text lines | 8121 | MEDIUM (port open live) |
| Host control (JSON, heartbeat, cast request) | TCP, JSON lines | 57395 | MEDIUM (port open live) |
| Mirror session control (RTSP-like + binary plist) | TCP | 51040 | HIGH (code in all 3 clients, port open) |
| Video stream (H.264 + 128-byte header) | TCP | 51030 | HIGH (code), MEDIUM (wire) |
| Audio stream (AAC in RTP-like header) | UDP | port returned by audio SETUP | MEDIUM |
| Reverse touch/mouse control (receiver → client) | TCP | 52020 | MEDIUM (optional) |
| Preemption watch ("STOP_MIRROR") | TCP | 52030 | MEDIUM (optional) |

No PIN or crypto handshake protects mirroring in the Android client. The 8-digit
"PIN" and 8-letter code are an **IP address encoding**, not an authentication secret (§2).
Windows has a `DialogPassword` ("input %1 password") flow, so the receiver *may* be
configurable to require a password. The code for that is not in the APK: **UNKNOWN**.

Both a standard **AirPlay** receiver (`_airplay._tcp` on 51010 and 7002, `_raop._tcp`)
and **Google Cast** (8009) also run on the board. A Linux sender for those would need
AirPlay FairPlay/pairing (`pk=` present) or the Cast mirroring receiver with WebRTC, which is
much harder. The native EShare protocol is the simplest and most reliable path.

---

## 1. Discovery — UDP 48689 — **HIGH (verified live)**

Source: `com/ecloud/hisenseshare/FindDeviceActivity.java` (`sendPacket`, `startConnectWifi`),
`Constants.BROADCAST_PORT = 48689`. The same magic string appears in ScreenShare.exe
(`desktop_mdns::run`) and in the macOS binary (`Hisense516Pro:`).

Request (client binds **local UDP 48689** with SO_REUSEADDR and sends to `255.255.255.255:48689`):

```
50 bytes total:
  int32 BE 0 | int32 BE 0 | int32 BE 0 | int32 BE 13 (len magic) | int32 BE 0
  "Hisense516Pro" (13 bytes) | zero padding to 50 bytes
hex: 00000000 00000000 00000000 0000000d 00000000 486973656e736535313650726f 00...
```

Reply (UDP from receiver:48689 to client:48689, ASCII, `:`-separated). Real reply from 2-XONA:

```
Hisense516Pro:2-XONA:8121:25123:56789:sn=0x3001ff:8
   [0] magic  [1] name  [2] control port  [3] speakerPort  [4] ? (56789, TCP open)
   [5] feature word "sn=0x..."  [6] ? ("8")
```

`DeviceInfo(name=[1], ip=src, port=[2], speakerPort=[3], features=[5])`. Field [4] = 56789 and
field [6] = 8 are not used by the Android client: **UNKNOWN** meaning.

Feature bit: `isServerPro()` = `(int(sn,16) >> 20) & 1`. For `0x3001ff` it is **1**, so the
client also opens the "host" channel on 57395 (§3.2). Source: `HisenseClientActivity.isServerPro`.

The client retries every 200 ms, up to about 6 times.

---

## 2. "PIN" / QR code — **HIGH (code), not authentication**

Source: `HisenseQRActivity.eightPinToIp`, `com/eshare/client/util/CommonUtils.charToIP`,
`FindDeviceActivity.dInfoDirectly / dInfoSubWebSite`.

- 8 digits: `v = 57395 ^ (99999999 - pin)`; IP = `<own first octet>.(v>>16 & 255).(v>>8 & 255).(v & 255)`
  (if the own first octet is 172, the code uses `<a>.<b>.<c>.1`).
- 8 letters A–Z: base-26 number `n`; `ip32 = (208827064575 - n) mod 2^32`.
- QR: `ip:port?<sn>&ssid=..&devicename=..&pincode=..&port=..`; this is only used to fill `DeviceInfo`.

All of this resolves to an IP. No secret is sent to the receiver. A Linux client only needs to
offer "enter code → IP" as a convenience.

---

## 3. Session control channels

### 3.1 TCP 8121 — legacy "auth" — **MEDIUM**
Source: `com/ecloud/helper/DeviceConnectionHelper.connect / auth / sayHello`.

```
connect TCP <ip>:8121 (timeout 3 s), SO_TIMEOUT 500 ms
send  "auth\r\n<sdcard path> <httpPort> onelong\r\n\r\n"     e.g. "auth\r\n/storage/emulated/0 8888 onelong\r\n\r\n"
(sayHello variant: "sayHello\r\n<model>\r\n\r\n")
```
`httpPort` = 8888 is the phone's own HTTP file server (`ContextApp.mHttpPort`), used for file and
photo sharing, not mirroring. **ASSUMPTION:** this channel is not needed for screen
mirroring. Test in Phase 2 whether 51040 accepts SETUP without it.

### 3.2 TCP 57395 — host channel (JSON) — **MEDIUM**
Source: `DeviceConnectionHelper.connectHostPort / authHost / hostHeartBeat / sendCastRequest`,
`HisenseClientActivity` (`AnonymousClass7`, `dealWithResult`). Strings are confirmed in EXE
(`Messenger::sendHeartbeat`) and macOS (`connect to 57395...`).

Messages are JSON objects ending with `\r\n`. The reply is read with a 500 ms timeout:
```json
→ {"reportClientInfo":"N","clientName":"<model>","clientType":1,"isTouchable":0,"versionName":"x","versionCode":n}
→ {"heartbeat":<count>}                       every 1 s
← {"replyHeartbeat":..,"castState":n,"castMode":n}   (castState 1 = may request cast, 2 = full screen)
← may contain "clientShowMessage" (mirror limit reached), "disconnectClient", "inviteCast"
→ {"requestCast":8}           ask the moderator/host to allow casting (when castState == 1)
→ {"cancelCastRequest":true}, {"notifyDenyCast":1}, {"exitFullscreen":0}, {"disconnect":"disconnect"}
```
`clientType` for Android = 1. EXE also has `clientOSType` and `oathConnect` (password flow).
**UNKNOWN:** the correct `clientType` for a desktop (Windows/mac) client; the exact
`replyHeartbeat` schema. **ASSUMPTION:** in the default (non-moderator) mode, mirroring works
without `requestCast`.

### 3.3 TCP 51040 — mirror session (RTSP-like + binary plist) — **HIGH**
Source: `com/eshare/mirror/MirrorRtspClient.java`, `MirrorRtspProtocol.java`,
`MirrorResponse.java`, `MirrorConstants.MIRROR_RTSP_PORT = 51040`. EXE: `desktop_rtsp::*`.
macOS: `RTSPClient.m`.

One persistent TCP connection (TCP_NODELAY). Each request is a text header followed by an
optional **Apple binary plist** (`bplist00`) body. Responses are parsed as `<line>\r\n<headers>\r\n\r\n<body
of Content-Length>`, and the status code is ignored (`getCode()` always returns 200).

**Video SETUP** (Android, exact):
```
SETUP rtsp://192.168.1.2 RTSP/1.0\r\n
CSeq: 1\r\n
Content-Length: <n>\r\n
\r\n
<bplist: {"streams": [ {"type":110, "androdstream":true, "dataPort":0, "controlPort":0,
                        "androidVersion":<int>, "machine_name":<NSData = UTF-8 bytes of name>} ]}>
```
`machine_name` is built as `new NSData(Base64.encodeBytes(name))`; dd-plist's `NSData(String)`
*decodes* base64, so the stored bytes are simply the UTF-8 name (verified in `com/dd/plist/NSData.java`). The desktop clients add `User-Agent: EShare (EShare 1.0)` and `AspectRatio: <n>` headers
and use the flags `windowStream` (EXE) or `MacOSXStream` (mac) instead of `androdstream`, plus
`machine_ip` and `machine_mac_address` (EXE). **ASSUMPTION:** for Linux, copy the Android dictionary
exactly, because its video byte format is fully known (§4). The desktop flags may select a different
decoder path that we cannot check.

**Audio SETUP** (second request on the same socket; Android sends it only on API ≥ 29):
```
SETUP rtsp://<ip> RTSP/1.0 / CSeq: 2 / Content-Length: n
bplist {"streams":[{"type":96, "audioFormat":16777216}]}
← body bplist {"streams":[{"type":96, "dataPort":<udp port>}]}
```
`audioFormat` 0x01000000 is the AirPlay code for AAC-ELD 44.1 kHz stereo (see §5).

**Keep-alive = OPTIONS every 1 s** (5 failures → stop):
```
OPTIONS rtsp://<ip> RTSP/1.0\r\nCSeq: n\r\nAndroidFeedBack: <1|0>\r\nContent-Length: 0\r\n\r\n
```
(EXE uses `PPTSlideShow:` / `WindowSharePause:` headers; mac uses `PPTSlideShow:`.)
The response body, if present, is **JSON** that the receiver uses to steer the encoder:
```json
{"feature":1, "casting_win_width":1920, "casting_win_height":1080, "Framerate":30,
 "idr_req":1, "i-interval":<ms>, "casting_bluetooth_audio":0|1, "bitrate":...}
```
- `feature & 1` → apply width/height/framerate (default fps 20).
- `idr_req == 1` → send SPS/PPS + IDR now.
- `i-interval > 0` → keyframe interval (ms).
(`bitrate` is only in the mac client.)

`SET_PARAMETER` (EXE/mac) carries `AspectRatio:`. It is optional: **UNKNOWN** body.

**TEARDOWN** (stop):
```
TEARDOWN rtsp://<ip> RTSP/1.0 / CSeq / Content-Length
bplist {"streams":[{"type":110,"dataPort":0,"controlPort":0}]}
```

---

## 4. Video stream — TCP 51030 — **HIGH (code), MEDIUM (wire)**

Source: `MirrorVideoEncoder.Worker.sendRawData / onEncodedSample`,
`MirrorVideoEncoderQualcomm(U).java` (the encoder actually selected by `IMirrorVideoEncoder.CreateEncoder`),
`MirrorNtpTime.java`, `MirrorConstants`. EXE: `desktop_namager::H264PackAndSend`, "51030 socket error".

The client connects TCP `<ip>:51030` **after** the video SETUP succeeds. Each NAL bundle is sent as
**128-byte header + payload**:

| Offset | Size | Field (little-endian) |
|---|---|---|
| 0 | 4 | payload length (uint32 LE) |
| 4 | 2 | type: **256 (0x0100) = SPS+PPS codec config**, **257 (0x0101) = frame** (258 start/259 stop are defined but unused) |
| 6 | 2 | 0 |
| 8 | 4 | NTP fraction (uint32 LE) = `(ms % 1000)/1000 * 2^32` |
| 12 | 4 | NTP seconds (uint32 LE) = `ms / 1000` |
| 16 | 112 | zero |

`ms` = encoder presentation time in milliseconds (`presentationTimeUs/1000`). It is relative to the
encoder start, **not** the NTP epoch.

Payload = Android MediaCodec output, which is **H.264 Annex-B** (`00 00 00 01` start codes):
- Type 256: SPS+PPS (codec-config buffer), sent first and again before every requested IDR.
- Type 257: one access unit (IDR or P frame).

Encoder parameters used by the original client:
- Codec: H.264 (`video/avc`), color surface.
- Bitrate: 3–4 Mbit/s (8 Mbit/s for ≥1080p at 60 fps).
- Frame rate: 20 fps by default (the receiver may ask for `Framerate`).
- I-frame interval: 10 s plus periodic `request-sync`.
- Resolution: ≤1920×1080, 16-aligned.
- Qualcomm low-latency mode is enabled.

**ASSUMPTION:** baseline/main profile without B-frames (MediaCodec default) is safe; x264 with
`tune=zerolatency` (no B-frames) matches.

---

## 5. Audio stream — UDP — **MEDIUM**

Source: `MirrorAudioEncoder.java`, `AndroidMirrorAACEncoder` (`libaac_encoder.so` = FDK-AAC),
`MirrorAudioReSample` (48000→44100). The receiver-side mirror classes `airtune/AudioSessionAAC` use
`sampleFreq 44100`, `framesPerPacket 480`.

- Capture: 48 kHz s16 stereo, read in blocks of 1920 bytes (= 480 frames). These are resampled to 44.1 kHz and FDK-AAC encoded.
- Codec: **AAC-ELD, 44100 Hz, stereo, 480 samples/frame, raw access units (no ADTS)**.
  Confidence MEDIUM: inferred from `audioFormat=0x1000000` (AirPlay AAC-ELD code), 480-sample
  framing and the FDK `AACENC_GRANULE_LENGTH` setter. Not disassembled (aarch64).
- Packet: 12-byte RTP-like header + 1 AAC frame, sent to `<ip>:<dataPort from audio SETUP>`:
  ```
  0x80, 0x60 (PT 96), seq (uint16 BE, wraps at 65536), timestamp (uint32 BE, = frame pts → 0 in code!),
  SSRC bytes 01 00 00 00
  ```
  The Android client puts `pts=0` in every packet, so timestamps are effectively unused.
  **ASSUMPTION:** sending an increasing timestamp (+480 per frame) is harmless.
- The Android client mutes the local phone audio while casting.

---

## 6. Optional channels — **MEDIUM, not needed for a first version**

- **TCP 52020** `MirrorReverseControl`: the receiver sends `\r\n`-separated JSON such as
  `{"mouse_action":n,"x":..,"y":..}` for touch-back. It is enabled when the OPTIONS header `AndroidFeedBack` reports success.
- **TCP 52030** `MirrorPreemptionClient`: the client reads `STOP_MIRROR` (another sender took over) and then does not auto-reconnect.
- **TCP 51035** `MirrorNettyClient`: Netty byte channel used by `MirrorScreenCaptureService`. Its purpose is not analysed: **UNKNOWN**.
- **TCP 25123** speaker port, **8000** receiver HTTP (`/remote/screencapture`), **51050** mouse port in the AirPlay server.

---

## 7. Session order (Android client), with Phase 2 test plan

1. UDP discovery (48689) → pick **2-XONA 192.168.1.2**.
2. TCP 8121 `auth` (MEDIUM; likely optional).
3. If `sn` bit 20 is set: TCP 57395 `reportClientInfo`, then a `heartbeat` every 1 s (MEDIUM; may be required for the receiver UI and cast approval).
4. TCP 51040: `SETUP` video → (optional) `SETUP` audio → UDP audio port.
5. TCP 51030 connect → send type-256 SPS/PPS, then type-257 frames.
6. OPTIONS every 1 s on 51040; apply the JSON encoder hints.
7. Stop: `TEARDOWN` on 51040, close 51030; on 57395 send `{"disconnect":"disconnect"}`.

Reconnect: the Android client retries the whole RTSP session (`RECONNECT_COUNT = 6`) unless
52030 delivered `STOP_MIRROR`. The EXE logs "Rtsp exit and begin reconnecting".

## 8. Open questions (resolve by live test or pcap)

1. Is step 2/3 (8121/57395) required before 51040 SETUP is accepted? → test minimal, then add.
2. Exact `clientType` for a non-Android client; `replyHeartbeat` schema.
3. AAC-ELD vs AAC-LC; whether the receiver needs a valid RTP timestamp.
4. Meaning of discovery fields `56789` and `8`; password-protected mode.
5. Whether desktop flags (`windowStream`) give better results than `androdstream`.

If any of these fail live, capture the original Android app mirroring to 2-XONA:
```
sudo tshark -i wlo1 -f "host 192.168.1.2 and host <phone-ip>" -w ~/Documents/screenshare/analysis/android_mirror.pcapng
```
(This works only if the laptop sees the phone↔board traffic. On Wi-Fi the laptop usually does **not**,
so the better option is the PCAPdroid app on the phone (no root), exported as pcap.)

---

## 9. Live verification against 2-XONA (2026-12-10, hicast 0.1.0)

| Item | Result |
|---|---|
| Discovery probe / reply | **Verified.** The reply contains the name, ports and features exactly as in §1 |
| Mirroring **without** 8121 / 57395 | **Works.** 51040 SETUP is accepted directly (answers open question 1) |
| Video SETUP reply (bplist) | `{"streams":[{"type":110,"dataPort":51030}], "feature":"1", "Framerate":"60", "casting_win_width":"3840", "casting_win_height":"2160", "meeting_mode":0, "format":"video:h264"}`. Values are **strings** |
| Audio SETUP reply | `{"streams":[{"type":96,"dataPort":<dyn>,"controlPort":<dyn>,"mousePort":51050}]}` |
| OPTIONS reply headers | `Video-Audio: <video frames received>-<audio packets received>` (cumulative counters; they matched our sent frames exactly), `CastingStatus: 0` |
| OPTIONS reply body | JSON with `Framerate`, `idr_req`, `casting_win_*`, `feature`, `Castnum`, `exclusive_screen`, `bitrate`, `i-interval` (strings) |
| TEARDOWN reply headers | `Audio-Jack-Status: connected; type=digital`, `Connection: close` |
| Video: 128-byte header + Annex-B, SPS/PPS as type 256, SEI/AUD dropped | Received and counted by the board (frame counter matches); **picture still to be confirmed visually by the user** |
| Audio: AAC-ELD 480 raw, 12-byte header, increasing timestamp | **Heard on the board** (user confirmed); AAC-LC also accepted (packet count) |
| Reconnect immediately after TEARDOWN | The board sometimes needs about 1 s; the first connect may time out (hicast retries) |
