"""Blind encrypted cloud blob backup (Cloudflare R2 via oziel-relay).

The laptop remains authoritative for history, memory, audit logs, and settings,
while periodic snapshots are sealed locally with AES-256-GCM before upload so
history survives laptop loss/replacement — with zero plaintext ever reaching
the server and zero email/password accounts.

Blob wire format:
  [4 bytes magic: b"OZB1"] [12 bytes random nonce] [AES-256-GCM ciphertext + tag]
"""
import hashlib
import json
import os
import time
from typing import Any

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from oziel import pairing

MAGIC = b"OZB1"
NONCE_LEN = 12
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
DEFAULT_RELAY_HTTP = "https://oziel-relay.oziel-relay.workers.dev"


def derive_backup_key(auth: pairing.DeviceAuth) -> bytes:
    """Derive a dedicated 256-bit backup key from the DPAPI-sealed Ed25519 key."""
    priv = auth._ensure_host_key()
    raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"oziel-r2-backup-salt-v1",
        info=b"oziel-cloud-blob-v1",
    ).derive(raw)


def seal_blob(plaintext: bytes, key: bytes, aad: bytes = b"") -> bytes:
    """Encrypt bytes into an opaque OZB1 AES-256-GCM blob."""
    if len(key) != 32:
        raise ValueError("backup key must be 32 bytes")
    nonce = os.urandom(NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad or None)
    return MAGIC + nonce + ct


def open_blob(blob: bytes, key: bytes, aad: bytes = b"") -> bytes:
    """Verify and decrypt an OZB1 blob; raises on wrong key or tampering."""
    if len(key) != 32:
        raise ValueError("backup key must be 32 bytes")
    if len(blob) < len(MAGIC) + NONCE_LEN + 16 or blob[:4] != MAGIC:
        raise ValueError("invalid OZB1 blob header")
    nonce = blob[4:4 + NONCE_LEN]
    ct = blob[4 + NONCE_LEN:]
    return AESGCM(key).decrypt(nonce, ct, aad or None)


def sign_headers(
    auth: pairing.DeviceAuth,
    method: str,
    path: str,
    body: bytes = b"",
    ts: int | None = None,
) -> dict[str, str]:
    """Generate Ed25519 authentication headers verified by the relay Worker."""
    stamp = str(int(time.time()) if ts is None else int(ts))
    digest = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256
    canonical = f"{method.upper()}\n{path}\n{stamp}\n{digest}".encode("utf-8")
    return {
        "x-oziel-pub": auth.host_pubkey_b64,
        "x-oziel-ts": stamp,
        "x-oziel-sig": auth.sign(canonical),
        "x-oziel-sha256": digest,
    }


class CloudBlobSync:
    """Upload/download encrypted backup snapshots to/from Cloudflare R2."""

    def __init__(self, auth: pairing.DeviceAuth, relay_http: str = DEFAULT_RELAY_HTTP):
        self.auth = auth
        self.relay_http = relay_http.rstrip("/")

    def upload_json(self, blob_name: str, payload: Any) -> dict:
        key = derive_backup_key(self.auth)
        host_id = self.auth.host_fingerprint
        path = f"/v1/blob/{host_id}/{blob_name}"
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        sealed = seal_blob(raw, key, aad=path.encode("utf-8"))
        headers = {
            **sign_headers(self.auth, "PUT", path, sealed),
            "Content-Type": "application/octet-stream",
            "User-Agent": "Oziel-Client/1.0",
        }
        r = requests.put(self.relay_http + path, data=sealed, headers=headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def download_json(self, blob_name: str) -> Any:
        key = derive_backup_key(self.auth)
        host_id = self.auth.host_fingerprint
        path = f"/v1/blob/{host_id}/{blob_name}"
        headers = {**sign_headers(self.auth, "GET", path), "User-Agent": "Oziel-Client/1.0"}
        r = requests.get(self.relay_http + path, headers=headers, timeout=30)
        r.raise_for_status()
        plain = open_blob(r.content, key, aad=path.encode("utf-8"))
        return json.loads(plain.decode("utf-8"))

    def list_blobs(self) -> list[dict]:
        host_id = self.auth.host_fingerprint
        path = f"/v1/blob/{host_id}"
        headers = {**sign_headers(self.auth, "GET", path), "User-Agent": "Oziel-Client/1.0"}
        r = requests.get(self.relay_http + path, headers=headers, timeout=20)
        r.raise_for_status()
        return list(r.json().get("blobs", []))
