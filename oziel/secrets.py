"""Secrets — DPAPI-protected local secret storage and output redaction.

Secrets (Gemini API key, Mistral fallback key, go-phrase) are never stored in
plaintext inside config.json. On Windows they are encrypted with DPAPI
(CryptProtectData) bound to the current user account, stored in
%APPDATA%\\Oziel\\secrets.dpapi.

A salted HMAC-SHA256 verifier is also stored for the go-phrase alongside the
DPAPI-encrypted value (needed for fuzzy speech-transcript matching in
window.phrase_heard).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import tempfile
import threading
from pathlib import Path

from oziel import config

SECRET_NAMES = ("gemini_api_key", "api_key", "confirm_phrase")
_DPAPI_UI_FORBIDDEN = 0x01
_ENTROPY = b"oziel-local-secrets-v1"
_LOCK = threading.RLock()

_SECRET_PATTERNS = (
    # Private key blocks
    (re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.S | re.I), "[REDACTED_PRIVATE_KEY]"),
    # Google / Gemini API keys
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "[REDACTED_KEY]"),
    # OpenAI / Anthropic / common sk- keys
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), "[REDACTED_KEY]"),
    # AWS access keys
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    # GitHub tokens
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_KEY]"),
    # Bearer tokens
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{16,}", re.I), r"\1[REDACTED_TOKEN]"),
    # Generic env/config secret assignments on a single line
    (re.compile(
        r"(\b(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CONFIRM_?PHRASE|AUTH_?TOKEN)"
        r"\s*[:=]\s*)([\"']?)([^\s\"'\r\n]{6,})\2",
        re.I), r"\1\2[REDACTED]\2"),
)


def _secrets_path() -> Path:
    return config.CONFIG_DIR / "secrets.dpapi"


def _protect(raw: bytes) -> str:
    """Encrypt bytes with Windows DPAPI (or fail closed outside Windows)."""
    import win32crypt
    blob = win32crypt.CryptProtectData(
        raw, "Oziel secret", _ENTROPY, None, None, _DPAPI_UI_FORBIDDEN
    )
    return base64.b64encode(blob).decode("ascii")


def _unprotect(enc_b64: str) -> bytes:
    """Decrypt a base64 DPAPI blob produced by _protect()."""
    import win32crypt
    raw = base64.b64decode(enc_b64.encode("ascii"))
    _desc, plain = win32crypt.CryptUnprotectData(
        raw, _ENTROPY, None, None, _DPAPI_UI_FORBIDDEN
    )
    return plain


def _load_store() -> dict:
    path = _secrets_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_store(data: dict) -> None:
    path = _secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".secrets.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _phrase_verifier(phrase: str, salt: bytes | None = None) -> dict:
    """Normalized salted PBKDF2-HMAC-SHA256 verifier for a go-phrase."""
    norm = " ".join((phrase or "").lower().split()).encode("utf-8")
    if salt is None:
        salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", norm, salt, 100_000)
    return {
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(digest).decode("ascii"),
    }


def verify_phrase_exact(candidate: str) -> bool:
    """Check an exact normalized match against the stored salted verifier."""
    with _LOCK:
        store = _load_store()
        ver = store.get("_verifiers", {}).get("confirm_phrase")
    if not ver:
        return False
    try:
        salt = base64.b64decode(ver["salt"])
        want = base64.b64decode(ver["hash"])
    except Exception:
        return False
    got = hashlib.pbkdf2_hmac(
        "sha256",
        " ".join((candidate or "").lower().split()).encode("utf-8"),
        salt,
        100_000,
    )
    return hmac.compare_digest(got, want)


def set_secret(name: str, value: str | None) -> None:
    """Store (DPAPI-encrypted) or remove a named secret."""
    if not value:
        delete_secret(name)
        return
    enc = _protect(value.encode("utf-8"))
    with _LOCK:
        store = _load_store()
        entries = store.setdefault("entries", {})
        entries[name] = enc
        if name == "confirm_phrase":
            store.setdefault("_verifiers", {})[name] = _phrase_verifier(value)
        _save_store(store)


def get_secret(name: str) -> str | None:
    """Return the decrypted value for a stored secret, or None."""
    with _LOCK:
        store = _load_store()
    enc = store.get("entries", {}).get(name)
    if not enc:
        return None
    try:
        return _unprotect(enc).decode("utf-8")
    except Exception:
        return None


def has_secret(name: str) -> bool:
    """True if a secret entry exists in the encrypted store."""
    with _LOCK:
        store = _load_store()
    return bool(store.get("entries", {}).get(name))


def delete_secret(name: str) -> None:
    """Remove a secret (and any verifier) from the encrypted store."""
    with _LOCK:
        store = _load_store()
        changed = False
        if name in store.get("entries", {}):
            del store["entries"][name]
            changed = True
        if name in store.get("_verifiers", {}):
            del store["_verifiers"][name]
            changed = True
        if changed:
            _save_store(store)


def clear_all() -> None:
    """Delete the local secrets store (used on Reset setup)."""
    with _LOCK:
        path = _secrets_path()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def env_value(name: str) -> str | None:
    """Dev convenience: read a key from a .env file at the repo root."""
    env = Path(__file__).resolve().parents[1] / ".env"
    if env.exists():
        try:
            for line in env.read_text(encoding="utf-8").splitlines():
                if line.startswith(name + "=") and line.split("=", 1)[1].strip():
                    return line.split("=", 1)[1].strip()
        except OSError:
            return None
    return None


def get_gemini_key(include_env: bool = True) -> str | None:
    """Single accessor for the Gemini API key (DPAPI store -> optional .env)."""
    key = get_secret("gemini_api_key")
    if key:
        return key
    if include_env:
        return env_value("GEMINI_API_KEY")
    return None


def _active_secret_values() -> list[str]:
    values = []
    for name in SECRET_NAMES:
        val = get_secret(name)
        if val and len(val) >= 4:
            values.append(val)
    env_key = env_value("GEMINI_API_KEY")
    if env_key and len(env_key) >= 4:
        values.append(env_key)
    return values


def redact(text: str, extra_secrets: list[str] | None = None) -> str:
    """Redact known stored secrets and common credential patterns from output."""
    if not text:
        return text
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    candidates = _active_secret_values()
    if extra_secrets:
        candidates.extend(s for s in extra_secrets if s and len(s) >= 4)
    # Longest first so partial overlaps don't leave fragments behind.
    for val in sorted(set(candidates), key=len, reverse=True):
        out = re.sub(re.escape(val), "[REDACTED]", out, flags=re.I)
    return out
