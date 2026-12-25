import base64
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from oziel import cloud_sync, pairing, secrets


def _make_auth(tmp_path: Path):
    mem = {}
    return mem, pairing.DeviceAuth(devices_path=tmp_path / "devices.json")


class TestCloudBlobSync:
    def test_seal_open_roundtrip_and_tamper_fails(self, tmp_path: Path):
        mem, auth = _make_auth(tmp_path)
        with patch.object(secrets, "get_secret", side_effect=lambda k: mem.get(k)), \
             patch.object(secrets, "set_secret", side_effect=lambda k, v: mem.__setitem__(k, v)):
            key = cloud_sync.derive_backup_key(auth)
            raw = b'{"sessions":[{"ts":"2026-12-25","summary":"opened VS Code"}]}'
            aad = b"/v1/blob/deadbeef00001111/history.json"

            blob = cloud_sync.seal_blob(raw, key, aad=aad)
            assert blob.startswith(cloud_sync.MAGIC)
            assert b"VS Code" not in blob  # never plaintext

            assert cloud_sync.open_blob(blob, key, aad=aad) == raw

            # Wrong AAD fails GCM authentication
            with pytest.raises(Exception):
                cloud_sync.open_blob(blob, key, aad=b"/v1/blob/wrong/history.json")

            # Tampered ciphertext fails GCM authentication
            bad = bytearray(blob)
            bad[-1] ^= 0xFF
            with pytest.raises(Exception):
                cloud_sync.open_blob(bytes(bad), key, aad=aad)

    def test_upload_and_download_use_signed_ed25519_headers(self, tmp_path: Path):
        mem, auth = _make_auth(tmp_path)
        store = {}

        def fake_put(url, data, headers, timeout):
            assert headers["x-oziel-pub"] == auth.host_pubkey_b64
            assert headers["x-oziel-sig"]
            assert b"super secret note" not in data
            store[url] = data
            r = MagicMock()
            r.raise_for_status.return_value = None
            r.json.return_value = {"ok": True, "size": len(data)}
            return r

        def fake_get(url, headers, timeout):
            assert headers["x-oziel-pub"] == auth.host_pubkey_b64
            assert headers["x-oziel-sig"]
            r = MagicMock()
            r.raise_for_status.return_value = None
            r.content = store[url]
            return r

        with patch.object(secrets, "get_secret", side_effect=lambda k: mem.get(k)), \
             patch.object(secrets, "set_secret", side_effect=lambda k, v: mem.__setitem__(k, v)), \
             patch.object(cloud_sync.requests, "put", side_effect=fake_put), \
             patch.object(cloud_sync.requests, "get", side_effect=fake_get):
            sync = cloud_sync.CloudBlobSync(auth, relay_http="https://relay.example")
            payload = {"note": "super secret note", "items": [1, 2, 3]}
            up = sync.upload_json("history.json", payload)
            assert up["ok"] is True
            got = sync.download_json("history.json")
            assert got == payload
