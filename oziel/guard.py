"""Guard — the rules around the go-phrase, which works like a password.

The phrase unlocks risky actions, so everything that could replace it needs
proof first:
- changing it: say the current phrase (window.Api._change_phrase)
- forgetting it: Windows Hello — the laptop's own PIN, fingerprint or face
  — before the settings buttons clear it or reset setup
- guessing it: three wrong tries lock go-phrase actions for five minutes
"""
import asyncio
import threading
import time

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
    """Counts wrong go-phrases; enough in a row locks the gate for a while."""

    def __init__(self):
        self._lock = threading.Lock()
        self._wrong = 0
        self._until = 0.0

    def locked_for(self) -> int:
        """Seconds of lockout left (0 = open)."""
        return max(0, int(self._until - time.time()))

    def wrong(self) -> bool:
        """Record a miss; True when that one triggered the lockout."""
        with self._lock:
            self._wrong += 1
            if self._wrong >= MAX_TRIES:
                self._wrong = 0
                self._until = time.time() + LOCKOUT
                return True
            return False

    def right(self):
        with self._lock:
            self._wrong = 0
