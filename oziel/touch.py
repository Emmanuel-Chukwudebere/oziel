"""Touch — see and use what's on screen, through Windows UI Automation.

Apps and web pages (Chrome, Edge, Firefox expose their pages too) publish
their buttons, links and fields to UI Automation with names. That lets
Oziel click "Send" or type into "Search" by name, press a control without
moving the mouse, and read a field back to check what it typed. No
screenshots, no model watching the screen — built into Windows.

Keystrokes are the one thing that can land in the wrong place, because
Windows sends them wherever focus is. So typing is only ever aimed at a
named window, goes in small atomic batches, and each batch is sent only
if that window still has focus — if the owner clicks elsewhere mid-type,
Oziel stops instead of typing into it.
"""
import difflib
import re
import time

import comtypes.client as cc
import win32api
import win32con
import win32gui

cc.GetModule("UIAutomationCore.dll")
from comtypes.gen import UIAutomationClient as U  # noqa: E402

from oziel import keys  # noqa: E402

CLICKABLE = {50000: "button", 50005: "link", 50011: "menu item", 50019: "tab",
             50007: "list item", 50002: "checkbox", 50013: "radio button",
             50003: "combo box", 50031: "split button", 50024: "tree item"}
FIELDS = {50004: "field", 50003: "combo box", 50030: "document"}
_INVOKE, _VALUE, _TEXT, _TOGGLE, _SELECT, _EXPAND = 10000, 10002, 10014, 10015, 10010, 10005


def uia():
    """One client per call: tool calls arrive on worker threads (COM must be
    initialised on the calling thread — see hands._com)."""
    return cc.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)


def _clean(name: str) -> str:
    # icon fonts put private-use glyphs in names; they mean nothing spoken
    return " ".join(re.sub("[-]", " ", name or "").split())


def root(hwnd: int) -> int:
    return win32gui.GetAncestor(hwnd, 2)  # GA_ROOT


def controls(u, hwnd: int, kinds: dict) -> list[tuple]:
    """(element, kind, name) for on-screen, enabled controls of those kinds."""
    el = u.ElementFromHandle(hwnd)
    cond = None
    for ct in kinds:
        c = u.CreatePropertyCondition(U.UIA_ControlTypePropertyId, ct)
        cond = c if cond is None else u.CreateOrCondition(cond, c)
    arr = el.FindAll(U.TreeScope_Descendants, cond)
    out, seen = [], set()
    for i in range(arr.Length):
        e = arr.GetElement(i)
        try:
            if e.CurrentIsOffscreen or not e.CurrentIsEnabled:
                continue
            name = _clean(e.CurrentName) or _clean(e.CurrentHelpText)
            kind = kinds[e.CurrentControlType]
        except Exception:
            continue
        key = (kind, name.lower())
        if name and key in seen and kind not in FIELDS.values():
            continue
        seen.add(key)
        out.append((e, kind, name))
    return out


def find(u, hwnd: int, target: str, kinds: dict):
    """Best control by spoken name: exact, then starts-with, then contains,
    then close spelling. Returns (element, kind, name) or None."""
    items = controls(u, hwnd, kinds)
    q = " ".join((target or "").lower().split())
    if not q:
        return None
    named = [(it, it[2].lower()) for it in items if it[2]]
    for test in (lambda n: n == q, lambda n: n.startswith(q), lambda n: q in n):
        hits = [it for it, n in named if test(n)]
        if hits:
            return min(hits, key=lambda it: len(it[2]))
    close = difflib.get_close_matches(q, [n for _it, n in named], n=1, cutoff=0.7)
    if close:
        return next(it for it, n in named if n == close[0])
    return None


def value(e) -> str | None:
    """The text a field or document holds, if it will say. Documents read
    their text first — a browser page's "value" is only its URL."""
    def as_value():
        p = e.GetCurrentPattern(_VALUE)
        return p.QueryInterface(U.IUIAutomationValuePattern).CurrentValue if p else None

    def as_text():
        p = e.GetCurrentPattern(_TEXT)
        return (p.QueryInterface(U.IUIAutomationTextPattern)
                .DocumentRange.GetText(20000) if p else None)
    try:
        doc = e.CurrentControlType == 50030
    except Exception:
        return None
    for read in ((as_text, as_value) if doc else (as_value, as_text)):
        try:
            got = read()
            if got is not None:
                return got
        except Exception:
            continue
    return None


def select_text(e, find: str) -> bool:
    """Select the last occurrence of find inside a field or document, so the
    next keystrokes replace just that — how a person fixes a typo."""
    try:
        p = e.GetCurrentPattern(_TEXT)
        if not p:
            return False
        doc = p.QueryInterface(U.IUIAutomationTextPattern).DocumentRange
        r = doc.FindText(find, True, False)   # backward: the latest one
        if not r:
            return False
        r.Select()
        return True
    except Exception:
        return False


def set_value(e, text: str) -> bool:
    """Replace a simple field's whole value directly (no keystrokes)."""
    try:
        p = e.GetCurrentPattern(_VALUE)
        if not p:
            return False
        vp = p.QueryInterface(U.IUIAutomationValuePattern)
        if vp.CurrentIsReadOnly:
            return False
        vp.SetValue(text)
        return True
    except Exception:
        return False


def focused(u):
    try:
        return u.GetFocusedElement()
    except Exception:
        return None


def press(e, hwnd: int) -> str:
    """Use a control the way its app intends: invoke, toggle, select or
    expand; only fall back to a real mouse click when it offers none."""
    for pid, iface, act in ((_INVOKE, U.IUIAutomationInvokePattern, "Invoke"),
                            (_TOGGLE, U.IUIAutomationTogglePattern, "Toggle"),
                            (_SELECT, U.IUIAutomationSelectionItemPattern, "Select"),
                            (_EXPAND, U.IUIAutomationExpandCollapsePattern, "Expand")):
        try:
            p = e.GetCurrentPattern(pid)
            if p:
                getattr(p.QueryInterface(iface), act)()
                return act.lower()
        except Exception:
            continue
    r = e.CurrentBoundingRectangle
    x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    if r.right <= r.left or not keys.focus(hwnd):
        raise OSError("that control can't be pressed and isn't clickable on screen")
    before = win32api.GetCursorPos()
    win32api.SetCursorPos((x, y))
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0)
    time.sleep(0.05)
    win32api.SetCursorPos(before)
    return "click"


def type_into(hwnd: int, text: str) -> int:
    """Type text into hwnd, only while it keeps focus. Returns chars sent."""
    sent = 0
    for i in range(0, len(text), 60):
        if root(win32gui.GetForegroundWindow()) != hwnd:
            break
        chunk = text[i:i + 60]
        keys.send_text(chunk)
        sent += len(chunk)
        time.sleep(0.03)  # let the app drain its queue between batches
    return sent


def keys_into(hwnd: int, *vks: int) -> bool:
    if root(win32gui.GetForegroundWindow()) != hwnd:
        return False
    keys.tap(*vks)
    return True
