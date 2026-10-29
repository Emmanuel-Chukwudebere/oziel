"""Synthetic keyboard input, and getting focus to where it should land.

Windows delivers keystrokes to whatever window has focus at that instant.
Callers aim text with touch.type_into, which checks focus between batches;
this module only knows how to press keys.
"""
import ctypes
import ctypes.wintypes as wt
import time

import win32gui

_user32 = ctypes.windll.user32
_EXT, _UP, _UNICODE = 0x0001, 0x0002, 0x0004

VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "windows": 0x5B, "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B,
    "esc": 0x1B, "space": 0x20, "backspace": 0x08, "delete": 0x2E, "home": 0x24,
    "end": 0x23, "page up": 0x21, "page down": 0x22, "left": 0x25, "up": 0x26,
    "right": 0x27, "down": 0x28, "print screen": 0x2C,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}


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
