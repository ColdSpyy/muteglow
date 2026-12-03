"""MuteGlow - floating Zoom mute-status pill for Windows.

Shows a small always-on-top pill (red MUTED / green LIVE) while a Zoom
meeting is running and Zoom is NOT the focused window. Click the pill to
toggle mute, drag it to move it. Tray icon offers Reset position / Quit.

Requires: pip install pystray Pillow uiautomation
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import sys
import threading
import time
import tkinter as tk

import pystray
import uiautomation as auto
from PIL import Image, ImageDraw

APP = "MuteGlow"
RED, GREEN, GREY = "#E53935", "#43A047", "#757575"
W, H = 110, 36            # logical size (scaled for DPI)
ALPHA = 0.90
POLL_S = 0.3              # mute-state polling interval
KEY = "#FF00FE"           # colour-key for transparent corners
CONFIG = os.path.join(os.environ.get("APPDATA", "."), APP, "config.json")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# Zoom window classes that mean "a meeting is live"
MEETING_CLASSES = {
    "ConfMultiTabContentWndClass",   # Zoom Workplace 6.x meeting window
    "ZPContentViewWndClass",         # classic Zoom meeting window
    "ZPToolBarParentWndClass",       # floating toolbar while screen-sharing
}
# "Unmute, currently muted, Alt+A ..."  /  "Mute, currently unmuted, ..."
# also older builds: "Unmute my audio" / "Mute my audio"
MUTE_RE = re.compile(r"^\s*(un)?mute\b(,| my audio| audio|$)", re.I)


# --------------------------------------------------------------- Win32 helpers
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
    found = []
    pid_cache = {}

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
        btn = self._btn
        if btn is not None:
            try:
                btn.GetInvokePattern().Invoke()   # no focus change needed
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
                            time.sleep(0.12)
                    muted = self._read_state(hwnds) if in_meeting else None
                    if not in_meeting:
                        self._btn = None
                    focused = zoom_is_foreground()
                    with self.lock:
                        self.in_meeting, self.muted, self.zoom_focused = in_meeting, muted, focused
                except Exception:
                    self._btn = None
                self._toggle_req.wait(POLL_S)


# ------------------------------------------------------------------ the pill
class Pill:
    def __init__(self, monitor):
        self.mon = monitor
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP)
        self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self.w, self.h = int(W * self.scale), int(H * self.scale)

        r = self.root
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        r.attributes("-alpha", ALPHA)
        r.attributes("-transparentcolor", KEY)
        r.configure(bg=KEY)
        r.geometry(f"{self.w}x{self.h}")

        self.cv = tk.Canvas(r, width=self.w, height=self.h, bg=KEY,
                            highlightthickness=0, bd=0, cursor="hand2")
        self.cv.pack()
        self.cv.bind("<ButtonPress-1>", self._press)
        self.cv.bind("<B1-Motion>", self._drag)
        self.cv.bind("<ButtonRelease-1>", self._release)

        self._drag_origin = None
        self._moved = False
        self._shown = False
        self._state = object()     # force first draw
        self._place_initial()
        self.tray = None

    # ---- geometry / persistence
    def _default_pos(self):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        m = int(24 * self.scale)
        return sw - self.w - m, sh - self.h - m - int(48 * self.scale)

    def _place_initial(self):
        x, y = self._default_pos()
        try:
            with open(CONFIG) as f:
                c = json.load(f)
            x, y = int(c["x"]), int(c["y"])
            # keep it on the (virtual) screen
            vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
            vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
            if not (vx <= x <= vx + vw - 20 and vy <= y <= vy + vh - 20):
                x, y = self._default_pos()
        except Exception:
            pass
        self.root.geometry(f"+{x}+{y}")

    def _save_pos(self):
        try:
            os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
            with open(CONFIG, "w") as f:
                json.dump({"x": self.root.winfo_x(), "y": self.root.winfo_y()}, f)
        except Exception:
            pass

    def reset_position(self):
        x, y = self._default_pos()
        self.root.geometry(f"+{x}+{y}")
        self._save_pos()

    # ---- mouse: drag vs click
    def _press(self, e):
        self._drag_origin = (e.x_root, e.y_root, self.root.winfo_x(), self.root.winfo_y())
        self._moved = False

    def _drag(self, e):
        if not self._drag_origin:
            return
        sx, sy, wx, wy = self._drag_origin
        dx, dy = e.x_root - sx, e.y_root - sy
        if abs(dx) + abs(dy) > 4:
            self._moved = True
        if self._moved:
            self.root.geometry(f"+{wx + dx}+{wy + dy}")

    def _release(self, _e):
        if self._moved:
            self._save_pos()
        else:
            self.mon.request_toggle()
            # optimistic flip so the click feels instant
            with self.mon.lock:
                if self.mon.muted is not None:
                    self.mon.muted = not self.mon.muted
        self._drag_origin = None

    # ---- drawing
    def _draw(self, muted):
        cv, s = self.cv, self.scale
        cv.delete("all")
        w, h = self.w, self.h
        color = GREY if muted is None else (RED if muted else GREEN)
        r = h // 2
        # pill body
        cv.create_oval(0, 0, h, h, fill=color, outline=color)
        cv.create_oval(w - h - 1, 0, w - 1, h, fill=color, outline=color)
        cv.create_rectangle(r, 0, w - r, h, fill=color, outline=color)
        # mic icon
        cx, cy = int(24 * s), h // 2
        lw = max(2, int(2 * s))
        cv.create_rectangle(cx - 4 * s, cy - 10 * s, cx + 4 * s, cy + 3 * s,
                            fill="white", outline="white")
        cv.create_oval(cx - 4 * s, cy - 13 * s, cx + 4 * s, cy - 6 * s, fill="white", outline="white")
        cv.create_oval(cx - 4 * s, cy - 1 * s, cx + 4 * s, cy + 6 * s, fill="white", outline="white")
        cv.create_arc(cx - 8 * s, cy - 8 * s, cx + 8 * s, cy + 8 * s, start=200, extent=140,
                      style="arc", outline="white", width=lw)
        cv.create_line(cx, cy + 8 * s, cx, cy + 12 * s, fill="white", width=lw)
        cv.create_line(cx - 5 * s, cy + 12 * s, cx + 5 * s, cy + 12 * s, fill="white", width=lw)
        if muted:
            # slash with a colour "gap" so it reads clearly over the mic
            cv.create_line(cx - 10 * s, cy - 12 * s, cx + 10 * s, cy + 12 * s,
                           fill=color, width=lw + int(3 * s))
            cv.create_line(cx - 10 * s, cy - 12 * s, cx + 10 * s, cy + 12 * s,
                           fill="white", width=lw)
        label = "…" if muted is None else ("MUTED" if muted else "LIVE")
        cv.create_text(int(68 * s), cy, text=label, fill="white",
                       font=("Segoe UI", 12, "bold"))

    # ---- state loop
    def _tick(self):
        with self.mon.lock:
            in_meeting, muted, focused = self.mon.in_meeting, self.mon.muted, self.mon.zoom_focused
        dragging = self._drag_origin is not None
        want_shown = in_meeting and (not focused or dragging)
        if muted != self._state:
            self._state = muted
            self._draw(muted)
            self._update_tray(in_meeting, muted)
        if want_shown and not self._shown:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
            self._shown = True
        elif not want_shown and self._shown:
            self.root.withdraw()
            self._shown = False
        elif self._shown:
            self.root.attributes("-topmost", True)   # stay above new topmost windows
        self.root.after(150, self._tick)

    # ---- tray
    def _tray_image(self, color):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((2, 2, 62, 62), fill=color)
        d.rounded_rectangle((24, 12, 40, 38), radius=8, fill="white")
        d.arc((16, 20, 48, 46), start=0, end=180, fill="white", width=4)
        d.line((32, 46, 32, 54), fill="white", width=4)
        return img

    def _update_tray(self, in_meeting, muted):
        if not self.tray:
            return
        color = GREY if muted is None else (RED if muted else GREEN)
        self.tray.icon = self._tray_image(color)
        status = "No meeting" if not in_meeting else ("Muted" if muted else "Live" if muted is False else "Meeting (state unknown)")
        self.tray.title = f"{APP} — {status}"

    def _start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Reset position", lambda: self.root.after(0, self.reset_position)),
            pystray.MenuItem("Quit", lambda: self.root.after(0, self.quit)),
        )
        self.tray = pystray.Icon(APP, self._tray_image(GREY), f"{APP} — No meeting", menu)
        self.tray.run_detached()

    def quit(self):
        self.mon.stop()
        if self.tray:
            self.tray.stop()
        self.root.destroy()

    def run(self):
        self._start_tray()
        self._draw(None)
        self._tick()
        self.root.mainloop()


def _single_instance():
    kernel32.CreateMutexW(None, False, "Local\\MuteGlowSingleInstance")
    return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    if not _single_instance():
        sys.exit(0)
    mon = ZoomMonitor()
    mon.start()
    Pill(mon).run()


if __name__ == "__main__":
    main()
