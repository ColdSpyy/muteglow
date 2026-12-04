"""MuteGlow - floating Zoom mute-status pill for Windows.

Sits in the tray all the time (starts with Windows). Whenever a Zoom meeting
is live and you switch away from Zoom, a small always-on-top pill springs out
(red MUTED / green LIVE). Click it to toggle mute, drag it to move it.

Requires: pip install pystray Pillow uiautomation
"""

import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import winreg

# pythonw has no console, so anything that goes wrong would vanish. Keep a log.
LOG = os.path.join(os.environ.get("APPDATA", "."), "MuteGlow", "muteglow.log")


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + msg.rstrip() + "\n")
    except Exception:
        pass


def _excepthook(kind, value, tb):
    import traceback
    log("crash:\n" + "".join(traceback.format_exception(kind, value, tb)))


sys.excepthook = _excepthook

import pystray
import uiautomation as auto
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

try:                                      # optional: Zoom's audio level, to know if anyone is audible
    from comtypes import CoInitialize
    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
except Exception:
    AudioUtilities = None

APP = "MuteGlow"
RED, GREEN, GREY = "#FF453A", "#30D158", "#8E8E93"   # Apple system colours (dark)
BODY = (28, 28, 30)                                    # pill background
TEXT = (245, 245, 247)
W, H = 110, 36            # pill size in logical px (scaled for DPI)
PAD_X, PAD_Y = 18, 16     # transparent margin for shadow + spring overshoot
ALPHA = 0.94
POLL_S = 0.1              # Zoom polling interval
FPS = 60
SS = 3                    # supersampling factor for anti-aliased rendering
# speaker bubbles: one small avatar per person who spoke, newest next to the pill
SPEAKER_POLL_S = 0.25
BUBBLE, BUBBLE_GAP, PILL_GAP = 30, 6, 8   # logical px
MAX_BUBBLES = 4
FORGET_S = 20                             # drop someone who hasn't spoken for 20s
AVATAR_COLOURS = ("#BF5AF2", "#5E5CE6", "#0A84FF", "#40C8E0", "#30B0C7",
                  "#FF9F0A", "#FF375F", "#AC8E68")
ACTIVE_RE = re.compile(r"active speaker", re.I)
CONFIG = os.path.join(os.environ.get("APPDATA", "."), APP, "config.json")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

MEETING_CLASSES = {
    "ConfMultiTabContentWndClass",   # Zoom Workplace 6.x meeting window
    "ZPContentViewWndClass",         # classic Zoom meeting window
    "ZPToolBarParentWndClass",       # floating toolbar while screen-sharing
}
# "Unmute, currently muted, Alt+A ..." / "Mute, currently unmuted, ..." / "Unmute my audio"
MUTE_RE = re.compile(r"^\s*(un)?mute\b(,| my audio| audio|$)", re.I)


# ------------------------------------------------------------------ Win32 API
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


user32.GetForegroundWindow.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
                                       wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF,
                                       ctypes.POINTER(BLENDFUNCTION), wt.DWORD]
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p),
                                   wt.HANDLE, wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wt.HDC]

GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x80000, 0x80, 0x8000000, 0x8
WS_EX_TRANSPARENT = 0x20                  # clicks pass through


def push_layered(hwnd, img, pos=None):
    """Blit an RGBA PIL image to a layered window with per-pixel alpha. With pos
    the window is also moved/resized to (x, y) and the image's size in one go."""
    w, h = img.size
    r, g, b, a = img.convert("RGBa").split()          # premultiplied
    data = Image.merge("RGBA", (b, g, r, a)).tobytes()  # BGRA byte order
    bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(mem, hbmp)
    ctypes.memmove(bits, data, len(data))
    blend = BLENDFUNCTION(0, 0, 255, 1)                # AC_SRC_OVER, AC_SRC_ALPHA
    dst = ctypes.byref(wt.POINT(int(pos[0]), int(pos[1]))) if pos else None
    user32.UpdateLayeredWindow(hwnd, screen, dst, ctypes.byref(wt.SIZE(w, h)), mem,
                               ctypes.byref(wt.POINT(0, 0)), 0, ctypes.byref(blend), 2)
    gdi32.SelectObject(mem, old)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(None, screen)


def _proc_name(pid):
    h = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        n = wt.DWORD(260)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return buf.value.rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        kernel32.CloseHandle(h)


def _pid_of(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _class_of(hwnd):
    b = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, b, 256)
    return b.value


def find_meeting_windows():
    """Visible Zoom windows that indicate an active meeting (main window first)."""
    found, pid_cache = [], {}

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls = _class_of(hwnd)
        if cls not in MEETING_CLASSES:
            return True
        pid = _pid_of(hwnd)
        if pid not in pid_cache:
            pid_cache[pid] = _proc_name(pid)
        if pid_cache[pid] == "zoom.exe":
            found.append((cls != "ZPToolBarParentWndClass", hwnd))
        return True

    user32.EnumWindows(cb, 0)
    found.sort(reverse=True)
    return [h for _, h in found]


def zoom_is_foreground():
    fg = user32.GetForegroundWindow()
    return bool(fg) and _proc_name(_pid_of(fg)) == "zoom.exe"


def send_alt_a():
    """Fallback: Zoom's mute shortcut (works globally if enabled in Zoom settings)."""
    VK_MENU, VK_A, UP = 0x12, 0x41, 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_A, 0, 0, 0)
    user32.keybd_event(VK_A, 0, UP, 0)
    user32.keybd_event(VK_MENU, 0, UP, 0)


# ------------------------------------------------------------ config/autostart
def load_config():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(**kw):
    c = load_config()
    c.update(kw)
    try:
        os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
        with open(CONFIG, "w") as f:
            json.dump(c, f)
    except Exception:
        pass


FROZEN = getattr(sys, "frozen", False)          # running as MuteGlow.exe (PyInstaller)
INSTALL_DIR = os.path.join(os.environ.get("LOCALAPPDATA", "."), APP)


def _launch_command():
    if FROZEN:
        return f'"{sys.executable}"'
    exe = sys.executable
    gui = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(gui):
        exe = gui
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def set_autostart(on):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, _launch_command())
            else:
                try:
                    winreg.DeleteValue(k, APP)
                except FileNotFoundError:
                    pass
    except OSError:
        pass


# ------------------------------------------------------------- Zoom monitoring
class ZoomMonitor(threading.Thread):
    """Background thread: polls Zoom via UI Automation."""

    def __init__(self):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.in_meeting = False
        self.muted = None          # True / False / None (unknown)
        self.zoom_focused = False
        self._btn = None
        self._toggle_req = threading.Event()
        self._stop = threading.Event()

    def request_toggle(self):
        self._toggle_req.set()

    def stop(self):
        self._stop.set()
        self._toggle_req.set()

    def _locate_button(self, hwnds):
        for hwnd in hwnds:
            try:
                root = auto.ControlFromHandle(hwnd)
                for el, _ in auto.WalkControl(root, maxDepth=12):
                    if el.ControlTypeName == "ButtonControl" and MUTE_RE.match(el.Name or ""):
                        return el
            except Exception:
                continue
        return None

    def _read_state(self, hwnds):
        name = None
        if self._btn is not None:
            try:
                name = self._btn.Name
                if not name or not MUTE_RE.match(name):
                    name = None
            except Exception:
                name = None
        if name is None:
            self._btn = self._locate_button(hwnds)
            name = self._btn.Name if self._btn else None
        if not name:
            return None
        return name.strip().lower().startswith("unmute")

    def _do_toggle(self):
        if self._btn is not None:
            try:
                self._btn.GetInvokePattern().Invoke()   # no focus change needed
                return
            except Exception:
                pass
        send_alt_a()

    def run(self):
        with auto.UIAutomationInitializerInThread():
            while not self._stop.is_set():
                try:
                    hwnds = find_meeting_windows()
                    in_meeting = bool(hwnds)
                    if self._toggle_req.is_set():
                        self._toggle_req.clear()
                        if in_meeting:
                            self._do_toggle()
                            time.sleep(0.08)
                    muted = self._read_state(hwnds) if in_meeting else None
                    if not in_meeting:
                        self._btn = None
                    focused = zoom_is_foreground()
                    with self.lock:
                        self.in_meeting, self.muted, self.zoom_focused = in_meeting, muted, focused
                except Exception:
                    self._btn = None
                self._toggle_req.wait(POLL_S)


class SpeakerMonitor(threading.Thread):
    """Who is talking right now.

    Zoom names every video tile for screen readers, e.g.
    "Nikhil Sreedhar, Computer audio muted,Video off, Active speaker".
    Zoom keeps "Active speaker" on the last person who talked even after they
    go quiet, so we also require them to be unmuted and Zoom to be making sound.
    """

    def __init__(self):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.talking = None        # name of whoever is talking now, or None
        self.level = 0.0           # 0..1, smoothed loudness of Zoom's output
        self._stop = threading.Event()
        self._container = None     # UIA element holding the video tiles
        self._last_search = 0.0
        self._meters, self._meters_at = [], 0.0
        self._last_sound = 0.0

    def stop(self):
        self._stop.set()

    def _peak(self):
        """Zoom's current output peak 0..1, or None if we can't read audio."""
        if AudioUtilities is None:
            return None
        now = time.monotonic()
        if now - self._meters_at > 5:            # sessions come and go; refresh now and then
            self._meters_at, meters = now, []
            try:
                for s in AudioUtilities.GetAllSessions():
                    if s.Process and s.Process.name().lower() == "zoom.exe":
                        meters.append(s._ctl.QueryInterface(IAudioMeterInformation))
            except Exception:
                pass
            self._meters = meters
        peak = 0.0
        for m in self._meters:
            try:
                peak = max(peak, m.GetPeakValue())
            except Exception:
                self._meters_at = 0.0
        return peak

    def _tile_names(self, hwnds):
        if self._container is not None:
            try:
                names = [k.Name or "" for k in self._container.GetChildren()]
                if names:
                    return names
            except Exception:
                pass
            self._container = None
        now = time.monotonic()
        if now - self._last_search < 3:          # a full search is slow; don't spam it
            return []
        self._last_search = now
        for hwnd in hwnds:
            try:
                for el, _ in auto.WalkControl(auto.ControlFromHandle(hwnd), maxDepth=7):
                    if ACTIVE_RE.search(el.Name or ""):
                        self._container = el.GetParentControl()
                        return [k.Name or "" for k in self._container.GetChildren()]
            except Exception:
                continue
        return []

    @staticmethod
    def _active(names):
        for n in names:
            if not ACTIVE_RE.search(n):
                continue
            parts = [p.strip() for p in n.split(",")]
            who = parts[0]
            if not who or "(me)" in who.lower():
                continue                           # that's you
            if any("audio muted" in p.lower() for p in parts[1:]):
                continue                           # muted people aren't talking
            return who
        return None

    def run(self):
        with auto.UIAutomationInitializerInThread():
            try:
                CoInitialize()
            except Exception:
                pass
            level = 0.0
            while not self._stop.is_set():
                who = None
                try:
                    hwnds = find_meeting_windows()
                    if hwnds:
                        who = self._active(self._tile_names(hwnds))
                    else:
                        self._container = None
                    peak = self._peak()
                    now = time.monotonic()
                    if peak is None:
                        audible = True
                    else:
                        if peak > 0.015:
                            self._last_sound = now
                        audible = now - self._last_sound < 0.9
                        level += (min(1.0, (peak or 0) * 2.5) - level) * 0.5
                    if not audible:
                        who = None
                except Exception:
                    self._container = None
                with self.lock:
                    self.talking, self.level = who, (level if who else 0.0)
                self._stop.wait(SPEAKER_POLL_S)


# ------------------------------------------------------------------ animation
class Spring:
    """Damped spring (SwiftUI-style: response in seconds, damping ratio)."""

    def __init__(self, x, response=0.4, damping=0.75):
        self.x = self.target = float(x)
        self.v = 0.0
        self.set(response, damping)

    def set(self, response, damping):
        w = 2 * math.pi / response
        self.k, self.c = w * w, 2 * damping * w

    def step(self, dt):
        if self.settled:
            return False
        for _ in range(2):                       # 2 substeps for stability
            h = dt / 2
            self.v += (-self.k * (self.x - self.target) - self.c * self.v) * h
            self.x += self.v * h
        if abs(self.x - self.target) < 1e-3 and abs(self.v) < 1e-3:
            self.x, self.v = self.target, 0.0
        return True

    @property
    def settled(self):
        return self.x == self.target and self.v == 0.0


def _rgb(hexs):
    return tuple(int(hexs[i:i + 2], 16) for i in (1, 3, 5))


def _lerp_rgb(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _color_for(muted):
    return _rgb(GREY if muted is None else (RED if muted else GREEN))


def _font(px):
    for name in ("seguisb.ttf", "segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default()


def _initial(name):
    for ch in name:
        if ch.isalpha():
            return ch.upper()
    return "?"


# ------------------------------------------------------------ fast drawing
# Every frame is built at 1x from small cached sprites. A capsule of any width is
# a cached disc cut in half with its middle column stretched between the halves,
# and that works for blurred shadows/glows too, so nothing big is drawn or blurred
# per frame. (Drawing whole windows at 3x and blurring them every frame was what
# held it to ~30fps.)
_cache = {}


def _cached(key, make):
    v = _cache.get(key)
    if v is None:
        if len(_cache) > 900:
            _cache.clear()
        v = _cache[key] = make()
    return v


def _lut(a):
    a = max(0.0, min(1.0, a))
    return _cached(("lut", round(a * 255)), lambda: [round(v * a) for v in range(256)])


def _fade(im, a):
    """Copy of im with its alpha multiplied by a."""
    if a >= 0.998:
        return im
    im = im.copy()
    im.putalpha(im.getchannel("A").point(_lut(a)))
    return im


def _blit(dst, src, x, y):
    """alpha_composite src onto dst at (x, y), clipping at every edge."""
    x, y = int(round(x)), int(round(y))
    sx, sy = max(0, -x), max(0, -y)
    if sx >= src.width or sy >= src.height or x >= dst.width or y >= dst.height:
        return
    if sx or sy:
        src = src.crop((sx, sy, src.width, src.height))
    dst.alpha_composite(src, (x + sx, y + sy))


def _disc(h, fill, outline, ow, blur):
    """A disc of diameter h (whole px), drawn at SS and reduced; optionally
    outlined (ow px) and blurred. Returns (image, margin around the disc)."""
    def make():
        m = int(math.ceil(blur * 2.6)) + 1 if blur else 1
        size = h + 2 * m
        big = Image.new("RGBA", (size * SS, size * SS), (fill or outline)[:3] + (0,))
        d = ImageDraw.Draw(big)
        box = (m * SS, m * SS, (m + h) * SS - 1, (m + h) * SS - 1)
        if fill:
            d.ellipse(box, fill=fill)
        if outline:
            if fill:
                d.ellipse(box, outline=outline, width=max(1, round(ow * SS)))
            else:      # ring only: cut the inside out so the colour stays clean
                d.ellipse(box, fill=outline)
                i = ow * SS
                d.ellipse((box[0] + i, box[1] + i, box[2] - i, box[3] - i), fill=outline[:3] + (0,))
        img = big.reduce(SS)
        if blur:
            img = img.filter(ImageFilter.GaussianBlur(blur))
        return img, m
    return _cached(("disc", h, fill, outline, round(ow, 2), round(blur, 1)), make)


def _stadium(w, h, fill=None, outline=None, ow=1.0, blur=0.0):
    """Capsule w x h (whole px, w >= h). Returns (image, margin)."""
    h = max(2, int(round(h)))
    w = max(h, int(round(w)))
    disc, m = _disc(h, fill, outline, ow, blur)
    size = h + 2 * m
    if w == h:
        return disc, m

    def make():
        out = Image.new("RGBA", (w + 2 * m, size), (0, 0, 0, 0))
        half = m + h // 2
        out.paste(disc.crop((0, 0, half, size)), (0, 0))
        out.paste(disc.crop((half, 0, size, size)), (half + (w - h), 0))
        col = disc.crop((half - 1, 0, half, size))
        out.paste(col.resize((w - h, size)), (half, 0))
        return out
    return _cached(("stad", w, h, fill, outline, round(ow, 2), round(blur, 1)), make), m


def _scaled(im, k):
    if abs(k - 1) < 0.004:
        return im
    return im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.BILINEAR)


def _text_sprite(text, px, rgb):
    """Text drawn at SS and reduced: crisp edges at 1x."""
    def make():
        f = _font(round(px * SS))
        l, t, r, b = f.getbbox(text)
        pad = SS * 2
        big = Image.new("RGBA", (int(r - l) + 2 * pad, int(b - t) + 2 * pad), rgb + (0,))
        ImageDraw.Draw(big).text((pad - l, pad - t), text, font=f, fill=rgb + (255,))
        big = big.crop((0, 0, (big.width // SS) * SS, (big.height // SS) * SS))
        # vertical centre of the ink, so callers can centre it on a line
        return big.reduce(SS), (pad + (b - t) / 2) / SS
    return _cached(("text", text, round(px, 2), rgb), make)


try:                                              # 1 ms timers so frames land on time
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass


def refresh_rate():
    """Refresh rate of the fastest monitor (frames per second worth drawing)."""
    best = 60
    try:
        class DEVMODE(ctypes.Structure):
            _fields_ = [("dmDeviceName", wt.WCHAR * 32), ("dmSpecVersion", wt.WORD),
                        ("dmDriverVersion", wt.WORD), ("dmSize", wt.WORD),
                        ("dmDriverExtra", wt.WORD), ("dmFields", wt.DWORD),
                        ("dmPosition", wt.POINT), ("dmDisplayOrientation", wt.DWORD),
                        ("dmDisplayFixedOutput", wt.DWORD), ("dmColor", ctypes.c_short),
                        ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
                        ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
                        ("dmFormName", wt.WCHAR * 32), ("dmLogPixels", wt.WORD),
                        ("dmBitsPerPel", wt.DWORD), ("dmPelsWidth", wt.DWORD),
                        ("dmPelsHeight", wt.DWORD), ("dmDisplayFlags", wt.DWORD),
                        ("dmDisplayFrequency", wt.DWORD)]

        class DD(ctypes.Structure):
            _fields_ = [("cb", wt.DWORD), ("DeviceName", wt.WCHAR * 32),
                        ("DeviceString", wt.WCHAR * 128), ("StateFlags", wt.DWORD),
                        ("DeviceID", wt.WCHAR * 128), ("DeviceKey", wt.WCHAR * 128)]
        i = 0
        while True:
            dd = DD(); dd.cb = ctypes.sizeof(DD)
            if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
                break
            i += 1
            if not dd.StateFlags & 1:                 # attached to the desktop
                continue
            dm = DEVMODE(); dm.dmSize = ctypes.sizeof(DEVMODE)
            if user32.EnumDisplaySettingsW(dd.DeviceName, -1, ctypes.byref(dm)):
                if 30 <= dm.dmDisplayFrequency <= 500:
                    best = max(best, dm.dmDisplayFrequency)
    except Exception:
        pass
    return best


# ------------------------------------------------------------ speaker bubbles
class Bubble:
    def __init__(self, name, colour):
        self.name = name
        self.colour = colour
        self.slot = Spring(0, 0.46, 0.8)      # 0 = next to the pill, 1 = one further out...
        self.appear = Spring(0, 0.44, 0.6)    # 0..1, overshoots a little for a soft pop
        self.ring = Spring(0, 0.26, 1.0)      # green "talking" ring
        self.pulse = Spring(0, 0.16, 0.75)    # follows loudness while talking
        self.expand = Spring(0, 0.38, 0.84)   # 0 = round bubble, 1 = capsule showing the full name
        self.share = Spring(0, 0.6, 1.0)      # their share of the talking so far (thin ring)
        self.talk = 0.0                       # seconds spent talking this meeting
        self.appear.target = 1.0
        self.leaving = False
        self.last_spoke = time.monotonic()
        self.label = name if len(name) <= 24 else name[:23].rstrip() + "…"
        self.extra = 0                        # px the capsule adds when expanded (set on first draw)

    @property
    def springs(self):
        return (self.slot, self.appear, self.ring, self.pulse, self.expand, self.share)

    def leave(self):
        self.leaving = True
        self.appear.set(0.32, 1.0)
        self.appear.target = 0.0
        self.ring.target = self.pulse.target = 0.0

    @property
    def gone(self):
        return self.leaving and self.appear.settled


class SpeakerBubbles:
    """A row of initials beside the pill. Newest speaker sits next to the pill;
    whoever is talking gets a green ring that breathes with their voice."""

    def __init__(self, pill):
        self.p = pill
        s = pill.s
        self.d, self.g, self.pg = round(BUBBLE * s), round(BUBBLE_GAP * s), round(PILL_GAP * s)
        self.pad = round(9 * s)                                   # room for ring + shadow
        self.label_max = round(170 * s)                           # widest name capsule adds
        # +1 slot for one leaving, plus room for a name to slide out
        self.cw = 2 * self.pad + (MAX_BUBBLES + 1) * (self.d + self.g) + self.label_max
        self.ch = pill.ch
        top = tk.Toplevel(pill.root)
        top.overrideredirect(True)
        top.geometry(f"{self.cw}x{self.ch}+-9000+-9000")
        top.update()
        self.top = top
        self.hwnd = user32.GetAncestor(top.winfo_id(), 2)
        self._ensure_styles()
        push_layered(self.hwnd, Image.new("RGBA", (self.cw, self.ch), (0, 0, 0, 0)))
        self.bubbles = []          # oldest -> newest
        self.side = "left"
        self._colours = {}
        self._talk = {}            # name -> seconds talked this meeting
        self._fonts = {}
        self._plain = {}
        self._blank = True
        self._dirty = False
        self.win_x = -9000
        self.hovered = None

    def _f(self, px):
        if px not in self._fonts:
            self._fonts[px] = _font(px)
        return self._fonts[px]

    def _ensure_styles(self):
        ex = user32.GetWindowLongPtrW(self.hwnd, GWL_EXSTYLE)
        want = (ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
                | WS_EX_TOPMOST | WS_EX_TRANSPARENT)
        if want != ex:
            user32.SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE, want)

    # ---- state
    def update(self, talking, level):
        now = time.monotonic()
        dt = min(0.5, now - getattr(self, "_last_update", now))
        self._last_update = now
        if talking:                                    # talk time is kept per person, even
            self._talk[talking] = self._talk.get(talking, 0.0) + dt   # after their bubble fades
        live = [b for b in self.bubbles if not b.leaving]
        if talking:
            b = next((b for b in live if b.name == talking), None)
            if b is None:
                b = Bubble(talking, self._pick_colour(talking, live))   # pops in next to the pill
                self._measure(b)                       # draws their text sprites up front
                self.bubbles.append(b)
                live.append(b)
                self._dirty = True
            elif b is not live[-1]:
                self.bubbles.remove(b)                 # spoke again: slide back next to the pill
                self.bubbles.append(b)
                live.remove(b)
                live.append(b)
                b.appear.v += 1.2                      # tiny lift as it moves
                self._dirty = True
            b.last_spoke = now
        for b in live[:]:
            if b.name != talking and b is not self.hovered and now - b.last_spoke > FORGET_S:
                b.leave()
                live.remove(b)
        while len(live) > MAX_BUBBLES:
            live.pop(0).leave()
        total = sum(self._talk.get(b.name, 0.0) for b in live)
        for i, b in enumerate(live):
            b.slot.target = len(live) - 1 - i
            b.talk = self._talk.get(b.name, 0.0)
            # share of the talking among the people in the row (needs a couple of
            # people before it means anything)
            share = b.talk / total if total > 0 and len(live) > 1 else 0.0
            if abs(share - b.share.target) > 0.01:
                b.share.target = share
            on = b.name == talking
            b.ring.target = 1.0 if on else 0.0
            b.pulse.target = level if on else 0.0
        self.bubbles = [b for b in self.bubbles if not b.gone]

    def _pick_colour(self, name, live):
        """Person's usual colour, unless someone in the row already has it."""
        if name in self._colours:
            return self._colours[name]
        taken = {b.colour for b in live}
        h = 0
        for ch in name.lower():
            h = (h * 31 + ord(ch)) & 0xFFFFFFFF
        n = len(AVATAR_COLOURS)
        for i in range(n):
            c = _rgb(AVATAR_COLOURS[(h + i) % n])
            if c not in taken:
                break
        self._colours[name] = c                # keep it for the rest of the meeting
        return c

    def hover(self, active):
        """Expand whichever bubble the mouse is over into a capsule with the full name.
        The window stays click-through, so we hit-test the cursor ourselves."""
        hit = None
        if active and self.bubbles and not self._blank:
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            mx, my = pt.x - self.win_x, pt.y - self.p.wy
            tol = 3 * self.p.s
            if abs(my - self.ch / 2) <= self.d / 2 + tol:
                for b, (x0, x1) in self._rects().items():
                    if not b.leaving and x0 - tol <= mx <= x1 + tol:
                        hit = b
        if hit is not self.hovered:
            self.hovered = hit
            self._dirty = True
        # one name at a time: the next capsule waits until the last one has mostly
        # closed, otherwise sweeping across the row leaves two half-open capsules
        closing = any(b is not hit and b.expand.x > 0.35 for b in self.bubbles)
        for b in self.bubbles:
            if b is hit:
                if not closing or b.expand.x > 0.05:
                    b.expand.target = 1.0
            else:
                b.expand.target = 0.0

    def _rects(self):
        """Horizontal extent (x0, x1) of every bubble in window px. Bubbles further
        from the pill shift outward by however much the nearer ones have expanded."""
        out = {}
        for b in self.bubbles:
            off = b.slot.x * (self.d + self.g)
            for o in self.bubbles:
                if o is not b and o.extra:
                    off += o.expand.x * (o.extra + 0) * max(0.0, min(1.0, b.slot.x - o.slot.x))
            width = self.d + max(0.0, b.expand.x) * b.extra
            if self.side == "left":
                x1 = self.cw - self.pad - off
                out[b] = (x1 - width, x1)
            else:
                x0 = self.pad + off
                out[b] = (x0, x0 + width)
        return out

    def step(self, dt):
        moving = False
        for b in self.bubbles:
            for sp in b.springs:
                moving |= sp.step(dt)
        return moving

    # ---- geometry
    def _place(self):
        p = self.p
        pill_x, pill_y = p._pill_pos()
        need = self.pg + MAX_BUBBLES * (self.d + self.g)
        work = p._work_area(pill_x, pill_y)
        if work and pill_x - need < work[0]:
            self.side = "right"
        elif work and pill_x + p.w + need > work[2]:
            self.side = "left"
        # hug the pill's visible edge, which moves in when it shrinks to compact
        vw = p.h + (p.w - p.h) * max(0.0, p.wide.x)
        left = pill_x + (p.w - vw) / 2
        if self.side == "left":
            x = left - self.pg - (self.cw - self.pad)
        else:
            x = left + vw + self.pg - self.pad
        self.win_x = int(x)        # origin of the full row; the window itself is just the drawn strip
        user32.SetWindowPos(self.hwnd, None, int(x) + getattr(self, "_strip_x0", 0), int(p.wy),
                            0, 0, 0x1 | 0x4 | 0x10)

    def _bubble(self, b, sw, sh, sc):
        """One bubble at 1x: coloured capsule, initial at the end nearest the pill,
        the name revealed beside it as the capsule widens."""
        s = self.p.s
        near_left = self.side == "right"           # which end touches the pill side
        e = max(0.0, min(1.0, b.expand.x))
        if b.expand.target > 0:
            t = max(0.0, min(1.0, (e - 0.3) / 0.7)) ** 1.3   # text arrives after the capsule opens
        else:
            t = max(0.0, min(1.0, (e - 0.6) / 0.4)) ** 0.8   # and leaves before it closes

        def make():
            body, m = _stadium(sw, sh, fill=b.colour + (255,), outline=(255, 255, 255, 30),
                               ow=round(0.6 * s, 2))
            img = body.copy()
            ini, imid = _text_sprite(_initial(b.name), 13.5 * s, (255, 255, 255))
            ini = _scaled(ini, sc)
            icx = m + (sh / 2 if near_left else sw - sh / 2)
            _blit(img, ini, icx - ini.width / 2, m + sh / 2 - imid * sc + 0.4 * s)
            return img, m

        if t <= 0.01:
            img, m = _cached(("bub", b.name, b.colour, sw, sh, round(sc, 2), near_left), make)
            return img
        img, m = make()
        lab, lmid = _text_sprite(b.label, 12.5 * s, (255, 255, 255))
        lab = _fade(_scaled(lab, sc), t)
        slide = (1 - t) * 6 * s                          # drifts in towards the initial
        if near_left:
            lx = m + sh + 1 * s - slide - 2 * sc
        else:
            lx = m + sw - sh - 1 * s + slide - (lab.width - 2 * sc)
        layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        _blit(layer, lab, lx, m + sh / 2 - lmid * sc + 0.3 * s)
        layer.putalpha(ImageChops.multiply(layer.getchannel("A"), img.getchannel("A")))  # stay inside
        img.alpha_composite(layer)
        return img

    def _talk_ring(self, diam, lw, share):
        """Track + arc for someone's share of the talking, like an Activity ring."""
        q = round(max(0.0, min(1.0, share)) * 240)

        def make():
            k = SS
            size = (diam + 4) * k
            big = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(big)
            box = (2 * k, 2 * k, (diam + 2) * k - 1, (diam + 2) * k - 1)
            w_ = max(1, round(lw * k))
            d.ellipse(box, outline=(28, 28, 30, 150), width=w_)
            if q:
                d.arc(box, -90, -90 + 360 * q / 240, fill=(255, 255, 255, 235), width=w_)
            return big.reduce(k)
        return _cached(("talk", diam, round(lw, 2), q), make)

    def _measure(self, b):
        if not b.extra:
            _text_sprite(_initial(b.name), 13.5 * self.p.s, (255, 255, 255))
            txt, _ = _text_sprite(b.label, 12.5 * self.p.s, (255, 255, 255))
            b.extra = min(self.label_max, round(txt.width - 4 + 13 * self.p.s))

    def render(self):
        """Draw the row. Visibility follows the pill so they appear/hide together."""
        p = self.p
        s = p.s
        self._dirty = False
        vis = max(0.0, min(1.0, p.opacity.x))
        if vis <= 0.004 or not self.bubbles:
            if not self._blank:
                push_layered(self.hwnd, Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
                self._blank = True
            return
        self._blank = False
        self._ensure_styles()
        self._place()
        for b in self.bubbles:
            self._measure(b)
        rects = self._rects()
        grow = 0.75 + 0.25 * max(0.0, min(1.0, p.morph.x))       # rises with the pill
        # oldest first, so a bubble sliding back to the pill passes over the others;
        # the hovered one last so its capsule sits on top
        order = [b for b in self.bubbles if b is not self.hovered]
        order += [b for b in self.bubbles if b is self.hovered]
        items = []
        for b in order:
            a = max(0.0, b.appear.x)
            if a <= 0.01:
                continue
            sc = a * (1 + 0.07 * max(0.0, b.pulse.x)) * grow
            x0, x1 = rects[b]
            bh = max(2, round(self.d * sc))
            bw = max(bh, round((x1 - x0) * sc))
            items.append((b, min(1.0, a), sc, (x0 + x1) / 2, self.ch / 2, bw, bh))
        if not items:
            push_layered(self.hwnd, Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
            self._blank = True
            return
        # The window is wide (room for names) but mostly empty. Only the strip the
        # bubbles cover is drawn and sent, and the window is shrunk to that strip.
        mgn = round(16 * s)                                        # rings + shadow blur
        bx0 = max(0, int(min(i[3] - i[5] / 2 for i in items)) - mgn)
        bx1 = min(self.cw, int(max(i[3] + i[5] / 2 for i in items)) + mgn + 1)
        out = Image.new("RGBA", (max(1, bx1 - bx0), self.ch), (0, 0, 0, 0))
        items = [(b, al, sc, cx - bx0, cy, bw, bh) for b, al, sc, cx, cy, bw, bh in items]

        for b, alpha, sc, cx, cy, bw, bh in items:                # shadows under everything
            if bh > 4:
                shd, mg = _stadium(bw - 2, bh, fill=(0, 0, 0, 80), blur=round(4 * s, 1))
                _blit(out, _fade(shd, alpha), cx - (bw - 2) / 2 - mg, cy - bh / 2 + 2.5 * s - mg)

        for b, alpha, sc, cx, cy, bw, bh in items:
            ra = max(0.0, min(1.0, b.ring.x)) * alpha
            # talk-time ring around the initial. Hidden while they talk (green ring
            # takes over) and while the bubble is open as a name capsule.
            share = max(0.0, min(1.0, b.share.x))
            ta = alpha * (1 - max(0.0, min(1.0, b.expand.x * 3))) * (1 - ra) * min(1.0, share * 12)
            if ta > 0.02:
                diam = round(bh + 4 * s)
                ring = self._talk_ring(diam, 1.7 * s, share)
                ix = cx + (bw / 2 - bh / 2) * (1 if self.side == "left" else -1)
                _blit(out, _fade(ring, ta), ix - ring.width / 2, cy - ring.height / 2)
            # green "talking" ring: hugs the capsule, growing out from it as it fades in
            if ra > 0.01:
                gap = round((1.2 + 2.3 * ra) * s)
                rg, mg = _stadium(bw + 2 * gap, bh + 2 * gap, outline=_rgb(GREEN) + (255,), ow=round(2 * s, 2))
                _blit(out, _fade(rg, ra), cx - bw / 2 - gap - mg, cy - bh / 2 - gap - mg)
            img = self._bubble(b, bw, bh, sc)
            _blit(out, _fade(img, alpha), cx - img.width / 2, cy - img.height / 2)

        op = vis * ALPHA
        out.putalpha(out.getchannel("A").point(_lut(op)))
        self._strip_x0 = bx0
        push_layered(self.hwnd, out, (self.win_x + bx0, p.wy))

    def keep_on_top(self):
        self.top.attributes("-topmost", True)


# ------------------------------------------------------------------ the pill
class Pill:
    def __init__(self, monitor, speakers=None):
        self.mon = monitor
        self.spk = speakers
        self.ui_q = queue.Queue()
        self.root = tk.Tk()
        self.root.title(APP)
        self.s = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        if os.environ.get("MUTEGLOW_SCALE"):            # draw bigger, for sharp demo recordings
            self.s = float(os.environ["MUTEGLOW_SCALE"])
        self.w, self.h = round(W * self.s), round(H * self.s)
        self.cw, self.ch = self.w + 2 * round(PAD_X * self.s), self.h + 2 * round(PAD_Y * self.s)

        r = self.root
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        r.geometry(f"{self.cw}x{self.ch}")
        tk.Frame(r, width=self.cw, height=self.ch, cursor="hand2").pack()
        r.bind("<ButtonPress-1>", self._press)
        r.bind("<B1-Motion>", self._drag)
        r.bind("<ButtonRelease-1>", self._release)
        r.bind("<Enter>", lambda e: self._set_hover(True))
        r.bind("<Leave>", lambda e: self._set_hover(False))
        r.geometry("+-9000+-9000")                # map off-screen, then go layered
        r.update()
        self.hwnd = user32.GetAncestor(r.winfo_id(), 2)   # GA_ROOT
        self._ensure_styles()
        push_layered(self.hwnd, Image.new("RGBA", (self.cw, self.ch), (0, 0, 0, 0)))
        self._place_initial()

        # animation state
        self.morph = Spring(0, 0.42, 0.68)      # 0 = dot, 1 = full pill (overshoots)
        self.scale = Spring(0.55, 0.38, 0.6)
        self.opacity = Spring(0, 0.28, 1.0)
        self.xfade = Spring(1, 0.32, 1.0)       # colour/content crossfade progress
        self.pop = Spring(0, 0.34, 0.42)        # mic bounce when mute changes
        self.flash = Spring(0, 0.55, 1.0)       # glow in the new colour when mute changes
        self.compact = bool(load_config().get("compact", False))
        self.wide = Spring(0.0 if self.compact else 1.0, 0.42, 0.78)   # 0 = just the mic
        self.springs = (self.morph, self.scale, self.opacity, self.xfade, self.pop, self.flash, self.wide)
        self.visible = False
        self.hover = self.pressed = False
        self.shown_muted = None                 # state currently drawn
        self.prev_muted = None                  # state we're fading from
        self._content_cache = {}
        self._dirty = True
        self._frames = 0
        self.fps = refresh_rate()               # match the fastest screen (60, 120, 144...)

        self._drag_origin = None
        self._moved = False
        self.tray = None
        self.bubbles = SpeakerBubbles(self) if speakers else None
        for state in (True, False, None):         # draw sprites now, not on the first frame
            self._icon(state)
            _text_sprite("Zoom" if state is None else ("Muted" if state else "Live"), 14 * self.s, TEXT)

    # ---- window plumbing
    def _ensure_styles(self):
        ex = user32.GetWindowLongPtrW(self.hwnd, GWL_EXSTYLE)
        want = ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
        if want != ex:
            user32.SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE, want)

    # positions are stored as the PILL's top-left; the window adds padding around it
    @property
    def _pad(self):
        return (self.cw - self.w) // 2, (self.ch - self.h) // 2

    def _default_pos(self):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        return sw - self.w - round(24 * self.s), sh - self.h - round(72 * self.s)

    def _move_window(self, x, y):
        self.wx, self.wy = int(x), int(y)
        # SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
        user32.SetWindowPos(self.hwnd, None, self.wx, self.wy, 0, 0, 0x1 | 0x4 | 0x10)

    def _move_pill(self, x, y):
        px, py = self._pad
        self._move_window(x - px, y - py)

    def _pill_pos(self):
        px, py = self._pad
        return self.wx + px, self.wy + py

    def _clamp(self, x, y):
        """Keep the pill fully inside the work area of the monitor nearest to it.

        Checking against the whole virtual screen isn't enough: with monitors of
        different sizes or offsets that box has empty corners no screen shows.
        """
        w = self._work_area(x, y)
        if not w:
            return x, y
        x = min(max(int(x), w[0]), w[2] - self.w)
        y = min(max(int(y), w[1]), w[3] - self.h)
        return x, y

    def _work_area(self, x, y):
        """(left, top, right, bottom) of the work area of the monitor nearest the pill."""
        class MI(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                        ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]
        r = wt.RECT(int(x), int(y), int(x) + self.w, int(y) + self.h)
        user32.MonitorFromRect.restype = wt.HMONITOR
        hmon = user32.MonitorFromRect(ctypes.byref(r), 2)   # MONITOR_DEFAULTTONEAREST
        mi = MI(); mi.cbSize = ctypes.sizeof(MI)
        if not hmon or not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        w = mi.rcWork
        return w.left, w.top, w.right, w.bottom

    def _place_initial(self):
        x, y = self._default_pos()
        c = load_config()
        if "x" in c and "y" in c:
            x, y = self._clamp(int(c["x"]), int(c["y"]))
            if (x, y) != (int(c["x"]), int(c["y"])):
                save_config(x=x, y=y)
        self._move_pill(x, y)
        self._last_display_check = time.monotonic()

    def reset_position(self):
        x, y = self._default_pos()
        self._move_pill(x, y)
        save_config(x=x, y=y)

    # ---- mouse: hover / press / drag / click
    def _set_hover(self, on):
        self.hover = on
        self._retarget()

    def _press(self, e):
        self._drag_origin = (e.x_root, e.y_root, self.wx, self.wy)
        self._moved = False
        self.pressed = True
        self._retarget()

    def _drag(self, e):
        if not self._drag_origin:
            return
        sx, sy, wx, wy = self._drag_origin
        dx, dy = e.x_root - sx, e.y_root - sy
        if abs(dx) + abs(dy) > 4:
            self._moved = True
        if self._moved:
            self._move_window(wx + dx, wy + dy)

    def _release(self, _e):
        self.pressed = False
        if self._moved:
            x, y = self._clamp(*self._pill_pos())
            self._move_pill(x, y)              # snap back on screen if dropped off the edge
            save_config(x=x, y=y)
        elif self.visible:
            self.mon.request_toggle()
            with self.mon.lock:                       # optimistic flip: feels instant
                if self.mon.muted is not None:
                    self.mon.muted = not self.mon.muted
        self._drag_origin = None
        self._retarget()

    def _retarget(self):
        if self.visible:
            self.morph.target, self.opacity.target = 1.0, 1.0
            self.scale.target = 0.93 if self.pressed else (1.06 if self.hover else 1.0)
        else:
            self.morph.target, self.opacity.target, self.scale.target = 0.0, 0.0, 0.55

    # ---- rendering
    def _icon(self, muted):
        """The mic glyph at 1x (drawn at SS), centred in its sprite."""
        def make():
            S = self.s * SS
            size = round(24 * self.s) * SS
            big = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(big)
            tint = _color_for(muted) + (255,)
            cx = cy = size / 2
            lw = max(1, round(1.7 * S))
            d.rounded_rectangle((cx - 3.6 * S, cy - 9 * S, cx + 3.6 * S, cy + 2 * S), radius=3.6 * S, fill=tint)
            d.arc((cx - 6.6 * S, cy - 7.4 * S, cx + 6.6 * S, cy + 5.2 * S), 0, 180, fill=tint, width=lw)
            d.line((cx, cy + 5 * S, cx, cy + 8.6 * S), fill=tint, width=lw)
            if muted:
                p = (cx - 7.5 * S, cy - 9.5 * S, cx + 7.5 * S, cy + 9 * S)
                d.line(p, fill=(0, 0, 0, 0), width=round(4.6 * S))     # knock-out gap
                d.line(p, fill=tint, width=lw)
                for (px, py) in ((p[0], p[1]), (p[2], p[3])):            # rounded caps
                    d.ellipse((px - lw / 2, py - lw / 2, px + lw / 2, py + lw / 2), fill=tint)
            return big.reduce(SS)
        return _cached(("icon", muted, self.s), make)

    def _draw_content(self, layer, ox, oy, muted, a, cs, wide, pop):
        """Mic + label onto layer, centred on (ox, oy). wide=1: mic and label as a
        group; wide=0 (compact): mic alone. cs scales everything, pop bounces the mic."""
        if a <= 0.01:
            return
        label = "Zoom" if muted is None else ("Muted" if muted else "Live")
        txt, tmid = _text_sprite(label, 14 * self.s, TEXT)
        icon_w, gap = 13 * self.s, 7 * self.s
        group = icon_w + gap + (txt.width - 4)
        cx = (icon_w / 2 - group / 2) * wide                 # icon centre, relative to the pill centre
        ic = _scaled(self._icon(muted), cs * (1 + 0.2 * pop))
        _blit(layer, _fade(ic, a), ox + cx * cs - ic.width / 2, oy - ic.height / 2)
        la = a * max(0.0, min(1.0, (wide - 0.4) / 0.6)) ** 1.4      # label fades with the width
        if la > 0.01:
            t = _scaled(txt, cs)
            _blit(layer, _fade(t, la), ox + (cx + icon_w / 2 + gap - 2) * cs, oy - tmid * cs)

    def _render(self):
        cw, ch = self.cw, self.ch
        if self.opacity.x <= 0.004:
            return _cached(("blank", cw, ch), lambda: Image.new("RGBA", (cw, ch), (0, 0, 0, 0)))
        s = self.s
        m = max(0.0, self.morph.x)
        sc = max(0.05, self.scale.x)
        wide = max(0.0, self.wide.x)
        ph = max(2, round(self.h * sc))
        pw = max(ph, round((self.h + (self.w - self.h) * m * wide) * sc))
        x0, y0 = (cw - pw) // 2, (ch - ph) // 2
        out = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))

        # soft drop shadow
        shd, mg = _stadium(pw - 2, ph, fill=(0, 0, 0, 95), blur=round(5 * s, 1))
        _blit(out, shd, x0 + 1 - mg, y0 + round(3 * s) - mg)

        # mute just changed: a soft glow in the new colour blooms out and fades
        fl = max(0.0, min(1.0, self.flash.x))
        if fl > 0.01 and self.shown_muted is not None:
            sp = round((1 - fl) * 5 * s + 1.5 * s)
            glow, mg = _stadium(pw + 2 * sp, ph + 2 * sp, fill=_color_for(self.shown_muted) + (170,),
                                blur=round(4 * s, 1))
            _blit(out, _fade(glow, fl), x0 - sp - mg, y0 - sp - mg)

        # body: flat dark capsule + faint hairline
        body, bm = _stadium(pw, ph, fill=BODY + (255,), outline=(255, 255, 255, 22), ow=round(0.6 * s, 2))
        reveal = max(0.0, min(1.0, (m - 0.55) / 0.45))
        if reveal > 0:
            body = body.copy()
            layer = Image.new("RGBA", body.size, (0, 0, 0, 0))
            t = max(0.0, min(1.0, self.xfade.x))
            for state, a in ((self.prev_muted, max(0.0, 1 - 1.8 * t) ** 1.5), (self.shown_muted, t ** 0.7)):
                if state == self.shown_muted and state == self.prev_muted and a < 1:
                    continue
                cs = sc * (0.9 + 0.1 * (t if state == self.shown_muted else 1 - t))
                self._draw_content(layer, bm + pw / 2, bm + ph / 2, state, a * reveal, cs, wide,
                                   self.pop.x if state == self.shown_muted else 0.0)
            # keep the content inside the pill while it's still growing
            layer.putalpha(ImageChops.multiply(layer.getchannel("A"), body.getchannel("A")))
            body.alpha_composite(layer)
        _blit(out, body, x0 - bm, y0 - bm)

        op = max(0.0, min(1.0, self.opacity.x)) * ALPHA
        out.putalpha(out.getchannel("A").point(_lut(op)))
        return out

    # ---- main loop
    def _tick(self):
        while not self.ui_q.empty():
            try:
                self.ui_q.get_nowait()()
            except Exception:
                pass

        # Monitors can be unplugged or rearranged while we run: every 2s make
        # sure the pill is still on a real screen.
        now = time.monotonic()
        if self._drag_origin is None and now - getattr(self, "_last_display_check", 0) > 2:
            self._last_display_check = now
            x, y = self._pill_pos()
            cx, cy = self._clamp(x, y)
            if (cx, cy) != (x, y):
                self._move_pill(cx, cy)
                save_config(x=cx, y=cy)

        with self.mon.lock:
            in_meeting, muted, focused = self.mon.in_meeting, self.mon.muted, self.mon.zoom_focused
        want = in_meeting and (not focused or self._drag_origin is not None)

        if want != self.visible:
            self.visible = want
            if want:                                   # spring out of a dot
                self.morph.x, self.morph.v = 0.0, 0.0
                self.scale.x, self.scale.v = 0.55, 0.0
                self.prev_muted = self.shown_muted = muted
                self.xfade.x, self.xfade.target, self.xfade.v = 1.0, 1.0, 0.0
                self.morph.set(0.45, 0.66)
                self.root.attributes("-topmost", True)
            else:
                self.morph.set(0.3, 0.95)              # tuck away, no bounce
                self.hover = self.pressed = False
            self._retarget()

        if muted != self.shown_muted and self.visible:
            self.prev_muted, self.shown_muted = self.shown_muted, muted
            self.xfade.x, self.xfade.target, self.xfade.v = 0.0, 1.0, 0.0
            self.scale.v -= 1.1                        # small squish + bounce on change
            self.pop.x, self.pop.v = 0.0, 9.0          # mic pops and settles
            self.flash.x, self.flash.v = 1.0, 0.0      # quick glow in the new colour
            self._update_tray(in_meeting, muted)
        elif muted != self.shown_muted:
            self.prev_muted = self.shown_muted = muted
            self._update_tray(in_meeting, muted)

        # step by the real time since the last frame, so animations keep their speed
        # even if a frame runs late
        dt = min(0.05, max(0.001, now - getattr(self, "_last_frame", now - 1.0 / self.fps)))
        self._last_frame = now
        moving = any([s.step(dt) for s in self.springs])
        if moving or self._dirty:
            self._dirty = False
            self._ensure_styles()
            try:
                push_layered(self.hwnd, self._render())
            except Exception:
                pass

        if self.bubbles:
            with self.spk.lock:
                talking, level = self.spk.talking, self.spk.level
            self.bubbles.hover(self.visible and self._drag_origin is None)
            self.bubbles.update(talking if in_meeting else None, level)
            if not in_meeting:
                self.bubbles._talk.clear()                   # talk time is per meeting
            if not in_meeting and self.bubbles.bubbles:      # meeting over: clear the row
                for b in self.bubbles.bubbles:
                    if not b.leaving:
                        b.leave()
            b_moving = self.bubbles.step(dt)
            try:
                if b_moving or moving or self.bubbles._dirty:
                    self.bubbles.render()
                elif self.visible and not self.bubbles._blank:
                    self.bubbles._place()                    # follow the pill while dragging
            except Exception:
                import traceback
                log("bubbles render failed:\n" + traceback.format_exc())
            moving = moving or b_moving

        self._frames += 1
        if self.visible and self._frames % self.fps == 0:
            self.root.attributes("-topmost", True)    # stay above newer topmost windows
            if self.bubbles:
                self.bubbles.keep_on_top()
        if moving or self.visible:
            # one frame per screen refresh, timed against a fixed schedule so frames
            # don't drift late
            frame = 1.0 / self.fps
            due = getattr(self, "_due", now) + frame
            t = time.monotonic()
            if due < t - frame:                           # fell behind: don't try to catch up
                due = t + frame * 0.5
            self._due = due
            self.root.after(max(1, int((due - t) * 1000)), self._tick)
        else:
            self._due = time.monotonic()
            self.root.after(50, self._tick)

    # ---- tray
    def _tray_image(self, color):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((2, 2, 62, 62), fill=BODY)
        d.rounded_rectangle((25, 12, 39, 36), radius=7, fill=color)
        d.arc((17, 18, 47, 44), start=0, end=180, fill=color, width=4)
        d.line((32, 44, 32, 52), fill=color, width=4)
        return img

    def _update_tray(self, in_meeting, muted):
        if not self.tray:
            return
        self.tray.icon = self._tray_image(_color_for(muted))
        status = ("No meeting" if not in_meeting else
                  "Muted" if muted else "Live" if muted is False else "Meeting (state unknown)")
        self.tray.title = f"{APP} — {status}"

    def _toggle_autostart(self, *_):
        on = not load_config().get("autostart", True)
        save_config(autostart=on)
        set_autostart(on)

    def set_compact(self, on):
        """Compact: the pill shrinks to a round button with just the mic."""
        self.compact = on
        self.wide.target = 0.0 if on else 1.0
        save_config(compact=on)

    def _start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Compact", lambda: self.ui_q.put(lambda: self.set_compact(not self.compact)),
                             checked=lambda _: self.compact),
            pystray.MenuItem("Reset position", lambda: self.ui_q.put(self.reset_position)),
            pystray.MenuItem("Start with Windows", self._toggle_autostart,
                             checked=lambda _: load_config().get("autostart", True)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda: self.ui_q.put(self.quit)),
        )
        self.tray = pystray.Icon(APP, self._tray_image(_rgb(GREY)), f"{APP} — No meeting", menu)
        self.tray.run_detached()

    def quit(self):
        self.mon.stop()
        if self.spk:
            self.spk.stop()
        if self.tray:
            self.tray.stop()
        self.root.destroy()

    def run(self):
        self._start_tray()
        self._tick()
        self.root.mainloop()


def _self_install():
    """The .exe installs itself: run it from Downloads (or anywhere) and it copies
    itself to %LOCALAPPDATA%\\MuteGlow, starts from there and turns on autostart.
    Running a newer download again updates the installed copy.
    Returns True if this process should exit because the installed copy took over."""
    import shutil
    import subprocess
    here = os.path.abspath(sys.executable)
    src_dir = os.path.dirname(here)
    folder_build = os.path.isdir(os.path.join(src_dir, "_internal"))   # exe + _internal folder
    dest_dir = os.path.join(INSTALL_DIR, "app") if folder_build else INSTALL_DIR
    target = os.path.join(dest_dir, APP + ".exe")
    if os.path.normcase(here) == os.path.normcase(target):
        return False
    try:
        os.makedirs(dest_dir, exist_ok=True)
        # an older copy may be running: ask it to quit so the files can be replaced
        subprocess.run(["taskkill", "/IM", APP + ".exe", "/F", "/FI", f"PID ne {os.getpid()}"],
                       capture_output=True, creationflags=0x08000000)
        for _ in range(20):
            try:
                if folder_build:
                    shutil.copytree(src_dir, dest_dir, dirs_exist_ok=True)
                else:
                    shutil.copy2(here, target)
                break
            except PermissionError:
                time.sleep(0.25)
        else:
            return False                          # couldn't install; just run from here
        subprocess.Popen([target], close_fds=True, creationflags=0x00000008)   # DETACHED_PROCESS
        log(f"installed to {target}")
        return True
    except Exception as e:
        log(f"self-install failed: {e}")
        return False


def _single_instance():
    kernel32.CreateMutexW(None, False, "Local\\MuteGlowSingleInstance")
    return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    testing = os.environ.get("MUTEGLOW_TEST") == "1"   # build checks: don't install or touch autostart
    if FROZEN and not testing and _self_install():
        sys.exit(0)
    if not _single_instance():
        sys.exit(0)
    if load_config().get("autostart", True) and not testing:
        set_autostart(True)                    # (re)register this script's path
    # At sign-in (especially right after a Windows update) the taskbar may not
    # exist yet and the tray icon fails to register. Wait for it.
    for _ in range(120):
        if user32.FindWindowW("Shell_TrayWnd", None):
            break
        time.sleep(1)
    log("started")
    mon = ZoomMonitor()
    mon.start()
    spk = SpeakerMonitor()
    spk.start()
    for attempt in range(6):
        try:
            Pill(mon, spk).run()
            return                             # normal quit from the tray
        except Exception:
            import traceback
            log(f"pill failed (attempt {attempt + 1}):\n" + traceback.format_exc())
            time.sleep(10)


if __name__ == "__main__":
    main()
