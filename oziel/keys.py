"""Synthetic keyboard & mouse input, DPI awareness, and focus helpers.

Windows delivers keystrokes to whatever window has focus at that instant.
Callers aim text with touch.type_into, which checks focus between batches;
this module handles low-level keyboard, mouse, DPI scaling, and DIB image
clipboard copy.
"""
import ctypes
import ctypes.wintypes as wt
import io
import time

import win32api
import win32clipboard
import win32con
import win32gui

_user32 = ctypes.windll.user32
_EXT, _UP, _UNICODE = 0x0001, 0x0002, 0x0004
_dpi_ready = False

VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "windows": 0x5B, "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B,
    "esc": 0x1B, "space": 0x20, "backspace": 0x08, "delete": 0x2E, "home": 0x24,
    "end": 0x23, "page up": 0x21, "page down": 0x22, "left": 0x25, "up": 0x26,
    "right": 0x27, "down": 0x28, "print screen": 0x2C,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}


def enable_dpi_awareness() -> bool:
    """Opt into Per-Monitor DPI Awareness v2 so UIA bounding rects, mss
    captures, and SetCursorPos all share exact physical screen pixels on
    125% / 150% / 200% Windows display scaling."""
    global _dpi_ready
    if _dpi_ready:
        return True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
        if _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            _dpi_ready = True
            return True
    except Exception:
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            _dpi_ready = True
            return True
    except Exception:
        pass
    try:
        if _user32.SetProcessDPIAware():
            _dpi_ready = True
            return True
    except Exception:
        pass
    return False


def tap(*vks: int, times: int = 1):
    """Press a key or chord (ctrl, s): down in order, up in reverse."""
    for _ in range(times):
        for vk in vks:
            _user32.keybd_event(vk, 0, _EXT, 0)
        for vk in reversed(vks):
            _user32.keybd_event(vk, 0, _EXT | _UP, 0)
        if times > 1:
            time.sleep(0.004)


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


def send_text(text: str):
    """Text as one SendInput batch, layout-independent (KEYEVENTF_UNICODE).
    One batch can't interleave with the owner's own typing — character by
    character, the new Notepad garbled "hello from Oziel" into "hello lllll"."""
    events = []
    for ch in text.replace("\r\n", "\n"):
        if ch == "\n":
            events += [(0x0D, 0, 0), (0x0D, 0, _UP)]
            continue
        data = ch.encode("utf-16-le")   # emoji are two code units
        for i in range(0, len(data), 2):
            code = int.from_bytes(data[i:i + 2], "little")
            events += [(0, code, _UNICODE), (0, code, _UNICODE | _UP)]
    seq = (_INPUT * len(events))()
    for i, (vk, scan, flags) in enumerate(events):
        seq[i].type = 1
        seq[i].ki = _KEYBDINPUT(vk, scan, flags, 0, 0)
    _user32.SendInput(len(events), seq, ctypes.sizeof(_INPUT))


def move_to(x: int, y: int) -> None:
    enable_dpi_awareness()
    win32api.SetCursorPos((int(x), int(y)))


def click_at(x: int, y: int, button: str = "left", restore_cursor: bool = False) -> None:
    """Click physical screen coordinates (left | right | middle | double)."""
    enable_dpi_awareness()
    btn = (button or "left").lower()
    if btn not in ("left", "right", "middle", "double"):
        raise ValueError(f"unknown mouse button {button!r}")
    before = win32api.GetCursorPos() if restore_cursor else None
    win32api.SetCursorPos((int(x), int(y)))
    time.sleep(0.03)
    if btn == "right":
        down, up = win32con.MOUSEEVENTF_RIGHTDOWN, win32con.MOUSEEVENTF_RIGHTUP
        clicks = 1
    elif btn == "middle":
        down, up = win32con.MOUSEEVENTF_MIDDLEDOWN, win32con.MOUSEEVENTF_MIDDLEUP
        clicks = 1
    else:
        down, up = win32con.MOUSEEVENTF_LEFTDOWN, win32con.MOUSEEVENTF_LEFTUP
        clicks = 2 if btn == "double" else 1
    for i in range(clicks):
        win32api.mouse_event(down, 0, 0)
        win32api.mouse_event(up, 0, 0)
        if i + 1 < clicks:
            time.sleep(0.05)
    if before is not None:
        time.sleep(0.05)
        win32api.SetCursorPos(before)


def scroll_at(x: int, y: int, direction: str = "down", amount: int = 5) -> None:
    """Scroll mouse wheel vertically or horizontally at physical (x, y)."""
    enable_dpi_awareness()
    d = (direction or "down").lower()
    if d not in ("up", "down", "left", "right"):
        raise ValueError(f"unknown scroll direction {direction!r}")
    ticks = max(1, min(30, int(amount)))
    win32api.SetCursorPos((int(x), int(y)))
    time.sleep(0.02)
    wheel = 120 * ticks
    if d in ("up", "down"):
        delta = wheel if d == "up" else -wheel
        win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, delta, 0)
    else:
        delta = wheel if d == "right" else -wheel
        win32api.mouse_event(win32con.MOUSEEVENTF_HWHEEL, 0, 0, delta, 0)


def copy_image_dib(pil_img) -> None:
    """Place a PIL Image onto the Windows clipboard as CF_DIB so the user
    (or Oziel via Ctrl+V) can paste screenshots directly into any chat app."""
    buf = io.BytesIO()
    pil_img.convert("RGB").save(buf, "BMP")
    dib = buf.getvalue()[14:]  # strip 14-byte BMP file header
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_DIB, dib)
    finally:
        win32clipboard.CloseClipboard()


def focus(hwnd: int, tries: int = 4) -> bool:
    """Bring hwnd to the front and report whether it really got there."""
    if win32gui.GetAncestor(win32gui.GetForegroundWindow(), 2) == hwnd:
        return True  # already there — a stray Alt would open its menu
    for _ in range(tries):
        # Windows only lets the foreground app hand focus away; a tapped Alt
        # counts as user input and lifts that lock
        tap(0x12)
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        time.sleep(0.15)
        if win32gui.GetAncestor(win32gui.GetForegroundWindow(), 2) == hwnd:
            return True
    return False
