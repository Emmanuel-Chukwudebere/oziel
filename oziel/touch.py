"""Touch — see and use what's on screen, through Windows UI Automation.

Apps and web pages (Chrome, Edge, Firefox expose their pages too) publish
their buttons, links and fields to UI Automation with names. That lets
Oziel click "Send" or type into "Search" by name, press a control without
moving the mouse, and read a field back to check what it typed.

Upgrades:
- Lazy-loaded UIAutomationCore.dll COM wrapper (near-instant imports).
- Broadened control discovery (includes Custom/Group/Text/Image/DataItem/Pane
  when named/actionable) + LegacyIAccessiblePattern fallback for Electron &
  custom-drawn apps.
- ScrollItemPattern attempt when an element is offscreen or clipped.
- DPI-aware coordinate fallback clicks (left | right | double).
"""
import difflib
import re
import threading
import time

import comtypes.client as cc
import win32gui

from oziel import keys

_uia_lock = threading.Lock()
_U = None


def _ui_mod():
    """Lazy-load UIAutomationCore.dll COM wrapper on first use so importing
    oziel.touch / oziel.hands stays near-instant instead of stalling ~18s."""
    global _U
    if _U is None:
        with _uia_lock:
            if _U is None:
                cc.GetModule("UIAutomationCore.dll")
                from comtypes.gen import UIAutomationClient as U
                _U = U
    return _U


def __getattr__(name: str):
    if name == "U":
        return _ui_mod()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


CLICKABLE = {
    50000: "button", 50005: "link", 50011: "menu item", 50019: "tab",
    50007: "list item", 50002: "checkbox", 50013: "radio button",
    50003: "combo box", 50031: "split button", 50024: "tree item",
    50029: "data item", 50006: "image",
}
# Broader sweep used when strict CLICKABLE misses Electron/canvas/custom widgets
BROAD_CLICKABLE = {
    **CLICKABLE,
    50020: "text", 50025: "custom", 50026: "group", 50033: "pane",
}
FIELDS = {50004: "field", 50003: "combo box", 50030: "document"}
_INVOKE, _VALUE, _TEXT, _TOGGLE, _SELECT, _EXPAND = 10000, 10002, 10014, 10015, 10010, 10005
_SCROLL_ITEM = 10017
_LEGACY = 10018


def uia():
    """One client per call: tool calls arrive on worker threads (COM must be
    initialised on the calling thread — see hands._com)."""
    U = _ui_mod()
    return cc.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)


def _clean(name: str) -> str:
    # icon fonts put private-use glyphs in names; they mean nothing spoken
    return " ".join(re.sub("[\ue000-\uf8ff]", " ", name or "").split())


def root(hwnd: int) -> int:
    return win32gui.GetAncestor(hwnd, 2)  # GA_ROOT


def _element_name(e) -> str:
    U = _ui_mod()
    for attr in ("CurrentName", "CurrentHelpText"):
        try:
            raw = _clean(getattr(e, attr))
            if raw:
                return raw
        except Exception:
            continue
    try:
        lp = e.GetCurrentPattern(_LEGACY)
        if lp:
            leg = lp.QueryInterface(U.IUIAutomationLegacyIAccessiblePattern)
            raw = _clean(leg.CurrentName) or _clean(leg.CurrentDescription)
            if raw:
                return raw
    except Exception:
        pass
    return ""


def _rect_tuple(e) -> tuple[int, int, int, int] | None:
    try:
        r = e.CurrentBoundingRectangle
        if r.right > r.left and r.bottom > r.top:
            return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        pass
    return None


def controls(u, hwnd: int, kinds: dict, include_offscreen: bool = False) -> list[tuple]:
    """(element, kind, name) for enabled controls of those kinds."""
    U = _ui_mod()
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
            if not e.CurrentIsEnabled:
                continue
            if not include_offscreen and e.CurrentIsOffscreen:
                continue
            name = _element_name(e)
            kind = kinds[e.CurrentControlType]
        except Exception:
            continue
        key = (kind, name.lower())
        if name and key in seen and kind not in FIELDS.values():
            continue
        seen.add(key)
        out.append((e, kind, name))
    return out


def control_boxes(u, hwnd: int, kinds: dict | None = None, limit: int = 60) -> list[tuple[int, int, int, int, str]]:
    """Return [(left, top, right, bottom, label), ...] for Set-of-Mark overlays."""
    out = []
    for e, _kind, name in controls(u, hwnd, kinds or CLICKABLE):
        if not name:
            continue
        rect = _rect_tuple(e)
        if rect:
            out.append((*rect, name))
        if len(out) >= limit:
            break
    return out


def find(u, hwnd: int, target: str, kinds: dict, allow_offscreen: bool = True):
    """Best control by spoken name: exact, then starts-with, then contains,
    then close spelling. Returns (element, kind, name) or None."""
    items = controls(u, hwnd, kinds, include_offscreen=False)
    hit = _match_target(items, target)
    if hit or not allow_offscreen:
        return hit
    off = controls(u, hwnd, kinds, include_offscreen=True)
    return _match_target(off, target)


def _match_target(items: list[tuple], target: str):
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
    U = _ui_mod()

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
    U = _ui_mod()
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
    U = _ui_mod()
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


def _scroll_into_view(e) -> None:
    U = _ui_mod()
    try:
        p = e.GetCurrentPattern(_SCROLL_ITEM)
        if p:
            p.QueryInterface(U.IUIAutomationScrollItemPattern).ScrollIntoView()
            time.sleep(0.1)
    except Exception:
        pass


def press(e, hwnd: int, button: str = "left") -> str:
    """Use a control the way its app intends: invoke, toggle, select, expand,
    or LegacyIAccessible default action; fall back to a DPI-aware mouse click."""
    U = _ui_mod()
    keys.enable_dpi_awareness()
    _scroll_into_view(e)
    btn = (button or "left").lower()
    if btn == "left":
        for pid, iface, act in (
            (_INVOKE, U.IUIAutomationInvokePattern, "Invoke"),
            (_TOGGLE, U.IUIAutomationTogglePattern, "Toggle"),
            (_SELECT, U.IUIAutomationSelectionItemPattern, "Select"),
            (_EXPAND, U.IUIAutomationExpandCollapsePattern, "Expand"),
        ):
            try:
                p = e.GetCurrentPattern(pid)
                if p:
                    getattr(p.QueryInterface(iface), act)()
                    return act.lower()
            except Exception:
                continue
        try:
            lp = e.GetCurrentPattern(_LEGACY)
            if lp:
                leg = lp.QueryInterface(U.IUIAutomationLegacyIAccessiblePattern)
                if leg.CurrentDefaultAction:
                    leg.DoDefaultAction()
                    return "legacy_default"
        except Exception:
            pass
    rect = _rect_tuple(e)
    if not rect or not keys.focus(hwnd):
        raise OSError("that control can't be pressed and isn't clickable on screen")
    l, t, r, b = rect
    x, y = (l + r) // 2, (t + b) // 2
    keys.click_at(x, y, button=btn, restore_cursor=True)
    return f"click_{btn}" if btn != "left" else "click"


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
