"""Eyes — accurate screen capture, Set-of-Mark annotation, vision grounding,
and screenshot export.

Upgrades over the original 99-line version:
- Per-Monitor DPI Awareness v2 so capture bounds match click coordinates.
- DWM extended frame bounds (no invisible Windows 11 drop-shadow offset).
- PrintWindow(PW_RENDERFULLCONTENT) fallback when a window is occluded.
- Multi-monitor support ("primary" | "all" | 1-based index).
- Two quality modes: "fast" (1280px q60, ~80 KB) and "sharp" (1920px q84).
- Set-of-Mark (SoM) numbered overlays for UIA + visual element disambiguation.
- Normalized [0..1000] visual coordinate grounding mapped back to physical pixels.
- Real screenshot saving (Pictures/Oziel/Oziel_<stamp>.png) + bytes for phone delivery.
"""
import base64
import ctypes
import ctypes.wintypes as wt
import io
import json
import re
import time
from pathlib import Path

import mss
import win32gui
import win32ui
from PIL import Image, ImageDraw, ImageFont

from oziel import keys
from oziel.providers import models

# Back-compat export
VISION_MODEL = models.VISION_MODEL

MODES = {
    "fast": {"max_side": 1280, "quality": 60},
    "sharp": {"max_side": 1920, "quality": 84},
}
QUALITY = MODES["fast"]["quality"]
MAX_SIDE = MODES["fast"]["max_side"]

_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_PW_RENDERFULLCONTENT = 0x00000002


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return exact visible (left, top, right, bottom) in physical pixels
    using DWM extended frame bounds when available (avoids drop-shadow drift)."""
    keys.enable_dpi_awareness()
    try:
        rect = wt.RECT()
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wt.HWND(hwnd),
            ctypes.c_uint(_DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if res == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right > left and bottom > top:
            return (left, top, right, bottom)
    except Exception:
        pass
    return None


def _print_window(hwnd: int, width: int, height: int) -> Image.Image | None:
    """Fallback window capture that works even when another window covers it."""
    if width <= 0 or height <= 0:
        return None
    hwnd_dc = None
    mfc_dc = None
    save_dc = None
    bmp = None
    try:
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, width, height)
        save_dc.SelectObject(bmp)
        ok = ctypes.windll.user32.PrintWindow(
            wt.HWND(hwnd), save_dc.GetSafeHdc(), _PW_RENDERFULLCONTENT
        )
        if not ok:
            return None
        bits = bmp.GetBitmapBits(True)
        info = bmp.GetInfo()
        img = Image.frombuffer(
            "RGB",
            (info["bmWidth"], info["bmHeight"]),
            bits,
            "raw",
            "BGRX",
            0,
            1,
        )
        # Reject blank black captures produced by some GPU-only windows.
        extrema = img.getextrema()
        if all(hi <= 2 for _lo, hi in extrema):
            return None
        return img
    except Exception:
        return None
    finally:
        try:
            if bmp is not None:
                win32gui.DeleteObject(bmp.GetHandle())
            if save_dc is not None:
                save_dc.DeleteDC()
            if mfc_dc is not None:
                mfc_dc.DeleteDC()
            if hwnd_dc is not None:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
        except Exception:
            pass


def capture_image(
    hwnd: int | None = None,
    monitor: str | int = "primary",
    prefer_print_window: bool = False,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Capture a window or monitor and return (PIL.Image, (left, top, width, height))
    in physical screen coordinates."""
    keys.enable_dpi_awareness()
    if hwnd:
        rect = window_rect(hwnd)
        if rect:
            left, top, right, bottom = rect
            w, h = right - left, bottom - top
            if prefer_print_window or not _is_foreground(hwnd):
                pw = _print_window(hwnd, w, h)
                if pw is not None:
                    return pw, (left, top, w, h)
            with mss.mss() as s:
                shot = s.grab({"left": left, "top": top, "width": w, "height": h})
                img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                return img, (left, top, shot.size[0], shot.size[1])

    with mss.mss() as s:
        if monitor == "all":
            mon = s.monitors[0]
        elif isinstance(monitor, int) and 0 <= monitor < len(s.monitors):
            mon = s.monitors[monitor]
        else:
            mon = s.monitors[1] if len(s.monitors) > 1 else s.monitors[0]
        shot = s.grab(mon)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return img, (mon["left"], mon["top"], shot.size[0], shot.size[1])


def _is_foreground(hwnd: int) -> bool:
    try:
        return win32gui.GetAncestor(win32gui.GetForegroundWindow(), 2) == hwnd
    except Exception:
        return False


def _compress(img: Image.Image, mode: str = "fast") -> bytes:
    """Downscale and JPEG-compress for upload / mobile delivery."""
    cfg = MODES.get(mode, MODES["fast"])
    max_side, quality = cfg["max_side"], cfg["quality"]
    work = img
    w, h = work.size
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        work = work.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    work.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def encode_png(img: Image.Image, max_side: int | None = None) -> bytes:
    work = img
    if max_side and max(work.size) > max_side:
        w, h = work.size
        scale = max_side / max(w, h)
        work = work.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    work.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def screenshot(
    hwnd: int | None = None,
    mode: str = "fast",
    monitor: str | int = "primary",
) -> tuple[bytes, int, int]:
    """Back-compat helper: returns (jpeg_bytes, width, height)."""
    img, _rect = capture_image(hwnd=hwnd, monitor=monitor)
    jpeg = _compress(img, mode=mode)
    return jpeg, img.size[0], img.size[1]


def screenshot_with_rect(
    hwnd: int | None = None,
    mode: str = "sharp",
    monitor: str | int = "primary",
) -> tuple[bytes, Image.Image, tuple[int, int, int, int]]:
    """Capture both compressed JPEG bytes and exact physical rect."""
    img, rect = capture_image(hwnd=hwnd, monitor=monitor)
    return _compress(img, mode=mode), img, rect


def save_png(img: Image.Image, folder: Path, prefix: str = "Oziel") -> Path:
    """Save a timestamped PNG screenshot inside folder and return its path."""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = folder / f"{prefix}_{stamp}.png"
    counter = 1
    while path.exists():
        path = folder / f"{prefix}_{stamp}_{counter}.png"
        counter += 1
    img.save(path, "PNG", optimize=True)
    return path


def annotate_marks(
    img: Image.Image,
    rect: tuple[int, int, int, int],
    boxes: list[tuple[int, int, int, int, str]],
) -> Image.Image:
    """Draw numbered Set-of-Mark (SoM) overlays over candidate controls.

    boxes: list of (left, top, right, bottom, label) in physical screen pixels.
    """
    canvas = img.copy().convert("RGB")
    draw = ImageDraw.Draw(canvas, "RGBA")
    origin_x, origin_y, width, height = rect
    font = ImageFont.load_default()
    for idx, (l, t, r, b, _label) in enumerate(boxes, start=1):
        x1 = max(0, min(width - 1, l - origin_x))
        y1 = max(0, min(height - 1, t - origin_y))
        x2 = max(0, min(width - 1, r - origin_x))
        y2 = max(0, min(height - 1, b - origin_y))
        if x2 <= x1 or y2 <= y1:
            continue
        draw.rectangle([x1, y1, x2, y2], outline=(255, 140, 26, 220), width=2)
        tag = str(idx)
        tw = max(14, len(tag) * 8 + 6)
        th = 14
        bx = x1
        by = max(0, y1 - th)
        draw.rectangle([bx, by, bx + tw, by + th], fill=(255, 122, 26, 240))
        draw.text((bx + 3, by + 1), tag, fill=(10, 12, 16, 255), font=font)
    return canvas


def norm_to_screen(
    norm_x: float,
    norm_y: float,
    rect: tuple[int, int, int, int],
) -> tuple[int, int]:
    """Map normalized [0..1000] vision coordinates back to exact physical pixels."""
    left, top, width, height = rect
    cx = max(0.0, min(1000.0, float(norm_x)))
    cy = max(0.0, min(1000.0, float(norm_y)))
    px = int(round(left + (cx / 1000.0) * width))
    py = int(round(top + (cy / 1000.0) * height))
    return px, py


def _parse_json_object(text: str) -> dict | None:
    if not text:
        return None
    raw = text.strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _vision_call(jpeg: bytes, prompt: str, api_key: str, max_tokens: int = 800) -> str:
    import requests
    api = "https://generativelanguage.googleapis.com/v1beta"
    body = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inlineData": {
                "mimeType": "image/jpeg",
                "data": base64.b64encode(jpeg).decode(),
            }},
        ]}],
        "generationConfig": {
            "maxOutputTokens": max_tokens,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    headers = {"x-goog-api-key": api_key}
    chain = (models.VISION_MODEL, *models.VISION_FALLBACK_MODELS)
    last_err = None
    for model in chain:
        for attempt in (1, 2):
            try:
                r = requests.post(
                    f"{api}/models/{model}:generateContent",
                    json=body,
                    headers=headers,
                    timeout=30,
                )
                if r.status_code == 404:
                    last_err = f"{model} returned 404"
                    break  # try fallback model immediately
                if r.status_code >= 429 and attempt < 2:
                    time.sleep(2)
                    continue
                r.raise_for_status()
                parts = r.json()["candidates"][0]["content"]["parts"]
                return "".join(p.get("text", "") for p in parts).strip()
            except Exception as e:
                last_err = e
                if attempt < 2:
                    time.sleep(1.5)
    raise RuntimeError(f"couldn't see: {last_err}")


def describe(jpeg: bytes, question: str, api_key: str) -> str:
    """Send the screenshot to Gemini vision and return its concise answer."""
    try:
        return _vision_call(jpeg, question, api_key, max_tokens=800)
    except Exception as e:
        return str(e)


def locate_target(
    jpeg: bytes,
    target: str,
    rect: tuple[int, int, int, int],
    api_key: str,
) -> dict:
    """Locate a UI element or visual object in a screenshot using Gemini Vision.

    Returns {"found": True, "x": px, "y": py, "norm_x": ..., "norm_y": ...,
    "label": ..., "confidence": ...} or {"found": False, "reason": ...}.
    """
    prompt = (
        f"Locate the exact center of this UI element or object on screen: {target!r}.\n"
        "Respond with ONLY a single JSON object (no markdown, no explanation):\n"
        '{"found": true, "x": <0-1000 int>, "y": <0-1000 int>, '
        '"label": "<short visible text/role>", "confidence": <0.0-1.0>}\n'
        "If it is NOT clearly visible, respond:\n"
        '{"found": false, "reason": "<short reason>"}'
    )
    try:
        raw = _vision_call(jpeg, prompt, api_key, max_tokens=180)
    except Exception as e:
        return {"found": False, "reason": str(e)}
    data = _parse_json_object(raw)
    if not data:
        return {"found": False, "reason": f"unparseable vision response: {raw[:120]}"}
    if not data.get("found"):
        return {"found": False, "reason": str(data.get("reason") or "target not visible")}
    try:
        nx, ny = float(data["x"]), float(data["y"])
    except (KeyError, TypeError, ValueError):
        return {"found": False, "reason": "missing coordinates in vision response"}
    px, py = norm_to_screen(nx, ny, rect)
    return {
        "found": True,
        "x": px,
        "y": py,
        "norm_x": round(nx, 1),
        "norm_y": round(ny, 1),
        "label": str(data.get("label") or target),
        "confidence": float(data.get("confidence", 0.0)),
    }
