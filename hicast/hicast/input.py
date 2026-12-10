"""Touch-back: turn receiver touch events into local pointer/touch input.

Events arrive as (action, fx, fy): action 0 = down, 1 = up, 2 = move (MirrorReverseControl);
fx/fy are 0..1 relative to the mirrored video frame. Since hicast keeps the source aspect ratio
(no cropping), the video frame maps 1:1 onto the captured monitor.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import logging
import threading
import time

from .protocol import TOUCH_DOWN, TOUCH_MOVE, TOUCH_POINTER_DOWN, TOUCH_POINTER_UP, TOUCH_UP

log = logging.getLogger(__name__)

BTN_LEFT = 0x110  # linux/input-event-codes.h
BTN_RIGHT = 0x111
# The compositor applies an absolute motion asynchronously; a press sent right after it lands at the
# old pointer position (observed: first tap only moved the cursor). Settle before pressing.
PRESS_SETTLE_S = 0.03


class Injector:
    def event(self, action: int, fx: float, fy: float) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class LogInjector(Injector):
    """Used with the test pattern: only logs what the receiver sends."""

    def event(self, action, fx, fy):
        log.info("touch %s at %.3f, %.3f", {0: "down", 1: "up", 2: "move"}.get(action, action), fx, fy)


class GestureInjector(Injector):
    """Turns one-finger touches into tablet-like mouse input, so the board feels like a phone:

    * tap                      -> left click
    * quick drag               -> scroll (content follows the finger; kinetic where apps support it)
    * hold still, then drag    -> press-and-drag (select text, move windows, drag files)
    * long press, no movement  -> right click
    * two-finger tap           -> right click (context menu), if the board reports the second finger
    """

    SLOP = 0.012       # movement (fraction of screen height) that still counts as "not moved"
    HOLD_S = 0.45      # hold this long before moving -> drag/select instead of scroll
    LONG_PRESS_S = 0.8  # hold this long and lift without moving -> right click
    SECOND_FINGER_S = 0.5  # a plain DOWN this soon after the first, with no UP between = 2nd finger
    scroll_speed = 0.2  # page distance per finger distance (1.0, then 0.4, felt too fast on the board)

    def __init__(self, width: int, height: int):
        self.w, self.h = max(width, 1), max(height, 1)
        self.lock = threading.Lock()
        self.state = ""  # "" | pending | scroll | drag | multi
        self.start = (0.0, 0.0)
        self.last = (0.0, 0.0)
        self.t0 = 0.0
        self.fingers = 0   # extra fingers seen during this touch (Android POINTER_DOWN)

    # primitives, implemented per backend
    def _move(self, x: float, y: float, sync: bool = False) -> None: ...
    def _button(self, button: int, pressed: bool) -> None: ...
    def _scroll(self, dx: float, dy: float, finish: bool = False) -> None: ...

    def _click(self, button: int, x: float, y: float) -> None:
        self._move(x, y, sync=True)
        time.sleep(PRESS_SETTLE_S)
        self._move(x, y, sync=True)
        self._button(button, True)
        self._button(button, False)

    def event(self, action, fx, fy):
        x, y = fx * (self.w - 1), fy * (self.h - 1)
        now = time.monotonic()
        kind = action & 0xFF  # Android packs the finger index into the high byte
        with self.lock:
            # A second finger: either Android's POINTER_DOWN, or (boards that report each finger as
            # a plain touch) another DOWN while the first finger is still down.
            second = kind == TOUCH_POINTER_DOWN or (action == TOUCH_DOWN and now - self.t0 < self.SECOND_FINGER_S)
            if second and self.state in ("pending", "scroll", "drag"):
                # A second finger: this touch becomes a two-finger tap (context menu on lift).
                if self.state == "scroll":
                    self._scroll(0.0, 0.0, finish=True)
                elif self.state == "drag":
                    self._button(BTN_LEFT, False)
                self.state, self.fingers = "multi", self.fingers + 1
                return
            if kind == TOUCH_POINTER_UP:
                return  # the touch ends with the last finger's UP
            if self.state == "multi":
                if action == TOUCH_UP:
                    self.state, self.fingers = "", 0
                    if now - self.t0 < self.LONG_PRESS_S * 2:
                        self._click(BTN_RIGHT, *self.start)
                return  # ignore movement while several fingers are down
            if action == TOUCH_DOWN:
                if self.state == "drag":  # the previous touch's UP got lost: never leave the button down
                    self._button(BTN_LEFT, False)
                self.state, self.start, self.last, self.t0 = "pending", (x, y), (x, y), now
                self.fingers = 0
                self._move(x, y)
            elif action == TOUCH_MOVE and self.state:
                if self.state == "pending":
                    if max(abs(x - self.start[0]), abs(y - self.start[1])) < self.SLOP * self.h:
                        return  # finger jitter
                    if now - self.t0 >= self.HOLD_S:
                        self.state = "drag"  # held still first: press where the finger went down
                        self._click_down(*self.start)
                    else:
                        self.state = "scroll"
                if self.state == "scroll":
                    # Natural scrolling: content moves with the finger.
                    k = self.scroll_speed
                    self._scroll(-(x - self.last[0]) * k, -(y - self.last[1]) * k)
                else:
                    self._move(x, y)
                self.last = (x, y)
            elif action == TOUCH_UP and self.state:
                state, self.state = self.state, ""
                if state == "pending":
                    btn = BTN_RIGHT if now - self.t0 >= self.LONG_PRESS_S else BTN_LEFT
                    self._click(btn, *self.start)
                elif state == "scroll":
                    self._scroll(0.0, 0.0, finish=True)
                elif state == "drag":
                    self._move(x, y, sync=True)
                    self._button(BTN_LEFT, False)

    def _click_down(self, x: float, y: float) -> None:
        self._move(x, y, sync=True)
        time.sleep(PRESS_SETTLE_S)
        self._move(x, y, sync=True)
        self._button(BTN_LEFT, True)

    def close(self):
        with self.lock:
            if self.state == "drag":  # never leave the button pressed
                try:
                    self._button(BTN_LEFT, False)
                except Exception:  # noqa: BLE001
                    pass
            self.state = ""


class PortalInjector(GestureInjector):
    """Wayland: xdg-desktop-portal RemoteDesktop session shared with the ScreenCast stream.

    mode "pointer" (default): tablet-like gestures (see GestureInjector).
    mode "touch": raw touchscreen events, for apps with native touch support.
    """

    def __init__(self, portal, node: int, width: int, height: int, mode: str = "pointer"):
        super().__init__(width, height)
        self.portal, self.node, self.mode = portal, node, mode
        self.down = False

    def _move(self, x, y, sync=False):
        self.portal.pointer_motion_absolute(self.node, x, y, sync=sync)

    def _button(self, button, pressed):
        self.portal.pointer_button(button, pressed, sync=True)

    def _scroll(self, dx, dy, finish=False):
        self.portal.pointer_axis(dx, dy, finish)

    def event(self, action, fx, fy):
        if self.mode != "touch":
            return super().event(action, fx, fy)
        x, y = fx * (self.w - 1), fy * (self.h - 1)
        with self.lock:
            if action == TOUCH_DOWN:
                self.portal.touch_down(self.node, 0, x, y)
                self.down = True
            elif action == TOUCH_MOVE and self.down:
                self.portal.touch_motion(self.node, 0, x, y)
            elif action == TOUCH_UP and self.down:
                self.portal.touch_up(0)
                self.down = False

    def close(self):
        if self.mode == "touch":
            if self.down:
                try:
                    self.portal.touch_up(0)
                except Exception:  # noqa: BLE001
                    pass
                self.down = False
            return
        super().close()


class X11Injector(GestureInjector):
    """X11: XTest via libXtst (no extra Python packages). Same gestures; scroll = wheel buttons 4-7."""

    WHEEL_STEP_PX = 40.0
    _XBUTTON = {BTN_LEFT: 1, BTN_RIGHT: 3}

    def __init__(self):
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        self.xtst = ctypes.CDLL(ctypes.util.find_library("Xtst") or "libXtst.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        for fn in ("XDefaultScreen", "XDisplayWidth", "XDisplayHeight", "XFlush", "XCloseDisplay"):
            getattr(x11, fn).argtypes = [ctypes.c_void_p] + ([ctypes.c_int] if fn.startswith("XDisplay") else [])
        self.x11 = x11
        self.dpy = x11.XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError("cannot open X display")
        scr = x11.XDefaultScreen(self.dpy)
        super().__init__(x11.XDisplayWidth(self.dpy, scr), x11.XDisplayHeight(self.dpy, scr))
        self.xtst.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                                   ctypes.c_ulong]
        self.xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self._acc = [0.0, 0.0]

    def _move(self, x, y, sync=False):
        if self.dpy:
            self.xtst.XTestFakeMotionEvent(self.dpy, -1, int(x), int(y), 0)
            self.x11.XFlush(self.dpy)

    def _press(self, xbutton: int, pressed: bool) -> None:
        self.xtst.XTestFakeButtonEvent(self.dpy, xbutton, 1 if pressed else 0, 0)
        self.x11.XFlush(self.dpy)

    def _button(self, button, pressed):
        if self.dpy:
            self._press(self._XBUTTON.get(button, 1), pressed)

    def _scroll(self, dx, dy, finish=False):
        if not self.dpy:
            return
        if finish:
            self._acc = [0.0, 0.0]
            return
        self._acc[0] += dx
        self._acc[1] += dy
        for i, (neg, pos) in enumerate(((6, 7), (4, 5))):  # (left, right), (up, down)
            while abs(self._acc[i]) >= self.WHEEL_STEP_PX:
                step = 1 if self._acc[i] > 0 else -1
                b = pos if step > 0 else neg
                self._press(b, True)
                self._press(b, False)
                self._acc[i] -= step * self.WHEEL_STEP_PX

    def close(self):
        super().close()
        with self.lock:
            if self.dpy:
                self.x11.XCloseDisplay(self.dpy)
                self.dpy = None


def make_injector(source, backend: str, mode: str = "pointer", scroll_speed: float = 0.2) -> Injector:
    """Pick an injector for the video source in use."""
    inj = _make_injector(source, backend, mode)
    if isinstance(inj, GestureInjector):
        inj.scroll_speed = scroll_speed
    return inj


def _make_injector(source, backend: str, mode: str = "pointer") -> Injector:
    if source is None or "videotestsrc" in source.description:
        return LogInjector()
    if source.portal is not None:
        if not (source.portal.devices & (4 if mode == "touch" else 2)):
            log.warning("portal did not grant %s control; touch-back will only be logged", mode)
            return LogInjector()
        return PortalInjector(source.portal, source.node, source.width, source.height, mode)
    if "ximagesrc" in source.description:
        try:
            return X11Injector()
        except (OSError, RuntimeError) as e:
            log.warning("X11 input injection unavailable: %s", e)
    return LogInjector()
