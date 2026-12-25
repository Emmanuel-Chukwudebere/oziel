"""Guard — the rules around the go-phrase, which works like a password.

The phrase unlocks risky actions, so everything that could replace it needs
proof first:
- changing it: say the current phrase (window.Api._change_phrase)
- forgetting it: Windows Hello — the laptop's own PIN, fingerprint or face
  — before the settings buttons clear it or reset setup
- guessing it: three wrong tries lock go-phrase actions for five minutes
"""
import asyncio
import json
import os
import tempfile
import threading
import time
from pathlib import Path

from oziel import config

MAX_TRIES = 3
LOCKOUT = 300  # seconds


def phrase_problem(new: str, current: str | None = None) -> str | None:
    """Why a new phrase won't do, or None. One word is too easy to overhear
    or say by accident."""
    words = new.lower().split()
    if len(words) < 2 or len(new) < 6:
        return "a go-phrase needs at least two words"
    if current and words == current.lower().split():
        return "that's the current go-phrase"
    return None


def windows_hello(reason: str) -> bool | None:
    """Ask Windows to confirm it's the owner: True verified, False refused or
    cancelled, None when Windows Hello isn't set up on this laptop."""
    async def go():
        from winrt.windows.security.credentials.ui import UserConsentVerifier as V
        if int(await V.check_availability_async()) != 0:  # 0 = Available
            return None
        return int(await V.request_verification_async(reason)) == 0  # 0 = Verified
    try:
        return asyncio.run(go())
    except Exception:
        return None


class Tries:
    """Counts wrong go-phrases; enough in a row locks the gate for a while.

    Persists wrong-attempt count and lockout deadline to disk so restarting
    Oziel cannot bypass an active lockout or reset failed attempts.
    """

    def __init__(self, state_path: Path | None = None):
        self._lock = threading.Lock()
        self._state_path = state_path
        self._wrong = 0
        self._until = 0.0
        self._load()

    def _path(self) -> Path:
        return self._state_path or (config.CONFIG_DIR / "guard_state.json")

    def _load(self) -> None:
        path = self._path()
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._wrong = max(0, int(data.get("wrong", 0)))
                self._until = max(0.0, float(data.get("until", 0.0)))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            self._wrong = 0
            self._until = 0.0

    def _persist(self) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"wrong": self._wrong, "until": self._until})
        fd, tmp_name = tempfile.mkstemp(prefix=".guard.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    def locked_for(self) -> int:
        """Seconds of lockout left (0 = open)."""
        with self._lock:
            left = int(self._until - time.time())
            return max(0, left)

    def wrong(self) -> bool:
        """Record a miss; True when that one triggered the lockout."""
        with self._lock:
            self._wrong += 1
            triggered = False
            if self._wrong >= MAX_TRIES:
                self._wrong = 0
                self._until = time.time() + LOCKOUT
                triggered = True
            self._persist()
            return triggered

    def right(self):
        with self._lock:
            self._wrong = 0
            self._until = 0.0
            self._persist()
