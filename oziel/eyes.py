"""Eyes — Oziel can see the screen.

A screenshot of a window (or the whole screen), JPEG-compressed to ~60-120 KB,
sent to Gemini's vision API for a one-shot description. The live websocket is
audio-only, so this is a separate HTTP call to the batch API.

The model never sees the raw image — it gets only the text description back as
a tool result, keeping the live context small.
"""
import base64
import io
import time

import mss
import win32gui
from PIL import Image

# Gemini vision model — fast and cheap
VISION_MODEL = "gemini-3.5-flash-lite"
QUALITY = 55          # JPEG quality — balances detail vs upload size
MAX_SIDE = 1280       # downscale so cellular doesn't choke


def _capture_window(hwnd: int) -> Image.Image | None:
    """Screenshot a single window by its bounding rectangle."""
    try:
        rect = win32gui.GetWindowRect(hwnd)
        left, top, right, bottom = rect
        if right <= left or bottom <= top:
            return None
    except Exception:
        return None
    with mss.mss() as s:
        monitor = {"left": left, "top": top,
                   "width": right - left, "height": bottom - top}
        shot = s.grab(monitor)
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def _capture_screen() -> Image.Image:
    """Screenshot the primary monitor."""
    with mss.mss() as s:
        shot = s.grab(s.monitors[1])  # [0] is virtual, [1] is primary
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def _compress(img: Image.Image) -> bytes:
    """Downscale and JPEG-compress for upload."""
    w, h = img.size
    if max(w, h) > MAX_SIDE:
        scale = MAX_SIDE / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=QUALITY, optimize=True)
    return buf.getvalue()


def screenshot(hwnd: int | None = None) -> tuple[bytes, int, int]:
    """Returns (jpeg_bytes, width, height)."""
    if hwnd:
        img = _capture_window(hwnd) or _capture_screen()
    else:
        img = _capture_screen()
    jpeg = _compress(img)
    return jpeg, img.size[0], img.size[1]


def describe(jpeg: bytes, question: str, api_key: str) -> str:
    """Send the screenshot to Gemini vision and return its answer."""
    import requests
    api = "https://generativelanguage.googleapis.com/v1beta"
    body = {
        "contents": [{"parts": [
            {"text": question},
            {"inlineData": {
                "mimeType": "image/jpeg",
                "data": base64.b64encode(jpeg).decode(),
            }},
        ]}],
        "generationConfig": {
            "maxOutputTokens": 800,
        },
    }
    headers = {"x-goog-api-key": api_key}
    for attempt in (1, 2, 3):
        try:
            r = requests.post(
                f"{api}/models/{VISION_MODEL}:generateContent",
                json=body, headers=headers, timeout=30,
            )
            if r.status_code < 429 or attempt == 3:
                r.raise_for_status()
                parts = r.json()["candidates"][0]["content"]["parts"]
                return "".join(p.get("text", "") for p in parts).strip()
        except Exception as e:
            if attempt == 3:
                return f"couldn't see: {e}"
        time.sleep(attempt * 2)
    return "couldn't see: timed out"
