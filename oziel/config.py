"""Oziel's single source of truth for settings.

Both the Presence window and voice commands edit this same file, so a
change made anywhere is visible everywhere.
"""
import json
import os
import tempfile
import threading
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "Oziel"
CONFIG_PATH = CONFIG_DIR / "config.json"
SECRET_KEYS = ("gemini_api_key", "api_key", "confirm_phrase")
_LOCK = threading.RLock()

DEFAULTS = {
    "user_name": None,        # what Oziel calls the owner
    "voice": "Charon",        # Gemini prebuilt voice — used by TTS and Live alike
    "verbosity": "brief",     # brief | chatty
    "echo_guard": False,      # True = mute mic while Oziel talks (laptop speakers);
                              # False = full duplex with barge-in (earbuds)
    "auto_backup": False,     # True = silently back up encrypted history after sessions
    "setup_complete": False,
    "usage_month": None,      # e.g. "2026-08"
    "usage_usd": 0.0,
}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load() -> dict:
    """Load non-secret settings from config.json.

    If legacy plaintext secret keys are found, migrate them into the
    DPAPI-protected secrets store and rewrite config.json without them.
    """
    with _LOCK:
        cfg = dict(DEFAULTS)
        raw = {}
        if CONFIG_PATH.exists():
            try:
                loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (json.JSONDecodeError, OSError):
                raw = {}  # corrupted config falls back to defaults; setup will re-run

        migrated = False
        for key in SECRET_KEYS:
            if key in raw:
                val = raw.pop(key, None)
                migrated = True
                if val:
                    from oziel import secrets
                    secrets.set_secret(key, str(val))

        cfg.update(raw)
        if migrated:
            _atomic_write(CONFIG_PATH, json.dumps(cfg, indent=2))
        return cfg


def save(cfg: dict) -> None:
    """Atomically save non-secret settings to config.json.

    Any secret keys accidentally present in cfg are stripped before writing
    so plaintext credentials never hit config.json.
    """
    with _LOCK:
        clean = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
        _atomic_write(CONFIG_PATH, json.dumps(clean, indent=2))
