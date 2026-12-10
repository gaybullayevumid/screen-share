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

from .protocol import TOUCH_DOWN, TOUCH_MOVE, TOUCH_UP

log = logging.getLogger(__name__)

BTN_LEFT = 0x110  # linux/input-event-codes.h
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


class PortalInjector(Injector):
    """Wayland: xdg-desktop-portal RemoteDesktop session shared with the ScreenCast stream."""

    def __init__(self, portal, node: int, width: int, height: int, mode: str = "pointer"):
        self.portal, self.node, self.w, self.h, self.mode = portal, node, width, height, mode
        self.down = False
        self.lock = threading.Lock()

    def event(self, action, fx, fy):
        x, y = fx * (self.w - 1), fy * (self.h - 1)
        with self.lock:
            if self.mode == "touch":
                if action == TOUCH_DOWN:
                    self.portal.touch_down(self.node, 0, x, y)
                    self.down = True
                elif action == TOUCH_MOVE and self.down:
                    self.portal.touch_motion(self.node, 0, x, y)
                elif action == TOUCH_UP and self.down:
                    self.portal.touch_up(0)
                    self.down = False
                return
            if action == TOUCH_DOWN and not self.down:
                self.portal.pointer_motion_absolute(self.node, x, y, sync=True)
                time.sleep(PRESS_SETTLE_S)
                self.portal.pointer_motion_absolute(self.node, x, y, sync=True)
                self.portal.pointer_button(BTN_LEFT, True, sync=True)
                self.down = True
            elif action == TOUCH_UP:
                self.portal.pointer_motion_absolute(self.node, x, y, sync=True)
                if self.down:
                    self.portal.pointer_button(BTN_LEFT, False, sync=True)
                    self.down = False
            else:
                self.portal.pointer_motion_absolute(self.node, x, y)

    def close(self):
        if self.down:  # never leave the button pressed
            try:
                self.event(TOUCH_UP, 0, 0) if self.mode == "touch" else self.portal.pointer_button(BTN_LEFT, False)
            except Exception:  # noqa: BLE001
                pass
            self.down = False


class X11Injector(Injector):
    """X11: XTest via libXtst (no extra Python packages)."""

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
        self.w, self.h = x11.XDisplayWidth(self.dpy, scr), x11.XDisplayHeight(self.dpy, scr)
        self.xtst.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                                   ctypes.c_ulong]
        self.xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self.down = False
        self.lock = threading.Lock()

    def event(self, action, fx, fy):
        with self.lock:
            self.xtst.XTestFakeMotionEvent(self.dpy, -1, int(fx * (self.w - 1)), int(fy * (self.h - 1)), 0)
            if action == TOUCH_DOWN and not self.down:
                self.xtst.XTestFakeButtonEvent(self.dpy, 1, 1, 0)
                self.down = True
            elif action == TOUCH_UP and self.down:
                self.xtst.XTestFakeButtonEvent(self.dpy, 1, 0, 0)
                self.down = False
            self.x11.XFlush(self.dpy)

    def close(self):
        with self.lock:
            if self.dpy:
                if self.down:
                    self.xtst.XTestFakeButtonEvent(self.dpy, 1, 0, 0)
                self.x11.XCloseDisplay(self.dpy)
                self.dpy = None


def make_injector(source, backend: str, mode: str = "pointer") -> Injector:
    """Pick an injector for the video source in use."""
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
