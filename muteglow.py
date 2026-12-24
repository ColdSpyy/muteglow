"""MuteGlow - a floating Zoom mute button for Windows.

Sits in the tray all the time (starts with Windows). While you're in a Zoom
meeting a small round button floats above everything: a red crossed-out mic when
you're muted, a green mic when you're live. Click it to mute or unmute, drag it
to move it. It goes away by itself when the meeting ends. Whoever is talking
shows up next to it as a small bubble with their initial.

Requires: pip install pystray Pillow comtypes pycaw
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

APP = "MuteGlow"
TESTING = os.environ.get("MUTEGLOW_TEST") == "1"     # test runs: own settings, no autostart
HOME = (TESTING and os.environ.get("MUTEGLOW_HOME")) or os.path.join(os.environ.get("APPDATA", "."), APP)

# pythonw has no console, so anything that goes wrong would vanish. Keep a log.
LOG = os.path.join(HOME, "muteglow.log")


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        if os.path.exists(LOG) and os.path.getsize(LOG) > 400_000:
            os.replace(LOG, LOG + ".old")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + msg.rstrip() + "\n")
    except Exception:
        pass


def log_error(where):
    """Log the current exception, but not the same one over and over."""
    import traceback
    text = traceback.format_exc()
    key, now = (where, text[-200:]), time.monotonic()
    if now - log_error.seen.get(key, -1e9) > 60:
        log_error.seen[key] = now
        log(f"{where}:\n{text}")


log_error.seen = {}


def _excepthook(kind, value, tb):
    import traceback
    log("crash:\n" + "".join(traceback.format_exception(kind, value, tb)))


sys.excepthook = _excepthook

import comtypes
import comtypes.client
import pystray
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

try:                                      # optional: Zoom's audio level, to know if anyone is audible
    from pycaw.pycaw import (AudioUtilities, IAudioMeterInformation,
                             IAudioSessionControl2, IAudioSessionManager2)
except Exception:
    AudioUtilities = None

RED, GREEN, GREY = "#FF453A", "#30D158", "#8E8E93"   # Apple system colours (dark)
BODY = (28, 28, 30)                                    # button background
SIZE = 36                 # button diameter in logical px (scaled for DPI)
PAD = 16                  # transparent margin for shadow + spring overshoot
ALPHA = 0.94
SS = 3                    # supersampling factor for anti-aliased rendering
MAX_FPS = 120
IDLE_MS = 30              # how often the UI looks for news when nothing is moving
# speaker bubbles: one small avatar per person who spoke, newest next to the button
BUBBLE, BUBBLE_GAP, PILL_GAP = 30, 6, 8   # logical px
MAX_BUBBLES = 4
FORGET_S = 20                             # drop someone who hasn't spoken for 20s
AVATAR_COLOURS = ("#BF5AF2", "#5E5CE6", "#0A84FF", "#40C8E0", "#30B0C7",
                  "#FF9F0A", "#FF375F", "#AC8E68")
CONFIG = os.path.join(HOME, "config.json")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

user32 = ctypes.WinDLL("user32")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32")


# ---------------------------------------------------------- reading Zoom's labels
# Zoom names its controls for screen readers. These turn those labels into facts.
# "Unmute, currently muted, Alt+A ..." / "Mute, currently unmuted, ..." / "Unmute my audio"
MUTE_RE = re.compile(r"^\s*(un)?mute\s*(,|my audio\b|audio\b|\(|$)", re.I)


def mute_state(label, sure=False):
    """True = you're muted, False = you're live, None = this isn't your mute button.
    sure: only accept labels that can't be about somebody else ("Mute" alone could be)."""
    label = label or ""
    m = MUTE_RE.match(label)
    if not m or (sure and not re.search(r"currently|my audio", label, re.I)):
        return None
    return bool(m.group(1))


# What Zoom puts in front of a name in some layouts: "Video content Sara, ..."
_LAYOUT_RE = re.compile(
    r"^\s*(?:(?:multi-|active\s+)?speaker\s+|spotlight(?:ed)?\s+|pinned\s+|gallery\s+)?"
    r"video(?:\s+(?:content|renders?|area|tile|panel|container|of|for))+\b[\s:,\-\u2013]*", re.I)
_HELP_RE = re.compile(r"^use (?:the )?arrow keys? to navigate[\s,]*"
                      r"(?:and press tab for more options[\s,]*)?", re.I)
# What Zoom puts after a name
_STATUS = ("computer audio", "phone audio", "telephone", "audio muted", "audio unmuted", "audio is",
           "no audio", "video on", "video off", "video currently", "no video", "active speaker",
           "screen sharing", "sharing", "hand raised", "raised hand", "recording", "closed caption",
           "spotlight", "pinned", "muted", "unmuted", "currently muted", "currently unmuted")
_ROLES = {"host", "co-host", "cohost", "me", "you", "guest", "external", "internal", "panelist",
          "attendee", "presenter", "interpreter", "unverified", "signed in", "original sound"}


class Tile:
    """One person as Zoom describes them."""
    __slots__ = ("name", "me", "muted", "active", "single")

    def __init__(self, name, me, muted, active, single):
        self.name, self.me, self.muted, self.active, self.single = name, me, muted, active, single


def parse_tile(label):
    """'Video content Sara Ali(Host), Computer audio unmuted,Video on, Active speaker' -> Tile,
    or None if the label isn't a person."""
    text = (label or "").strip()
    rest = _LAYOUT_RE.sub("", text, count=1)
    single = rest != text                        # the one big tile of Speaker view / the mini window
    rest = _HELP_RE.sub("", rest)
    parts = rest.split(",")
    cut = next((i for i, p in enumerate(parts) if p.strip().lower().startswith(_STATUS)), None)
    if not cut:                                  # no status after a name: a caption or container
        return None
    name, me = ",".join(parts[:cut]).strip(), False
    while True:                                  # "(Host, me)", "(Guest)", "(she/her)"
        m = re.search(r"\s*\(([^()]*)\)\s*$", name)
        words = [w.strip().lower() for w in m.group(1).split(",")] if m else []
        if not words or not all(w in _ROLES or re.fullmatch(r"[a-z]+(/[a-z]+)+", w) for w in words):
            break
        me = me or "me" in words or "you" in words
        name = name[:m.start()].strip()
    if not name:
        return None
    status = [p.strip().lower() for p in parts[cut:]]
    muted = None
    for p in status:
        if "unmuted" in p:
            muted = False
        elif "muted" in p or p.startswith("no audio"):
            muted = True
    return Tile(name, me, muted, any("active speaker" in p for p in status), single)


def who_is_talking(tiles):
    """Pick the person speaking, given that somebody is audible."""
    others = [t for t in tiles if not t.me and t.muted is not True]
    for t in others:
        if t.active:
            return t.name
    if len({t.name for t in others}) == 1:       # only one person could be making the sound
        return others[0].name
    for t in others:
        if t.single:                             # Speaker view shows whoever is talking
            return t.name
    return None


def initial(name):
    for test in (str.isalpha, str.isalnum):
        for ch in name:
            if test(ch):
                return ch.upper()[:1]
    return "\u2022"


# ------------------------------------------------------------------ Win32 API
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


_ENUM = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
for _fn, _res, _args in (
        ("GetForegroundWindow", wt.HWND, []),
        ("GetAncestor", wt.HWND, [wt.HWND, wt.UINT]),
        ("GetWindowLongPtrW", ctypes.c_ssize_t, [wt.HWND, ctypes.c_int]),
        ("SetWindowLongPtrW", ctypes.c_ssize_t, [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]),
        ("SetWindowPos", wt.BOOL, [wt.HWND, wt.HWND] + [ctypes.c_int] * 4 + [wt.UINT]),
        ("GetDC", wt.HDC, [wt.HWND]),
        ("ReleaseDC", ctypes.c_int, [wt.HWND, wt.HDC]),
        ("UpdateLayeredWindow", wt.BOOL,
         [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE), wt.HDC,
          ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD]),
        ("FindWindowW", wt.HWND, [wt.LPCWSTR, wt.LPCWSTR]),
        ("FindWindowExW", wt.HWND, [wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR]),
        ("EnumChildWindows", wt.BOOL, [wt.HWND, _ENUM, wt.LPARAM]),
        ("GetClassNameW", ctypes.c_int, [wt.HWND, wt.LPWSTR, ctypes.c_int]),
        ("IsWindow", wt.BOOL, [wt.HWND]),
        ("IsWindowVisible", wt.BOOL, [wt.HWND]),
        ("GetWindowRect", wt.BOOL, [wt.HWND, ctypes.POINTER(wt.RECT)]),
        ("GetWindowThreadProcessId", wt.DWORD, [wt.HWND, ctypes.POINTER(wt.DWORD)]),
        ("PostMessageW", wt.BOOL, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]),
        ("GetCursorPos", wt.BOOL, [ctypes.POINTER(wt.POINT)]),
        ("MonitorFromRect", wt.HMONITOR, [ctypes.POINTER(wt.RECT), wt.DWORD]),
        ("GetMonitorInfoW", wt.BOOL, [wt.HMONITOR, ctypes.POINTER(MONITORINFO)])):
    getattr(user32, _fn).restype = _res
    getattr(user32, _fn).argtypes = _args
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p),
                                   wt.HANDLE, wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wt.HDC]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]

GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x80000, 0x80, 0x8000000, 0x8
WS_EX_TRANSPARENT = 0x20                  # clicks pass through
SWP_MOVE = 0x1 | 0x4 | 0x10               # NOSIZE | NOZORDER | NOACTIVATE
SWP_RAISE = 0x1 | 0x2 | 0x10              # NOSIZE | NOMOVE | NOACTIVATE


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
    try:
        if bits:
            ctypes.memmove(bits, data, len(data))
            blend = BLENDFUNCTION(0, 0, 255, 1)            # AC_SRC_OVER, AC_SRC_ALPHA
            dst = ctypes.byref(wt.POINT(int(pos[0]), int(pos[1]))) if pos else None
            user32.UpdateLayeredWindow(hwnd, screen, dst, ctypes.byref(wt.SIZE(w, h)), mem,
                                       ctypes.byref(wt.POINT(0, 0)), 0, ctypes.byref(blend), 2)
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)


# --------------------------------------------------------------- Zoom's windows
MAIN_CLASSES = ("ConfMultiTabContentWndClass",   # the meeting window (hidden while minimised or sharing)
                "ZPContentViewWndClass")         # the same in older versions of Zoom
SHARE_CLASSES = ("ZPFloatToolbarClass",          # the bar at the top while you share your screen
                 "ZPToolBarParentWndClass")      # the same in older versions
MINI_CLASSES = ("ZPFloatVideoWndClass", "VideoFrameWndClass")    # small video while minimised or sharing
TOOLBAR_CLASS, VIDEO_CLASS = "ZPControlPanelClass", "VideoContainerWndClass"
ZOOM_EXES = {"zoom.exe"}
if TESTING and os.environ.get("MUTEGLOW_ZOOM_EXE"):
    ZOOM_EXES = {os.environ["MUTEGLOW_ZOOM_EXE"].lower()}


def _proc_name(pid):
    h = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = wt.DWORD(1024)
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
    b = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, b, 128)
    return b.value


_zoom_pids = {}


def _is_zoom(hwnd):
    pid, now = _pid_of(hwnd), time.monotonic()
    known = _zoom_pids.get(pid)
    if known is None or now - known[1] > 10:      # process ids get reused, so don't trust it forever
        if len(_zoom_pids) > 50:
            _zoom_pids.clear()
        known = _zoom_pids[pid] = (_proc_name(pid) in ZOOM_EXES, now)
    return known[0]


def _on_screen(hwnd):
    if not user32.IsWindowVisible(hwnd):
        return False
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.right - r.left > 5 and r.bottom - r.top > 5


def zoom_windows(classes):
    """[(hwnd, class, on_screen)] of Zoom's top-level windows with these classes."""
    out = []
    for cls in classes:
        h = None
        while True:
            h = user32.FindWindowExW(None, h, cls, None)
            if not h or len(out) > 60:
                break
            if _is_zoom(h):
                out.append((h, cls, _on_screen(h)))
    return out


def video_strips():
    """The loose row of people Zoom puts on top of a full screen share. Its class name is
    generated and changes, its title doesn't."""
    out, h = [], None
    while len(out) < 4:
        h = user32.FindWindowExW(None, h, None, "VideoPortContainer")
        if not h:
            break
        if _is_zoom(h) and _on_screen(h):
            out.append(h)
    return out


def child_windows(hwnd, cls):
    out = []

    @_ENUM
    def cb(h, _):
        if _class_of(h) == cls:
            out.append(h)
        return True

    user32.EnumChildWindows(hwnd, cb, 0)
    return out


def meeting_is_focused():
    fg = user32.GetForegroundWindow()
    return bool(fg) and _class_of(fg) in MAIN_CLASSES and _is_zoom(fg)


# --------------------------------------------------------------- UI Automation
class Uia:
    """Thin layer over Windows UI Automation. Make one per thread."""
    NAME, KIND = 30005, 30003
    BUTTON = 50000
    INVOKE, LEGACY = 10000, 10018
    _connecting = threading.Lock()                 # two threads connecting at once can collide

    def __init__(self):
        with self._connecting:
            self._connect()

    def _connect(self):
        self.api = comtypes.client.GetModule("UIAutomationCore.dll")
        try:
            self.com = comtypes.client.CreateObject(
                "{e22ad333-b25f-460c-83d0-0581107395c9}", interface=self.api.IUIAutomation2)
            self.com.ConnectionTimeout = 1500      # if Zoom hangs, we don't
            self.com.TransactionTimeout = 1500
        except Exception:
            self.com = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=self.api.IUIAutomation)
        self._names = self.com.CreateCacheRequest()
        self._names.AddProperty(self.NAME)
        self._buttons = self.com.CreatePropertyCondition(self.KIND, self.BUTTON)
        self._all = self.com.CreateTrueCondition()

    def _query(self, hwnd, condition):
        """[(element, label)] of everything under a window, fetched in one round trip."""
        found = self.com.ElementFromHandle(hwnd).FindAllBuildCache(7, condition, self._names)
        out = []
        for i in range(found.Length):
            el = found.GetElement(i)
            out.append((el, el.CachedName or ""))
        return out

    def buttons(self, hwnd):
        return self._query(hwnd, self._buttons)

    def labels(self, hwnd):
        return [name for _, name in self._query(hwnd, self._all) if name]

    def press(self, el):
        """The control's own default action. Takes ~10 ms in Zoom and needs no focus."""
        el.GetCurrentPattern(self.LEGACY).QueryInterface(
            self.api.IUIAutomationLegacyIAccessiblePattern).DoDefaultAction()

    def invoke(self, el):
        """The textbook way. Zoom takes 2 seconds to answer it, so it's the last resort."""
        el.GetCurrentPattern(self.INVOKE).QueryInterface(self.api.IUIAutomationInvokePattern).Invoke()

    @staticmethod
    def click(el, hwnd):
        """Mouse messages straight to the window the button lives in. Doesn't move the cursor."""
        b, w = el.CurrentBoundingRectangle, wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(w))
        # left part of the button: the right edge can hold a small "options" arrow
        x = b.left + max(4, (b.right - b.left) // 3) - w.left
        y = (b.top + b.bottom) // 2 - w.top
        if b.right <= b.left or x < 0 or y < 0:
            raise OSError("button has no place on screen")
        at = (y & 0xFFFF) << 16 | (x & 0xFFFF)
        for msg, held in ((0x200, 0), (0x201, 1), (0x202, 0)):   # move, down, up
            user32.PostMessageW(hwnd, msg, held, at)


class Worker(threading.Thread):
    """A background loop with its own COM apartment that survives anything going wrong."""

    def __init__(self):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self._stopping = threading.Event()
        self._wake = threading.Event()

    def stop(self):
        self._stopping.set()
        self._wake.set()

    def step(self, uia):
        """Do one round, return the seconds to wait before the next."""
        raise NotImplementedError

    def reset(self):
        pass

    def run(self):
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        uia, errors = None, 0
        while not self._stopping.is_set():
            wait = 0.5
            try:
                if uia is None:
                    uia = Uia()
                wait = self.step(uia)
                errors = 0
            except Exception:
                log_error(type(self).__name__)
                self.reset()
                errors += 1
                if errors >= 5:                    # start over with a fresh connection
                    uia, errors = None, 0
            self._wake.wait(wait)
            self._wake.clear()


class ZoomMonitor(Worker):
    """Knows whether you're in a meeting and muted, and presses Zoom's mute button."""

    PRESS_WAIT = 0.9          # how long Zoom gets to react before we try another way
    PRESS_GAP = 0.23          # Zoom silently ignores a press that comes sooner after the last one
    SHOW_WANTED = 0.85        # how long the button may show what you asked for, unconfirmed

    def __init__(self):
        super().__init__()
        self.in_meeting = False
        self.muted = None          # True / False / None (no mute button: not connected to audio)
        self.focused = False
        self.refused = 0           # counts presses Zoom didn't accept
        self._want, self._want_at = None, 0.0
        self._btn = self._host = None      # Zoom's mute button and the window it lives in
        self._seen, self._windows, self._looked = [], [], -1e9
        self._alive_at = self._pressed_at = -1e9
        self._was_in = False

    # ---- used by the UI
    def snapshot(self):
        with self.lock:
            muted = self.muted
            if self._want is not None and muted is not None \
                    and time.monotonic() - self._want_at < self.SHOW_WANTED:
                muted = self._want
            return self.in_meeting, muted, self.focused, self.refused

    def request(self, muted):
        with self.lock:
            self._want, self._want_at = muted, time.monotonic()
        self._wake.set()

    # ---- finding and reading the button
    def reset(self):
        self._btn = self._host = None
        self._looked = -1e9

    def _find_button(self, uia, windows):
        """Go straight to Zoom's toolbar windows. They keep working while the meeting
        window is minimised or replaced by the sharing bar."""
        # a bar you can see first, then the hidden one
        for hwnd, cls, seen in sorted(windows, key=lambda w: (not w[2], w[1] in MAIN_CLASSES)):
            bars = child_windows(hwnd, TOOLBAR_CLASS)
            for host in bars or [hwnd]:
                try:
                    for el, label in uia.buttons(host):
                        if mute_state(label, sure=not bars and cls in MAIN_CLASSES) is not None:
                            return el, host
                except comtypes.COMError:
                    continue
        return None, None

    def _read(self):
        if self._btn is None:
            return None
        try:
            state = mute_state(self._btn.CurrentName)
        except comtypes.COMError:                  # the button is gone
            state = None
        if state is None:
            self._btn = self._host = None
        return state

    def _press(self, uia, want):
        """Press until Zoom agrees. Every attempt is checked against Zoom's own label,
        so a slow answer can't turn into a double press."""
        for how in ("press", "click", "invoke"):
            if self._btn is None:
                self._btn, self._host = self._find_button(uia, self._windows)
                if self._btn is None:
                    return False
            if self._read() == want:
                return True
            worked, self._pressed_at = True, time.monotonic()
            try:
                if how == "click":
                    uia.click(self._btn, self._host)
                else:
                    getattr(uia, how)(self._btn)
            except (comtypes.COMError, OSError, ValueError) as e:
                log(f"mute button: {how} failed ({type(e).__name__})")
                worked = False
            end = time.monotonic() + (self.PRESS_WAIT if worked else 0.15)
            while time.monotonic() < end:
                state = self._read()
                if state == want:
                    return True
                if state is None:
                    break
                time.sleep(0.005)
            if how == "click" and worked:
                break                              # Zoom heard us twice and said no (host has you muted)
        return self._read() == want

    # ---- one round
    def step(self, uia):
        now = time.monotonic()
        windows = zoom_windows(MAIN_CLASSES + SHARE_CLASSES + MINI_CLASSES)
        buttons_in = [w for w in windows if w[1] not in MINI_CLASSES]
        on_screen = any(seen for _, _, seen in windows)
        changed = windows != self._seen
        self._seen, self._windows = windows, buttons_in

        state = self._read()
        # look again when Zoom's windows change, and every 2 s in case Zoom swapped its toolbar
        due = now - self._looked > (2.0 if state is not None else 0.4 if on_screen else 1.5)
        if buttons_in and (changed or due):
            self._looked = now
            btn, host = self._find_button(uia, buttons_in)
            if btn is not None:
                self._btn, self._host = btn, host
                state = self._read()

        with self.lock:
            want, want_at = self._want, self._want_at
        early = self._pressed_at + self.PRESS_GAP - time.monotonic()
        if want is not None and state is not None and state != want and early > 0:
            with self.lock:                        # clicked again too soon for Zoom: hold on to it,
                self.muted = state                 # then send only where the clicking ended up
            self._stopping.wait(min(early, 0.03))
            return 0.0
        if want is not None:
            ok = state is not None and self._press(uia, want)
            state = self._read()
            with self.lock:
                if not ok:
                    self.refused += 1
                if self._want_at == want_at:       # not clicked again meanwhile
                    self._want = None
                elif state is not None:
                    self.muted = state
                    return 0.0
            if not ok:
                log(f"mute button: Zoom didn't switch to {'muted' if want else 'live'}")

        if state is not None:
            self._alive_at = now = time.monotonic()
            in_meeting = True
        else:
            # Zoom rebuilds its toolbar now and then: hold the last state for a moment
            in_meeting = on_screen
            if now - self._alive_at < (2.5 if on_screen else 0.35):
                in_meeting, state = True, self.muted
        focused = in_meeting and meeting_is_focused()
        with self.lock:
            self.in_meeting, self.muted, self.focused = in_meeting, state, focused
        live = state is not None
        if live != self._was_in:
            self._was_in = live
            log("meeting: button on" if live else "meeting: button off")
        return 0.08 if in_meeting else 0.4


def zoom_meters():
    """Sound level meters for Zoom on every output. Zoom has its own speaker setting,
    so it often isn't playing through the Windows default device."""
    meters = []
    outputs = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(0, 1)    # playback, active
    for i in range(outputs.GetCount()):
        try:
            sessions = outputs.Item(i).Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None) \
                .QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
            for j in range(sessions.GetCount()):
                s = sessions.GetSession(j).QueryInterface(IAudioSessionControl2)
                if _proc_name(s.GetProcessId()) in ZOOM_EXES:
                    meters.append(s.QueryInterface(IAudioMeterInformation))
        except Exception:                        # a device or process that just went away
            continue
    return meters


class SpeakerMonitor(Worker):
    """Who is talking right now.

    Zoom marks the active speaker, but keeps the mark on the last person who talked
    even after they go quiet. So it only counts while Zoom is actually making sound,
    and Zoom's tiles are only read during that time.
    """

    def __init__(self, zoom):
        super().__init__()
        self.zoom = zoom
        self.talking = None        # name of whoever is talking now, or None
        self.level = 0.0           # 0..1, smoothed loudness of Zoom's output
        self._level = 0.0
        self._videos, self._videos_at = [], -1e9
        self._meters, self._meters_at = [], -1e9
        self._last_sound = -1e9

    def reset(self):
        self._videos_at = self._meters_at = -1e9

    def _peak(self):
        """Zoom's current output peak 0..1, or None if we can't read audio."""
        if AudioUtilities is None:
            return None
        now = time.monotonic()
        if now - self._meters_at > 6:            # sessions come and go; refresh now and then
            self._meters_at, self._meters = now, zoom_meters()
        peak = 0.0
        for m in self._meters:
            try:
                peak = max(peak, m.GetPeakValue())
            except Exception:
                self._meters_at = -1e9
        return peak

    def _tiles(self, uia):
        now = time.monotonic()
        if now - self._videos_at > 1.5 or not all(user32.IsWindow(h) for h in self._videos):
            self._videos_at = now
            tops = zoom_windows(MAIN_CLASSES + MINI_CLASSES)
            self._videos = [v for h, _, _ in sorted(tops, key=lambda w: not w[2])
                            for v in child_windows(h, VIDEO_CLASS) if user32.IsWindowVisible(v)]
            self._videos = video_strips() + self._videos
        tiles, seen = [], set()
        for hwnd in self._videos[:4]:
            try:
                labels = uia.labels(hwnd)
            except comtypes.COMError:
                self._videos_at = -1e9
                continue
            for t in map(parse_tile, labels):
                if t and (t.name, t.me) not in seen:
                    seen.add((t.name, t.me))
                    tiles.append(t)
        return tiles

    def step(self, uia):
        with self.zoom.lock:
            live = self.zoom.in_meeting
        if not live:
            self._level = 0.0
            with self.lock:
                self.talking, self.level = None, 0.0
            return 0.5
        peak, now = self._peak(), time.monotonic()
        if peak is None or peak > 0.015:
            self._last_sound = now
        self._level += (min(1.0, (peak or 0.0) * 2.5) - self._level) * 0.5
        who = who_is_talking(self._tiles(uia)) if now - self._last_sound < 0.9 else None
        with self.lock:
            self.talking, self.level = who, (self._level if who else 0.0)
        return 0.2


# ------------------------------------------------------------ config/autostart
def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            c = json.load(f)
            return c if isinstance(c, dict) else {}
    except Exception:
        return {}


def save_config(**kw):
    c = load_config()
    c.update(kw)
    try:
        os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
        with open(CONFIG + ".tmp", "w", encoding="utf-8") as f:
            json.dump(c, f)
        os.replace(CONFIG + ".tmp", CONFIG)
    except Exception:
        log_error("save settings")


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
        n = max(2, math.ceil(dt / 0.008))        # small substeps stay stable on late frames
        h = dt / n
        for _ in range(n):
            self.v += (-self.k * (self.x - self.target) - self.c * self.v) * h
            self.x += self.v * h
        if abs(self.x - self.target) < 2e-3 and abs(self.v) < 2e-2:
            self.x, self.v = self.target, 0.0
        return True

    @property
    def settled(self):
        return self.x == self.target and self.v == 0.0


def _rgb(hexs):
    return tuple(int(hexs[i:i + 2], 16) for i in (1, 3, 5))


def _color_for(muted):
    return _rgb(GREY if muted is None else (RED if muted else GREEN))


def _font(px):
    for name in ("seguisb.ttf", "segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default()


# ------------------------------------------------------------ fast drawing
# Every frame is built at 1x from small cached sprites. A capsule of any width is
# a cached disc cut in half with its middle column stretched between the halves,
# and that works for blurred shadows/glows too, so nothing big is drawn or blurred
# per frame.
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
        big = big.crop((0, 0, max(1, big.width // SS) * SS, max(1, big.height // SS) * SS))
        # vertical centre of the ink, so callers can centre it on a line
        return big.reduce(SS), (pad + (b - t) / 2) / SS
    return _cached(("text", text, round(px, 2), rgb), make)


def _precise_timers(on):
    """1 ms timers so frames land on time. Only while something moves: they cost battery."""
    if on != _precise_timers.on:
        _precise_timers.on = on
        try:
            winmm = ctypes.windll.winmm
            (winmm.timeBeginPeriod if on else winmm.timeEndPeriod)(1)
        except Exception:
            pass


_precise_timers.on = False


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
                        ("dmDisplayFrequency", wt.DWORD), ("rest", ctypes.c_ubyte * 32)]

        class DD(ctypes.Structure):
            _fields_ = [("cb", wt.DWORD), ("DeviceName", wt.WCHAR * 32),
                        ("DeviceString", wt.WCHAR * 128), ("StateFlags", wt.DWORD),
                        ("DeviceID", wt.WCHAR * 128), ("DeviceKey", wt.WCHAR * 128)]
        for i in range(32):
            dd = DD()
            dd.cb = ctypes.sizeof(DD)
            if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
                break
            if not dd.StateFlags & 1:                 # attached to the desktop
                continue
            dm = DEVMODE()
            dm.dmSize = ctypes.sizeof(DEVMODE) - 32
            if user32.EnumDisplaySettingsW(dd.DeviceName, -1, ctypes.byref(dm)):
                if 30 <= dm.dmDisplayFrequency <= 500:
                    best = max(best, dm.dmDisplayFrequency)
    except Exception:
        pass
    return min(MAX_FPS, best)


# ------------------------------------------------------------ speaker bubbles
class Bubble:
    def __init__(self, name, colour):
        self.name = name
        self.colour = colour
        self.slot = Spring(0, 0.46, 0.8)      # 0 = next to the button, 1 = one further out...
        self.appear = Spring(0, 0.44, 0.6)    # 0..1, overshoots a little for a soft pop
        self.ring = Spring(0, 0.26, 1.0)      # green "talking" ring
        self.pulse = Spring(0, 0.16, 0.75)    # follows loudness while talking
        self.expand = Spring(0, 0.38, 0.84)   # 0 = round bubble, 1 = capsule showing the full name
        self.share = Spring(0, 0.6, 1.0)      # their share of the talking so far (thin ring)
        self.talk = 0.0                       # seconds spent talking this meeting
        self.appear.target = 1.0
        self.leaving = False
        self.last_spoke = time.monotonic()
        self.label = name if len(name) <= 24 else name[:23].rstrip() + "\u2026"
        self.extra = 0                        # px the capsule adds when expanded (set on first draw)

    def leave(self):
        self.leaving = True
        self.appear.set(0.32, 1.0)
        self.appear.target = 0.0
        self.ring.target = self.pulse.target = 0.0

    @property
    def gone(self):
        return self.leaving and self.appear.settled


class SpeakerBubbles:
    """A row of initials beside the button. The newest speaker sits next to it;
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
        self._blank = True
        self._dirty = False
        self._strip_x0 = 0
        self._placed = None
        self._last_update = time.monotonic()
        self.win_x = -9000
        self.hovered = None

    def _ensure_styles(self):
        ex = user32.GetWindowLongPtrW(self.hwnd, GWL_EXSTYLE)
        want = (ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
                | WS_EX_TOPMOST | WS_EX_TRANSPARENT)
        if want != ex:
            user32.SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE, want)

    # ---- state
    def clear(self):
        """Meeting over: talk time and colours belong to one meeting."""
        self._talk.clear()
        self._colours.clear()
        for b in self.bubbles:
            if not b.leaving:
                b.leave()

    def update(self, talking, level):
        now = time.monotonic()
        dt = min(0.5, now - self._last_update)
        self._last_update = now
        if talking:                                    # talk time is kept per person, even
            self._talk[talking] = self._talk.get(talking, 0.0) + dt   # after their bubble fades
        live = [b for b in self.bubbles if not b.leaving]
        if talking:
            b = next((b for b in live if b.name == talking), None)
            if b is None:
                b = Bubble(talking, self._pick_colour(talking, live))   # pops in next to the button
                self._measure(b)                       # draws their text sprites up front
                self.bubbles.append(b)
                live.append(b)
                self._dirty = True
            elif b is not live[-1]:
                self.bubbles.remove(b)                 # spoke again: slide back next to the button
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
            if abs(share - b.share.target) > 0.02:
                b.share.target = share
            on = b.name == talking
            b.ring.target = 1.0 if on else 0.0
            pulse = level if on else 0.0
            if not on or abs(pulse - b.pulse.target) > 0.06:
                b.pulse.target = pulse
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
        if not self.bubbles:
            self.hovered = None
            return
        hit = None
        if active and not self._blank:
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
        from the button shift outward by however much the nearer ones have expanded."""
        out = {}
        for b in self.bubbles:
            off = b.slot.x * (self.d + self.g)
            for o in self.bubbles:
                if o is not b and o.extra:
                    off += o.expand.x * o.extra * max(0.0, min(1.0, b.slot.x - o.slot.x))
            width = self.d + max(0.0, b.expand.x) * b.extra
            if self.side == "left":
                x1 = self.cw - self.pad - off
                out[b] = (x1 - width, x1)
            else:
                x0 = self.pad + off
                out[b] = (x0, x0 + width)
        return out

    def step(self, dt):
        """Advance the springs. Returns (anything moving, something moving that needs full frame rate)."""
        moving = fast = False
        for b in self.bubbles:
            for sp in (b.slot, b.appear, b.ring, b.expand):
                fast |= sp.step(dt)
            for sp in (b.pulse, b.share):
                moving |= sp.step(dt)
        return moving or fast, fast

    # ---- geometry
    def place(self, force=False):
        p = self.p
        x, y = p.pill_pos()
        if not force and self._placed == (x, y):
            return
        self._placed = (x, y)
        need = self.pg + MAX_BUBBLES * (self.d + self.g)
        work = p.work_area(x, y)
        if work and x - need < work[0]:
            self.side = "right"
        elif work and x + p.w + need > work[2]:
            self.side = "left"
        if self.side == "left":
            wx = x - self.pg - (self.cw - self.pad)
        else:
            wx = x + p.w + self.pg - self.pad
        self.win_x = int(wx)       # origin of the full row; the window itself is just the drawn strip
        user32.SetWindowPos(self.hwnd, None, self.win_x + self._strip_x0, int(p.wy), 0, 0, SWP_MOVE)

    def _bubble(self, b, sw, sh, sc):
        """One bubble at 1x: coloured capsule, initial at the end nearest the button,
        the name revealed beside it as the capsule widens."""
        s = self.p.s
        near_left = self.side == "right"           # which end touches the button's side
        e = max(0.0, min(1.0, b.expand.x))
        if b.expand.target > 0:
            t = max(0.0, min(1.0, (e - 0.3) / 0.7)) ** 1.3   # text arrives after the capsule opens
        else:
            t = max(0.0, min(1.0, (e - 0.6) / 0.4)) ** 0.8   # and leaves before it closes

        def make():
            body, m = _stadium(sw, sh, fill=b.colour + (255,), outline=(255, 255, 255, 30),
                               ow=round(0.6 * s, 2))
            img = body.copy()
            ini, imid = _text_sprite(initial(b.name), 13.5 * s, (255, 255, 255))
            ini = _scaled(ini, sc)
            icx = m + (sh / 2 if near_left else sw - sh / 2)
            _blit(img, ini, icx - ini.width / 2, m + sh / 2 - imid * sc + 0.4 * s)
            return img, m

        if t <= 0.01:
            return _cached(("bub", b.name, b.colour, sw, sh, round(sc, 2), near_left), make)[0]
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
        q = round(max(0.0, min(1.0, share)) * 120)

        def make():
            k = SS
            size = (diam + 4) * k
            big = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(big)
            box = (2 * k, 2 * k, (diam + 2) * k - 1, (diam + 2) * k - 1)
            w_ = max(1, round(lw * k))
            d.ellipse(box, outline=(28, 28, 30, 150), width=w_)
            if q:
                d.arc(box, -90, -90 + 360 * q / 120, fill=(255, 255, 255, 235), width=w_)
            return big.reduce(k)
        return _cached(("talk", diam, round(lw, 2), q), make)

    def _measure(self, b):
        if not b.extra:
            _text_sprite(initial(b.name), 13.5 * self.p.s, (255, 255, 255))
            txt, _ = _text_sprite(b.label, 12.5 * self.p.s, (255, 255, 255))
            b.extra = min(self.label_max, round(txt.width - 4 + 13 * self.p.s))

    def render(self):
        """Draw the row. Visibility follows the button so they appear/hide together."""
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
        self.place(force=True)
        for b in self.bubbles:
            self._measure(b)
        rects = self._rects()
        grow = 0.75 + 0.25 * vis                                  # rises with the button
        # oldest first, so a bubble sliding back to the button passes over the others;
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

        out.putalpha(out.getchannel("A").point(_lut(vis * ALPHA)))
        self._strip_x0 = bx0
        push_layered(self.hwnd, out, (self.win_x + bx0, p.wy))


# ------------------------------------------------------------------ the button
class Pill:
    def __init__(self, monitor, speakers=None):
        self.mon = monitor
        self.spk = speakers
        self.ui_q = queue.Queue()
        self.root = r = tk.Tk()
        r.title(APP)
        r.report_callback_exception = lambda *_: log_error("ui")
        self.s = max(1.0, r.winfo_fpixels("1i") / 96.0)
        if os.environ.get("MUTEGLOW_SCALE"):            # draw bigger, for sharp demo recordings
            self.s = float(os.environ["MUTEGLOW_SCALE"])
        self.w = self.h = round(SIZE * self.s)
        self.pad = round(PAD * self.s)
        self.cw = self.ch = self.w + 2 * self.pad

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
        self.scale = Spring(0.4, 0.40, 0.62)
        self.opacity = Spring(0, 0.24, 1.0)
        self.xfade = Spring(1, 0.26, 1.0)       # crossfade from the old mic to the new one
        self.pop = Spring(0, 0.34, 0.42)        # mic bounce when mute changes
        self.flash = Spring(0, 0.55, 1.0)       # glow in the new colour when mute changes
        self.shake = Spring(0, 0.16, 0.22)      # "no": Zoom didn't accept the change
        self.springs = (self.scale, self.opacity, self.xfade, self.pop, self.flash, self.shake)
        self.visible = False
        self.hover = self.pressed = False
        self.shown_muted = None                 # state currently drawn
        self.prev_muted = None                  # state we're fading from
        self.hide_in_zoom = bool(load_config().get("hide_in_zoom", False))
        self._refused = 0
        self._was_in = False
        self._tray_state = None
        self._dirty = True
        self._moving = False
        self.fps = refresh_rate()
        self._last_frame = self._last_raise = time.monotonic()
        self._due = self._last_frame
        self._after = None

        self._drag_origin = None
        self._moved = False
        self.tray = None
        self.bubbles = SpeakerBubbles(self) if speakers else None
        for state in (True, False):               # draw sprites now, not on the first frame
            self._icon(state)

    # ---- window plumbing
    def _ensure_styles(self):
        ex = user32.GetWindowLongPtrW(self.hwnd, GWL_EXSTYLE)
        want = ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
        if want != ex:
            user32.SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE, want)

    def _raise(self):
        """Stay above newer topmost windows (Zoom's own bars are topmost too)."""
        for w in (self.hwnd, self.bubbles.hwnd if self.bubbles else None):
            if w:
                user32.SetWindowPos(w, wt.HWND(-1), 0, 0, 0, 0, SWP_RAISE)

    # positions are stored as the BUTTON's top-left; the window adds padding around it
    def _default_pos(self):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        return sw - self.w - round(24 * self.s), sh - self.h - round(72 * self.s)

    def _move_window(self, x, y):
        self.wx, self.wy = int(x), int(y)
        user32.SetWindowPos(self.hwnd, None, self.wx, self.wy, 0, 0, SWP_MOVE)

    def _move_pill(self, x, y):
        self._move_window(x - self.pad, y - self.pad)

    def pill_pos(self):
        return self.wx + self.pad, self.wy + self.pad

    def _clamp(self, x, y):
        """Keep the button fully inside the work area of the monitor nearest to it.

        Checking against the whole virtual screen isn't enough: with monitors of
        different sizes or offsets that box has empty corners no screen shows.
        """
        w = self.work_area(x, y)
        if not w:
            return int(x), int(y)
        return (min(max(int(x), w[0]), w[2] - self.w), min(max(int(y), w[1]), w[3] - self.h))

    def work_area(self, x, y):
        """(left, top, right, bottom) of the work area of the monitor nearest the button."""
        r = wt.RECT(int(x), int(y), int(x) + self.w, int(y) + self.h)
        hmon = user32.MonitorFromRect(ctypes.byref(r), 2)   # MONITOR_DEFAULTTONEAREST
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not hmon or not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        w = mi.rcWork
        return w.left, w.top, w.right, w.bottom

    def _place_initial(self):
        c = load_config()
        try:
            x, y = int(c["x"]), int(c["y"])
            if c.get("shape") != "round":        # saved by a version whose button was wider
                x += (round(110 * self.s) - self.w) // 2
        except (KeyError, TypeError, ValueError):
            x, y = self._default_pos()
        x, y = self._clamp(x, y)
        self._move_pill(x, y)
        if "x" in c:
            save_config(x=x, y=y, shape="round")
        self._last_display_check = time.monotonic()

    def reset_position(self):
        x, y = self._default_pos()
        self._move_pill(x, y)
        save_config(x=x, y=y, shape="round")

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
        if abs(dx) + abs(dy) > 5 * self.s:
            self._moved = True
        if self._moved:
            self._move_window(wx + dx, wy + dy)
            if self.bubbles:
                self.bubbles.place()

    def _release(self, _e):
        was_down, self._drag_origin = self._drag_origin, None
        self.pressed = False
        if self._moved:
            x, y = self._clamp(*self.pill_pos())
            self._move_pill(x, y)              # snap back on screen if dropped off the edge
            save_config(x=x, y=y, shape="round")
        elif was_down and self.visible:
            muted = self.mon.snapshot()[1]
            if muted is not None:
                self.mon.request(not muted)       # shown right away, then checked against Zoom
        self._moved = False
        self._retarget()

    def _retarget(self):
        if self.visible:
            self.opacity.target = 1.0
            self.scale.target = 0.9 if self.pressed else (1.07 if self.hover else 1.0)
        else:
            self.opacity.target, self.scale.target = 0.0, 0.4
        self._kick()

    # ---- rendering
    def _icon(self, muted):
        """The mic at 1x (drawn at SS), centred in its sprite."""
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

    def _render(self):
        size = self.cw
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        if self.opacity.x <= 0.004:
            return out
        s, mid = self.s, size / 2
        sc = max(0.05, self.scale.x)
        d = max(2, round(self.w * sc))
        x0 = y0 = (size - d) // 2

        # soft drop shadow
        shd, mg = _stadium(d - 2, d - 2, fill=(0, 0, 0, 95), blur=round(5 * s, 1))
        _blit(out, shd, x0 + 1 - mg, y0 + 1 + round(3 * s) - mg)

        # mute just changed: a soft glow in the new colour blooms out and fades
        fl = max(0.0, min(1.0, self.flash.x))
        if fl > 0.01 and self.shown_muted is not None:
            sp = round((1 - fl) * 5 * s + 1.5 * s)
            glow, mg = _stadium(d + 2 * sp, d + 2 * sp, fill=_color_for(self.shown_muted) + (170,),
                                blur=round(4 * s, 1))
            _blit(out, _fade(glow, fl), x0 - sp - mg, y0 - sp - mg)

        # body: flat dark disc + faint hairline
        body, bm = _stadium(d, d, fill=BODY + (255,), outline=(255, 255, 255, 22), ow=round(0.6 * s, 2))
        _blit(out, body, x0 - bm, y0 - bm)

        # just the mic: the old state fades out while the new one pops in
        t = max(0.0, min(1.0, self.xfade.x))
        cx = mid + self.shake.x * s
        if t < 1 and self.prev_muted is not None:
            old = _scaled(self._icon(self.prev_muted), sc)
            _blit(out, _fade(old, max(0.0, 1 - 1.8 * t)), cx - old.width / 2, mid - old.height / 2)
        if self.shown_muted is not None:
            new = _scaled(self._icon(self.shown_muted), sc * (0.86 + 0.14 * t) * (1 + 0.2 * self.pop.x))
            _blit(out, _fade(new, t ** 0.7), cx - new.width / 2, mid - new.height / 2)

        out.putalpha(out.getchannel("A").point(_lut(max(0.0, min(1.0, self.opacity.x)) * ALPHA)))
        return out

    # ---- main loop
    def _kick(self):
        """Something happened: draw the next frame now instead of at the next look."""
        if self._after and not self._moving:
            self.root.after_cancel(self._after)
            self._after = self.root.after(1, self._tick)

    def _tick(self):
        self._after = None
        delay = 100
        try:
            delay = self._frame()
        except Exception:                          # one bad frame must never stop the loop
            log_error("frame")
        self._after = self.root.after(delay, self._tick)

    def _frame(self):
        """Update and draw one frame. Returns ms until the next."""
        while not self.ui_q.empty():
            try:
                self.ui_q.get_nowait()()
            except Exception:
                log_error("menu")

        now = time.monotonic()
        # Monitors can be unplugged or rearranged while we run: every 2s make
        # sure the button is still on a real screen.
        if self._drag_origin is None and now - self._last_display_check > 2:
            self._last_display_check = now
            at = self.pill_pos()
            fixed = self._clamp(*at)
            if fixed != at:
                self._move_pill(*fixed)
                save_config(x=fixed[0], y=fixed[1], shape="round")

        in_meeting, muted, focused, refused = self.mon.snapshot()
        want = in_meeting and muted is not None and not (self.hide_in_zoom and focused)
        want = want or (self.visible and self._moved)          # don't vanish while being dragged

        if want != self.visible:
            self.visible = want
            if want:                                   # spring out of a dot
                self.scale.x, self.scale.v = 0.4, 0.0
                self.prev_muted = None
                self.shown_muted = muted
                self.xfade.x = self.xfade.target = 1.0
                self.xfade.v = 0.0
                self._raise()
            else:
                self.hover = self.pressed = False
                self._drag_origin = None
            self._retarget()

        if muted is not None and muted != self.shown_muted:
            self.prev_muted, self.shown_muted = self.shown_muted, muted
            if self.visible:
                self.xfade.x, self.xfade.target, self.xfade.v = 0.0, 1.0, 0.0
                self.scale.v -= 1.1                        # small squish + bounce on change
                self.pop.x, self.pop.v = 0.0, 9.0          # mic pops and settles
                self.flash.x, self.flash.v = 1.0, 0.0      # quick glow in the new colour
        if refused != self._refused:
            self._refused = refused
            self.shake.v = 90.0                            # shakes its head
        self._update_tray(in_meeting, muted)

        # step by the real time since the last frame, so animations keep their speed
        # even if a frame runs late
        dt = min(0.05, max(0.001, now - self._last_frame)) if self._moving else 1.0 / self.fps
        self._last_frame = now
        moving = any([sp.step(dt) for sp in self.springs])
        if moving or self._dirty:
            self._dirty = False
            self._ensure_styles()
            push_layered(self.hwnd, self._render())

        fast = moving
        if self.bubbles:
            row = self.bubbles
            with self.spk.lock:
                talking, level = self.spk.talking, self.spk.level
            if self._was_in and not in_meeting:
                row.clear()
            row.hover(self.visible and self._drag_origin is None)
            row.update(talking if in_meeting else None, level)
            row_moving, row_fast = row.step(dt)
            if row_moving or moving or row._dirty:
                row.render()
            elif self.visible and not row._blank:
                row.place()
            moving, fast = moving or row_moving, fast or row_fast
        self._was_in = in_meeting

        if self.visible and now - self._last_raise > 1.0:
            self._last_raise = now
            self._raise()

        self._moving = moving
        _precise_timers(moving)
        if not moving:
            self._due = time.monotonic()
            return IDLE_MS if self.visible else 60
        # one frame per screen refresh, timed against a fixed schedule so frames don't
        # drift late. A voice pulsing doesn't need more than 30 a second.
        frame = 1.0 / (self.fps if fast else 30)
        t = time.monotonic()
        self._due = max(self._due + frame, t + 0.001)
        if self._due - t > 2 * frame:
            self._due = t + frame
        return max(1, int((self._due - t) * 1000))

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
        state = (in_meeting, muted)
        if not self.tray or state == self._tray_state:
            return
        self._tray_state = state
        try:
            self.tray.icon = self._tray_image(_color_for(muted))
            self.tray.title = f"{APP} \u2014 " + (
                "No meeting" if not in_meeting else
                "Muted" if muted else "Live" if muted is False else "In a meeting, audio not connected")
        except Exception:
            log_error("tray")

    def _toggle_autostart(self, *_):
        on = not load_config().get("autostart", True)
        save_config(autostart=on)
        set_autostart(on)

    def _toggle_hide(self):
        self.hide_in_zoom = not self.hide_in_zoom
        save_config(hide_in_zoom=self.hide_in_zoom)

    def _start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Hide while Zoom is in front", lambda: self.ui_q.put(self._toggle_hide),
                             checked=lambda _: self.hide_in_zoom),
            pystray.MenuItem("Reset position", lambda: self.ui_q.put(self.reset_position)),
            pystray.MenuItem("Start with Windows", self._toggle_autostart,
                             checked=lambda _: load_config().get("autostart", True)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda: self.ui_q.put(self.quit)),
        )
        self.tray = pystray.Icon(APP, self._tray_image(_rgb(GREY)), f"{APP} \u2014 No meeting", menu)
        self.tray.run_detached()

    def quit(self):
        self.mon.stop()
        if self.spk:
            self.spk.stop()
        if self.tray:
            self.tray.stop()
        _precise_timers(False)
        self.root.destroy()

    def run(self):
        if not TESTING:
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
    name = "Local\\MuteGlowSingleInstance" + ("Test" if TESTING else "")
    _single_instance.handle = kernel32.CreateMutexW(None, False, name)
    return ctypes.get_last_error() != 183         # ERROR_ALREADY_EXISTS


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    if FROZEN and not TESTING and _self_install():
        sys.exit(0)
    if not _single_instance():
        sys.exit(0)
    if load_config().get("autostart", True) and not TESTING:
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
    spk = SpeakerMonitor(mon)
    spk.start()
    for attempt in range(6):
        try:
            Pill(mon, spk).run()
            return                             # normal quit from the tray
        except Exception:
            import traceback
            log(f"button failed (attempt {attempt + 1}):\n" + traceback.format_exc())
            time.sleep(10)


if __name__ == "__main__":
    main()
