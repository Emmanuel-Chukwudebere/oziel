"""Zero-account device identity, pairing, SAS verification, and E2EE envelopes.

No email, no OTP codes, no passwords, no Google OAuth:
- Windows host generates a persistent Ed25519 identity keypair sealed in DPAPI.
- First-time pairing uses a single-use 60-second QR payload (or 8-char short code)
  carrying an ephemeral X25519 public key.
- Both laptop and phone derive a Short Authentication String (SAS: 4-digit code
  + 2 emoji) via HKDF(X25519_shared, host_pub, client_pub, pairing_id).
- Only after the owner approves the matching SAS on the laptop does the host
  issue a revocable per-device bearer token (only SHA-256 hash is stored on disk).
- Session traffic uses AES-256-GCM with directional monotonic counters
  (100% compatible with browser WebCrypto and Android Keystore/Cipher).
"""
import base64
import hashlib
import hmac
import json
import os
import secrets as pysecrets
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from oziel import config, secrets

PAIRING_TTL = 60.0
MAX_PAIR_ATTEMPTS = 3
DEFAULT_WEB_URL = "https://oziel.vercel.app"
DEFAULT_RELAY_URL = "wss://oziel-relay.oziel-relay.workers.dev"

_HOST_KEY_SECRET = "host_ed25519_priv"
_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # no 0/O/1/I confusion
_SAS_EMOJI = (
    "🔥", "🌊", "🌙", "⭐", "🍀", "🔑", "🛡️", "⚡",
    "🎯", "🧩", "🚀", "💎", "🌿", "🎧", "📷", "🧭",
)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def _devices_path() -> Path:
    return config.CONFIG_DIR / "devices.json"


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _short_code() -> str:
    raw = "".join(pysecrets.choice(_CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def _derive_sas_and_key(
    shared: bytes,
    host_eph_pub: bytes,
    client_eph_pub: bytes,
    pairing_id: str,
) -> tuple[str, bytes]:
    info = b"oziel-pair-v1|" + pairing_id.encode("utf-8")
    salt = hashlib.sha256(host_eph_pub + client_eph_pub).digest()
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=38,
        salt=salt,
        info=info,
    ).derive(shared)
    session_key = material[:32]
    n_digits = int.from_bytes(material[32:34], "big") % 10000
    e1 = _SAS_EMOJI[material[34] % len(_SAS_EMOJI)]
    e2 = _SAS_EMOJI[material[35] % len(_SAS_EMOJI)]
    sas = f"{n_digits:04d} {e1}{e2}"
    return sas, session_key


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class E2EECipher:
    """AES-256-GCM envelope with directional monotonic nonces (anti-replay)."""

    def __init__(self, key: bytes, role: str):
        if len(key) != 32:
            raise ValueError("E2EE key must be 32 bytes")
        if role not in ("host", "client"):
            raise ValueError("role must be 'host' or 'client'")
        self._aes = AESGCM(key)
        self._tx_prefix = b"H2C\x00" if role == "host" else b"C2H\x00"
        self._rx_prefix = b"C2H\x00" if role == "host" else b"H2C\x00"
        self._tx_ctr = 0
        self._rx_max = 0
        self._lock = threading.Lock()

    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> dict:
        with self._lock:
            self._tx_ctr += 1
            ctr = self._tx_ctr
        nonce = self._tx_prefix + struct.pack(">Q", ctr)
        ct = self._aes.encrypt(nonce, plaintext, aad or None)
        return {"ctr": ctr, "ct": _b64u(ct)}

    def decrypt(self, envelope: dict, aad: bytes = b"") -> bytes:
        ctr = int(envelope["ctr"])
        ct = _b64u_decode(str(envelope["ct"]))
        with self._lock:
            if ctr <= self._rx_max:
                raise ValueError("replayed or out-of-order E2EE frame")
        nonce = self._rx_prefix + struct.pack(">Q", ctr)
        plain = self._aes.decrypt(nonce, ct, aad or None)
        with self._lock:
            if ctr > self._rx_max:
                self._rx_max = ctr
        return plain


@dataclass
class _PendingPair:
    pairing_id: str
    code: str
    eph_priv: X25519PrivateKey
    eph_pub_raw: bytes
    expires_at: float
    attempts: int = 0
    client_pub_raw: bytes | None = None
    client_name: str | None = None
    sas: str | None = None
    session_key: bytes | None = None
    approved: bool = False


class DeviceAuth:
    """Manages host identity key, active pairing offers, and paired devices."""

    def __init__(self, devices_path: Path | None = None):
        self._lock = threading.RLock()
        self._path = devices_path
        self._pending: dict[str, _PendingPair] = {}
        self._host_priv: Ed25519PrivateKey | None = None

    def _dev_file(self) -> Path:
        return self._path if self._path is not None else _devices_path()

    def _ensure_host_key(self) -> Ed25519PrivateKey:
        with self._lock:
            if self._host_priv is not None:
                return self._host_priv
            stored = secrets.get_secret(_HOST_KEY_SECRET)
            if stored:
                try:
                    raw = _b64u_decode(stored)
                    self._host_priv = Ed25519PrivateKey.from_private_bytes(raw)
                    return self._host_priv
                except Exception:
                    pass
            priv = Ed25519PrivateKey.generate()
            raw = priv.private_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PrivateFormat.Raw,
                encryption_algorithm=serialization.NoEncryption(),
            )
            secrets.set_secret(_HOST_KEY_SECRET, _b64u(raw))
            self._host_priv = priv
            return priv

    @property
    def host_pubkey_b64(self) -> str:
        pub = self._ensure_host_key().public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return _b64u(pub)

    @property
    def host_fingerprint(self) -> str:
        pub = self._ensure_host_key().public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return hashlib.sha256(pub).hexdigest()[:16]

    def sign(self, message: bytes) -> str:
        return _b64u(self._ensure_host_key().sign(message))

    def _load_devices(self) -> dict:
        p = self._dev_file()
        if not p.exists():
            return {"devices": []}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("devices"), list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"devices": []}

    def _save_devices(self, data: dict) -> None:
        _atomic_write_json(self._dev_file(), data)

    def _prune_expired(self) -> None:
        now = time.monotonic()
        expired = [pid for pid, p in self._pending.items() if p.expires_at < now]
        for pid in expired:
            del self._pending[pid]

    def create_pairing_offer(
        self,
        relay_url: str = DEFAULT_RELAY_URL,
        web_url: str = DEFAULT_WEB_URL,
        ttl: float = PAIRING_TTL,
    ) -> dict:
        """Create a single-use pairing QR URL + 8-char short code."""
        with self._lock:
            self._prune_expired()
            pairing_id = _b64u(pysecrets.token_bytes(12))
            code = _short_code()
            eph_priv = X25519PrivateKey.generate()
            eph_pub = eph_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            self._pending[pairing_id] = _PendingPair(
                pairing_id=pairing_id,
                code=code,
                eph_priv=eph_priv,
                eph_pub_raw=eph_pub,
                expires_at=time.monotonic() + ttl,
            )
            payload = {
                "v": 1,
                "relay": relay_url,
                "pid": pairing_id,
                "hfp": self.host_fingerprint,
                "eph": _b64u(eph_pub),
                "code": code,
            }
            frag = _b64u(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            return {
                "pairing_id": pairing_id,
                "short_code": code,
                "expires_in": int(ttl),
                "host_fingerprint": self.host_fingerprint,
                "qr_url": f"{web_url.rstrip('/')}/pair#{frag}",
                "payload": payload,
            }

    def initiate_pairing(
        self,
        pairing_id: str,
        short_code: str,
        client_x25519_pub_b64: str,
        device_name: str = "Phone",
    ) -> dict:
        """Client submits its ephemeral X25519 pubkey + short code to compute SAS."""
        with self._lock:
            self._prune_expired()
            p = self._pending.get(pairing_id)
            if not p:
                return {"ok": False, "error": "pairing expired or not found"}
            if p.attempts >= MAX_PAIR_ATTEMPTS:
                del self._pending[pairing_id]
                return {"ok": False, "error": "too many failed attempts — start a new pairing"}
            norm_got = (short_code or "").upper().replace("-", "").replace(" ", "")
            norm_want = p.code.replace("-", "")
            if not hmac.compare_digest(norm_got, norm_want):
                p.attempts += 1
                if p.attempts >= MAX_PAIR_ATTEMPTS:
                    del self._pending[pairing_id]
                    return {"ok": False, "error": "too many failed attempts — pairing invalidated"}
                return {"ok": False, "error": "invalid pairing code"}
            try:
                client_pub_raw = _b64u_decode(client_x25519_pub_b64)
                client_pub = X25519PublicKey.from_public_bytes(client_pub_raw)
            except Exception:
                return {"ok": False, "error": "invalid client public key"}
            shared = p.eph_priv.exchange(client_pub)
            sas, session_key = _derive_sas_and_key(
                shared, p.eph_pub_raw, client_pub_raw, p.pairing_id
            )
            p.client_pub_raw = client_pub_raw
            p.client_name = (device_name or "Phone").strip()[:48]
            p.sas = sas
            p.session_key = session_key
            return {
                "ok": True,
                "pairing_id": p.pairing_id,
                "sas": sas,
                "host_pubkey": self.host_pubkey_b64,
                "host_fingerprint": self.host_fingerprint,
                "status": "awaiting_host_approval",
            }

    def approve_pairing(self, pairing_id: str) -> dict:
        """Host owner confirms the SAS matched on both screens and issues token."""
        with self._lock:
            self._prune_expired()
            p = self._pending.pop(pairing_id, None)
            if not p or not p.session_key:
                return {"ok": False, "error": "pairing expired or awaiting client handshake"}
            device_id = "dev_" + _b64u(pysecrets.token_bytes(8))
            token = _b64u(pysecrets.token_bytes(32))
            record = {
                "id": device_id,
                "name": p.client_name or "Phone",
                "token_hash": _hash_token(token),
                "session_key_dpapi": secrets._protect(p.session_key),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "last_seen": None,
            }
            data = self._load_devices()
            data["devices"].append(record)
            self._save_devices(data)
            # Encrypt the issued token under the freshly agreed E2EE key
            cipher = E2EECipher(p.session_key, role="host")
            grant_plain = json.dumps({
                "device_id": device_id,
                "token": token,
                "host_fingerprint": self.host_fingerprint,
                "host_pubkey": self.host_pubkey_b64,
            }).encode("utf-8")
            return {
                "ok": True,
                "device_id": device_id,
                "name": record["name"],
                "sas": p.sas,
                "sealed_grant": cipher.encrypt(grant_plain),
                "token": token,  # caller MUST only pass over E2EE/local channel, never log
            }

    def list_devices(self) -> list[dict]:
        """List paired devices WITHOUT returning token hashes or session keys."""
        with self._lock:
            data = self._load_devices()
            return [
                {
                    "id": d["id"],
                    "name": d.get("name", "Phone"),
                    "created_at": d.get("created_at"),
                    "last_seen": d.get("last_seen"),
                }
                for d in data["devices"]
            ]

    def verify_token(self, token: str) -> dict | None:
        """Verify bearer token against stored SHA-256 hashes; update last_seen."""
        if not token:
            return None
        want = _hash_token(token)
        with self._lock:
            data = self._load_devices()
            for d in data["devices"]:
                if hmac.compare_digest(d.get("token_hash", ""), want):
                    d["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    self._save_devices(data)
                    return {"id": d["id"], "name": d.get("name", "Phone")}
        return None

    def revoke_device(self, device_id: str) -> bool:
        with self._lock:
            data = self._load_devices()
            before = len(data["devices"])
            data["devices"] = [d for d in data["devices"] if d.get("id") != device_id]
            if len(data["devices"]) == before:
                return False
            self._save_devices(data)
            return True

    def get_session_cipher(self, device_id: str, role: str = "host") -> E2EECipher | None:
        with self._lock:
            data = self._load_devices()
            for d in data["devices"]:
                if d.get("id") == device_id and d.get("session_key_dpapi"):
                    key = secrets._unprotect(d["session_key_dpapi"])
                    return E2EECipher(key, role=role)
        return None
