"""GStreamer encode pipelines and the mirroring session state machine."""
from __future__ import annotations

import enum
import collections
import logging
import threading
import time
from dataclasses import dataclass

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo  # noqa: E402

from . import capture, protocol  # noqa: E402
from . import input as touch_input  # noqa: E402
from .aac import AacEncoder, AacError  # noqa: E402

log = logging.getLogger(__name__)
Gst.init(None)


def set_state_guarded(pipeline: Gst.Pipeline, state: Gst.State, timeout_s: float) -> bool:
    """set_state() that cannot freeze the app.

    pipewiresrc can block forever inside a state change (seen: PLAYING on a capture stream that
    had stalled). Run on the GLib main thread, that froze the whole app: no menu, no window, and
    launching hicast again timed out. Give up after timeout_s and abandon the pipeline instead.
    """
    result: list = []
    t = threading.Thread(target=lambda: result.append(pipeline.set_state(state)),
                         name="hicast-gst-state", daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        log.error("GStreamer state change to %s blocked for %.0f s; abandoning the pipeline",
                  state.value_nick, timeout_s)
        return False
    return result[0] != Gst.StateChangeReturn.FAILURE


@dataclass
class StreamConfig:
    max_width: int = 1920
    max_height: int = 1080
    fps: int = 30
    bitrate_kbps: int = 20000    # maximum (VBV cap); quality-based rate control uses less on static screens
    quality: int = 21            # x264 CRF: lower = sharper (18 visually lossless .. 28 soft)
    keyframe_s: int = 5
    encoder: str = "auto"        # auto | x264 | va | valp
    source: str = "screen"       # screen | test
    backend: str = "auto"        # auto | wayland | x11 (for source=screen)
    audio: bool = True
    audio_test: bool = False
    audio_codec: str = "eld"     # eld | lc
    audio_device: str = ""       # PulseAudio source to capture; "" = monitor of the default output
    cursor: bool = True
    client_name: str = "Ubuntu"
    use_host_channel: bool = False  # TCP 57395 JSON channel (not required, see PROTOCOL.md §8)
    touch: bool = False          # touch-back: receiver touches control this computer (TCP 52020)
    touch_mode: str = "pointer"  # pointer (gestures: swipe = scroll) | touch (touchscreen events, Wayland only)
    scroll_speed: float = 0.4    # pointer mode: page distance per finger distance
    reconnect: bool = True
    max_retries: int = 0         # 0 = forever while the user has not pressed stop


def _has(element: str) -> bool:
    return Gst.ElementFactory.find(element) is not None


def pick_encoder(name: str) -> str:
    if name == "auto":
        # x264 (ultrafast/zerolatency) adds ~2 ms; vah264enc buffers ~4 frames (~130 ms at 30 fps),
        # so prefer x264 and fall back to VA-API only if x264 is missing.
        if _has("x264enc"):
            return "x264"
        if _has("vah264enc"):
            return "va"
        raise RuntimeError("no H.264 encoder found (install gstreamer1.0-plugins-ugly)")
    return name


def encoder_fragment(enc: str, cfg: StreamConfig) -> tuple[str, str]:
    """(raw format, encoder fragment). All encoders are configured without B-frames."""
    gop = max(1, cfg.fps * cfg.keyframe_s)
    if enc == "x264":
        # Constant-quality (CRF) with a VBV cap: scrolling / window switches get the bits they need
        # instead of turning blurry under a fixed 6 Mbit/s CBR (measured: 26 dB -> 42.5 dB PSNR on
        # scrolling text at 1080p30; superfast still encodes 1080p30 ~3x faster than real time).
        return "I420", (f"x264enc name=enc tune=zerolatency speed-preset=superfast pass=qual "
                        f"quantizer={cfg.quality} bitrate={cfg.bitrate_kbps} vbv-buf-capacity=500 "
                        f"key-int-max={gop} bframes=0 byte-stream=true sliced-threads=true "
                        "! video/x-h264,profile=main")
    if enc in ("va", "valp"):
        el = "vah264lpenc" if enc == "valp" else "vah264enc"
        return "NV12", (f"{el} name=enc rate-control=cbr bitrate={cfg.bitrate_kbps} key-int-max={gop} "
                        "b-frames=0 target-usage=7 ! video/x-h264,profile=main")
    raise ValueError(f"unknown encoder {enc}")


def fit_size(src_w: int, src_h: int, max_w: int, max_h: int) -> tuple[int, int]:
    """Scale (src_w, src_h) into the max box, keep aspect, align to 16 like the Android client."""
    if src_w <= 0 or src_h <= 0:
        return max_w - max_w % 8, max_h - max_h % 8
    scale = min(max_w / src_w, max_h / src_h, 1.0)
    # 8-pixel alignment keeps 1920x1080 intact (encoders crop internally).
    w = int(src_w * scale) // 8 * 8
    h = int(src_h * scale) // 8 * 8
    return max(w, 16), max(h, 16)


class VideoPipeline:
    def __init__(self, source: capture.VideoSource, cfg: StreamConfig, width: int, height: int,
                 on_au, on_error):
        self.cfg = cfg
        self.width, self.height = width, height
        self.on_au = on_au
        self.on_error = on_error
        enc = pick_encoder(cfg.encoder)
        fmt, enc_desc = encoder_fragment(enc, cfg)
        desc = (f"{source.description} ! queue leaky=downstream max-size-buffers=2 max-size-time=0 max-size-bytes=0 ! "
                f"videoconvert ! videoscale add-borders=true ! videorate drop-only=false ! "
                f"video/x-raw,format={fmt},width={width},height={height},framerate={cfg.fps}/1,pixel-aspect-ratio=1/1 ! "
                f"{enc_desc} ! h264parse config-interval=-1 ! "
                "video/x-h264,stream-format=byte-stream,alignment=au ! "
                "appsink name=sink emit-signals=true sync=false max-buffers=8 drop=false")
        log.info("video pipeline (%s): %s", enc, desc)
        self.encoder_name = enc
        self.pipeline = Gst.parse_launch(desc)
        self.sink = self.pipeline.get_by_name("sink")
        self.sink.connect("new-sample", self._on_sample)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus)
        self.frames = 0
        self.last_latency_ms = 0.0
        self._enter: dict[int, float] = {}
        # Pause: the board keeps showing one frozen frame while the laptop is used freely.
        self.paused = False
        self._frozen: Gst.Buffer | None = None
        self._in_freeze = False
        # One snapshot per second; Pause freezes on the oldest (2-3 s before the click), so the board
        # shows your work, not the menu or the hicast window you used to press Pause.
        self._snaps: collections.deque = collections.deque(maxlen=3)
        self._snap_t = 0.0
        enc_el = self.pipeline.get_by_name("enc")
        enc_el.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._on_enc_in)

    def _on_enc_in(self, pad, info):
        if self._in_freeze:  # our own substituted frame (see below)
            return Gst.PadProbeReturn.OK
        buf = info.get_buffer()
        if self.paused and buf is not None:
            # Frames must keep flowing (receiver + stall watchdog), so replace each live frame with
            # the frozen one, re-timestamped. The encoder turns these into tiny "no change" frames.
            if self._frozen is None:
                self._frozen = self._snaps[0] if self._snaps else buf.copy_deep()
                self._snaps.clear()
            nb = self._frozen.copy()
            nb.pts, nb.dts, nb.duration = buf.pts, buf.dts, buf.duration
            self._in_freeze = True
            try:
                pad.chain(nb)
            finally:
                self._in_freeze = False
            return Gst.PadProbeReturn.DROP
        else:
            self._frozen = None
            now = time.monotonic()
            if buf is not None and now - self._snap_t >= 1.0:
                self._snap_t = now
                self._snaps.append(buf.copy_deep())
        if buf and buf.pts != Gst.CLOCK_TIME_NONE:
            self._enter[buf.pts] = time.monotonic()
            if len(self._enter) > 300:
                for k in sorted(self._enter)[:150]:
                    del self._enter[k]
        return Gst.PadProbeReturn.OK

    def _on_sample(self, sink):
        sample = sink.emit("pull-sample")
        buf = sample.get_buffer()
        seg = sample.get_segment()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.ERROR
        try:
            data = bytes(info.data)
        finally:
            buf.unmap(info)
        # Encoders shift PTS (x264enc adds 1000 h); convert to running time.
        pts = 0
        if buf.pts != Gst.CLOCK_TIME_NONE:
            rt = seg.to_running_time(Gst.Format.TIME, buf.pts) if seg else buf.pts
            pts = rt if rt != Gst.CLOCK_TIME_NONE and rt >= 0 else 0
        # encoder-input -> encoded output latency (wall clock)
        t0 = self._enter.pop(pts, None)
        if t0 is not None:
            self.last_latency_ms = (time.monotonic() - t0) * 1000.0
        t_send = time.monotonic()
        self.frames += 1
        try:
            self.on_au(data, pts // 1_000_000)
            self.last_send_ms = (time.monotonic() - t_send) * 1000.0
        except OSError as e:
            GLib.idle_add(self.on_error, f"video send failed: {e}")
            return Gst.FlowReturn.EOS
        return Gst.FlowReturn.OK

    def _on_bus(self, _bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            log.debug("gst debug: %s", dbg)
            self.on_error(f"video pipeline error: {err.message}")
        elif msg.type == Gst.MessageType.EOS:
            self.on_error("video pipeline EOS")

    def start(self) -> None:
        if not set_state_guarded(self.pipeline, Gst.State.PLAYING, 8.0):
            raise RuntimeError("cannot start video pipeline")

    def force_keyframe(self) -> None:
        ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
        self.sink.send_event(ev)

    def stop(self) -> None:
        self.pipeline.get_bus().remove_signal_watch()
        set_state_guarded(self.pipeline, Gst.State.NULL, 3.0)


class AudioPipeline:
    def __init__(self, cfg: StreamConfig, channel: protocol.AudioChannel, on_error):
        self.encoder = AacEncoder(eld=(cfg.audio_codec == "eld"))
        self.channel = channel
        self.on_error = on_error
        self._pending = b""
        src = capture.audio_source(cfg.audio_test, cfg.audio_device)
        desc = (f"{src} ! audioconvert ! audioresample ! "
                "audio/x-raw,format=S16LE,rate=44100,channels=2,layout=interleaved ! "
                "appsink name=asink emit-signals=true sync=false max-buffers=50 drop=true")
        log.info("audio pipeline: %s", desc)
        self.pipeline = Gst.parse_launch(desc)
        self.pipeline.get_by_name("asink").connect("new-sample", self._on_sample)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus)

    def _on_sample(self, sink):
        buf = sink.emit("pull-sample").get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.ERROR
        self._pending += bytes(info.data)
        buf.unmap(info)
        fb = self.encoder.frame_bytes
        try:
            while len(self._pending) >= fb:
                frame, self._pending = self._pending[:fb], self._pending[fb:]
                aac = self.encoder.encode(frame)
                if aac:
                    self.channel.send(aac)
        except (OSError, AacError) as e:
            log.warning("audio: %s", e)
        return Gst.FlowReturn.OK

    def _on_bus(self, _bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, _ = msg.parse_error()
            log.warning("audio pipeline error (continuing without audio): %s", err.message)
            self.pipeline.set_state(Gst.State.NULL)

    def start(self) -> None:
        if not set_state_guarded(self.pipeline, Gst.State.PLAYING, 5.0):
            raise RuntimeError("cannot start audio pipeline")

    def stop(self) -> None:
        self.pipeline.get_bus().remove_signal_watch()
        set_state_guarded(self.pipeline, Gst.State.NULL, 3.0)
        self.encoder.close()
        self.channel.close()


class State(enum.Enum):
    IDLE = "idle"
    CONNECTING = "connecting"
    STREAMING = "streaming"
    RECONNECTING = "reconnecting"
    STOPPED = "stopped"
    FAILED = "failed"


class MirrorSession:
    """Runs on the GLib main loop. Call start()/stop() from the main thread.

    on_state(State, str) and on_stats(dict) are called on the main thread.
    """

    def __init__(self, ip: str, cfg: StreamConfig, on_state=None, on_stats=None):
        self.ip = ip
        self.cfg = cfg
        self.on_state = on_state or (lambda s, m: None)
        self.on_stats = on_stats or (lambda d: None)
        self.state = State.IDLE
        self.source: capture.VideoSource | None = None
        self.rtsp: protocol.RtspSession | None = None
        self.video_ch: protocol.VideoChannel | None = None
        self.host: protocol.HostChannel | None = None
        self.vpipe: VideoPipeline | None = None
        self.apipe: AudioPipeline | None = None
        self.touch: protocol.TouchChannel | None = None
        self.preempt: protocol.PreemptionWatch | None = None
        self._preempted = False
        self._session_start = 0.0
        self._short_sessions = 0
        self.injector = None          # set by the caller: object with .event(action, fx, fy)
        self._ka_thread: threading.Thread | None = None
        self._ka_stop = threading.Event()
        self._user_stop = False
        self._retries = 0
        self._retry_src = 0
        self._config_sent = False
        self._size = (0, 0)
        self.receiver_hints: dict = {}
        self.paused = False

    def set_paused(self, paused: bool, from_past: bool = True) -> None:
        """Freeze the picture on the receiver (True) or go back to the live screen (False).

        from_past=True freezes on the screen as it was 2-3 s ago; False freezes on the next frame.
        """
        self.paused = paused
        if self.vpipe:
            if paused and not from_past:
                self.vpipe._snaps.clear()
            self.vpipe.paused = paused

    # ---- state helpers
    def _set_state(self, st: State, msg: str = "") -> None:
        self.state = st
        log.info("state: %s %s", st.value, msg)
        self.on_state(st, msg)

    # ---- lifecycle
    def start(self) -> None:
        self._user_stop = False
        self._retries = 0
        self._short_sessions = 0
        self._set_state(State.CONNECTING, self.ip)
        try:
            self._ensure_source()
            self._open_session()
        except Exception as e:  # noqa: BLE001 - report everything to the user
            log.exception("connect failed")
            self._teardown_session()
            self._schedule_reconnect(str(e))

    def _ensure_source(self) -> None:
        if self.source is not None:
            return
        self.source = (capture.test_source() if self.cfg.source == "test"
                       else capture.screen_source(self.cfg.backend, self.cfg.cursor,
                                                  remote_desktop=self.cfg.touch))
        if self.cfg.touch and self.injector is None:
            self.injector = touch_input.make_injector(self.source, self.cfg.backend, self.cfg.touch_mode,
                                                     self.cfg.scroll_speed)
            log.info("touch-back injector: %s", type(self.injector).__name__)

    def _open_session(self) -> None:
        if self.cfg.use_host_channel:
            self.host = protocol.HostChannel(self.ip, self.cfg.client_name, self._on_host_message)
            try:
                self.host.open()
            except OSError as e:
                log.warning("host channel 57395 unavailable: %s", e)
                self.host = None

        self._preempted = False
        self.preempt = protocol.PreemptionWatch(self.ip, self._on_preempted)
        try:
            self.preempt.open()
        except OSError as e:
            log.debug("preemption channel 52030 unavailable: %s", e)
            self.preempt = None

        self.rtsp = protocol.RtspSession(self.ip)
        self.rtsp.connect()
        resp = self.rtsp.setup_video(self.cfg.client_name)
        pl = resp.plist() or {}
        self.receiver_hints = {k: v for k, v in pl.items() if k != "streams"}
        log.info("receiver SETUP reply: %s", pl)
        data_port = protocol.PORT_VIDEO
        try:
            data_port = int(pl["streams"][0].get("dataPort", data_port))
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            pass

        audio_port = 0
        if self.cfg.audio:
            fmt = (protocol.AUDIO_FORMAT_AAC_ELD_44100_2 if self.cfg.audio_codec == "eld"
                   else protocol.AUDIO_FORMAT_AAC_LC_44100_2)
            try:
                audio_port = self.rtsp.setup_audio(fmt)
            except OSError as e:
                log.warning("audio SETUP failed: %s", e)

        # Resolution: fit the source into min(receiver window, our max).
        rw = _int(self.receiver_hints.get("casting_win_width"), 0)
        rh = _int(self.receiver_hints.get("casting_win_height"), 0)
        max_w = min(self.cfg.max_width, rw) if rw else self.cfg.max_width
        max_h = min(self.cfg.max_height, rh) if rh else self.cfg.max_height
        src_w, src_h = (self.source.width, self.source.height) if self.source else (0, 0)
        if not src_w and self.cfg.source == "test":
            src_w, src_h = 1920, 1080
        self._size = fit_size(src_w or max_w, src_h or max_h, max_w, max_h)

        self.video_ch = protocol.VideoChannel(self.ip, data_port)
        self.video_ch.connect()
        self._config_sent = False
        self.vpipe = VideoPipeline(self.source, self.cfg, *self._size, self._on_au, self._on_error)
        self.vpipe.paused = self.paused
        self.vpipe.start()

        if audio_port:
            try:
                self.apipe = AudioPipeline(self.cfg, protocol.AudioChannel(self.ip, audio_port,
                                                                           480 if self.cfg.audio_codec == "eld" else 1024),
                                           self._on_error)
                self.apipe.start()
            except (AacError, GLib.Error, RuntimeError) as e:
                log.warning("audio disabled: %s", e)
                self.apipe = None

        if self.cfg.touch:
            self.touch = protocol.TouchChannel(self.ip, self._on_touch,
                                               on_raw=lambda d: log.debug("52020 <- %r", d[:300]))
            try:
                self.touch.open()
                log.info("touch-back channel 52020 open")
            except OSError as e:
                log.warning("touch-back unavailable (52020): %s", e)
                self.touch = None

        self._ka_stop.clear()
        self._ka_thread = threading.Thread(target=self._keepalive, name="hicast-keepalive", daemon=True)
        self._ka_thread.start()
        self._retries = 0
        self._session_start = time.monotonic()
        self._set_state(State.STREAMING, f"{self._size[0]}x{self._size[1]}@{self.cfg.fps} "
                                         f"{self.vpipe.encoder_name} audio={'on' if self.apipe else 'off'}")

    # ---- data path (GStreamer streaming thread)
    def _on_au(self, au: bytes, ms: int) -> None:
        ch = self.video_ch
        if not ch:
            return
        cfg, frame, idr = protocol.split_access_unit(au)
        if cfg:
            ch.send(cfg, protocol.VIDEO_TYPE_CODEC_CONFIG, ms)
            self._config_sent = True
        if frame and self._config_sent:
            ch.send(frame, protocol.VIDEO_TYPE_FRAME, ms)

    # ---- keep-alive (own thread)
    def _keepalive(self) -> None:
        fails = 0
        last_stats = 0.0
        last_frames, last_change = -1, time.monotonic()
        while not self._ka_stop.wait(1.0):
            # Watchdog: pipewiresrc keepalive-time / ximagesrc keep frames flowing even on a static
            # screen, so no new frame for 6 s means the capture or send path is stuck.
            if self.vpipe:
                if self.vpipe.frames != last_frames:
                    last_frames, last_change = self.vpipe.frames, time.monotonic()
                elif time.monotonic() - last_change > 6:
                    GLib.idle_add(self._on_error, "video stalled (no frames for 6 s)")
                    return
            rtsp = self.rtsp
            if not rtsp:
                return
            try:
                resp = rtsp.options(feedback=self.touch is not None)
                fails = 0
            except OSError as e:
                fails += 1
                log.warning("OPTIONS failed (%d/5): %s", fails, e)
                if fails >= 5 or isinstance(e, ConnectionError):
                    GLib.idle_add(self._on_error, f"receiver not responding: {e}")
                    return
                continue
            hints = resp.json() or {}
            if hints:
                self._apply_hints(hints, resp.headers)
            now = time.monotonic()
            if now - last_stats >= 1.0 and self.vpipe and self.video_ch:
                last_stats = now
                stats = {
                    "frames": self.vpipe.frames,
                    "kbytes": self.video_ch.bytes_sent // 1024,
                    "encode_ms": round(self.vpipe.last_latency_ms, 1),
                    "send_ms": round(getattr(self.vpipe, "last_send_ms", 0.0), 1),
                    "size": f"{self._size[0]}x{self._size[1]}",
                    # Receiver feedback "<video fps>-<audio pkts/s>" (observed live; meaning inferred)
                    "rx": resp.headers.get("Video-Audio", "?"),
                    "receiver": hints,
                }
                GLib.idle_add(self.on_stats, stats)

    def _apply_hints(self, hints: dict, headers: dict) -> None:
        log.debug("hints %s headers %s", hints, headers)
        if _int(hints.get("idr_req"), 0) == 1 and self.vpipe:
            log.info("receiver requested IDR")
            self.vpipe.force_keyframe()
        # Resolution/fps changes requested by the receiver (feature bit 0) are honoured only
        # within our configured maximum; the receiver normally asks for its panel size (4K).

    def _on_touch(self, action: int, fx: float, fy: float) -> None:
        """Called from the touch reader thread with coordinates normalised to the video frame."""
        log.debug("touch action=%d x=%.3f y=%.3f", action, fx, fy)
        if self.injector:
            self.injector.event(action, fx, fy)

    def _on_preempted(self) -> None:
        log.info("receiver says STOP_MIRROR (another sender took over)")
        self._preempted = True

    def _on_host_message(self, msg: dict) -> None:
        if "disconnectClient" in str(msg) or "_error" in msg:
            GLib.idle_add(self._on_error, f"host channel: {msg}")

    # ---- errors / reconnect (main thread)
    def _on_error(self, reason: str) -> bool:
        if self.state not in (State.STREAMING, State.CONNECTING):
            return False
        log.warning("session error: %s", reason)
        lived = time.monotonic() - self._session_start if self._session_start else 0
        self._short_sessions = self._short_sessions + 1 if lived < 5 else 0
        self._teardown_session()
        if reason.startswith(("video stalled", "video pipeline")):
            # The screen capture stream itself is dead; a new pipeline on it hangs. Open a fresh
            # portal session on retry (the saved restore token makes that silent).
            self._release_source()
        # Do not fight another sender: the receiver drops us when someone else starts casting.
        if self._preempted or self._short_sessions >= 3:
            why = ("another device took over the screen" if self._preempted
                   else "the receiver keeps closing the stream — another device may be casting")
            self._short_sessions = 0
            self._release_source()
            self._set_state(State.FAILED, why)
            return False
        self._schedule_reconnect(reason)
        return False

    def _schedule_reconnect(self, reason: str) -> None:
        if self._user_stop:
            return
        if not self.cfg.reconnect or (self.cfg.max_retries and self._retries >= self.cfg.max_retries):
            self._release_source()
            self._set_state(State.FAILED, reason)
            return
        self._retries += 1
        delay = min(10, 1 + self._retries)
        self._set_state(State.RECONNECTING, f"{reason} — retry {self._retries} in {delay}s")
        self._retry_src = GLib.timeout_add_seconds(delay, self._retry)

    def _retry(self) -> bool:
        self._retry_src = 0
        if self._user_stop:
            return False
        try:
            self._ensure_source()
            self._open_session()
        except Exception as e:  # noqa: BLE001
            log.debug("reconnect failed", exc_info=True)
            self._teardown_session()
            if "cannot start video pipeline" in str(e):
                self._release_source()
            self._schedule_reconnect(str(e))
        return False

    def _teardown_session(self) -> None:
        self._ka_stop.set()
        if self.preempt:
            self.preempt.close()
            self.preempt = None
        if self.touch:
            self.touch.close()
            self.touch = None
        if self.apipe:
            self.apipe.stop()
            self.apipe = None
        if self.vpipe:
            self.vpipe.stop()
            self.vpipe = None
        if self.video_ch:
            self.video_ch.close()
            self.video_ch = None
        if self.rtsp:
            if self.rtsp.sock:
                self.rtsp.teardown()
            self.rtsp.close()
            self.rtsp = None
        if self.host:
            self.host.close()
            self.host = None
        if self._ka_thread and self._ka_thread is not threading.current_thread():
            self._ka_thread.join(timeout=3)
        self._ka_thread = None

    def _release_source(self) -> None:
        if self.injector:
            self.injector.close()
            self.injector = None
        if self.source:
            self.source.close()
            self.source = None

    def stop(self) -> None:
        self._user_stop = True
        if self._retry_src:
            GLib.source_remove(self._retry_src)
            self._retry_src = 0
        self._teardown_session()
        self._release_source()
        self._set_state(State.STOPPED, "")


def _int(v, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default
