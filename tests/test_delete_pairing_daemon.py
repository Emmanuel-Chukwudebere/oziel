import asyncio
import base64
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import websockets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from oziel import daemon, hands, pairing, secrets


def _make_hands(tmp_path: Path):
    with patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
        return hands.Hands()


class TestSafeDeleteAndUndo:
    def test_rejects_bare_wildcards(self, tmp_path: Path):
        (tmp_path / "keep.txt").write_text("hi")
        h = _make_hands(tmp_path)
        with patch.object(hands, "resolve", return_value=tmp_path):
            for pat in ("*", "*.*", "?", "."):
                res = h.call("delete", {"where": str(tmp_path), "pattern": pat},
                             confirmed=True, can_confirm=True)
                assert res["ok"] is False
        assert (tmp_path / "keep.txt").exists()

    def test_stops_on_ambiguous_partial_name(self, tmp_path: Path):
        (tmp_path / "invoice_jan.pdf").write_text("a")
        (tmp_path / "invoice_feb.pdf").write_text("b")
        h = _make_hands(tmp_path)
        with patch.object(hands, "resolve", return_value=tmp_path), \
             patch.object(hands, "TRASH_DIR", tmp_path / "_trash"):
            res = h.do_delete(str(tmp_path), "invoice", confirmed=True, can_confirm=True)
        assert res["ok"] is False
        assert res["status"] == "ambiguous"
        assert res["count"] == 2
        assert (tmp_path / "invoice_jan.pdf").exists()
        assert (tmp_path / "invoice_feb.pdf").exists()

    def test_blocks_bulk_delete_over_cap(self, tmp_path: Path):
        for i in range(12):
            (tmp_path / f"note_{i}.tmp").write_text(str(i))
        h = _make_hands(tmp_path)
        with patch.object(hands, "resolve", return_value=tmp_path), \
             patch.object(hands, "TRASH_DIR", tmp_path / "_trash"):
            res = h.do_delete(
                str(tmp_path), "*.tmp", allow_glob=True, confirmed=True, can_confirm=True
            )
        assert res["ok"] is False
        assert res["status"] == "bulk_blocked"
        assert len(list(tmp_path.glob("*.tmp"))) == 12

    def test_delete_and_undo_restores_exact_file(self, tmp_path: Path):
        target = tmp_path / "secret_draft.txt"
        target.write_text("important words")
        trash_dir = tmp_path / "_trash"
        h = _make_hands(tmp_path)

        with patch.object(hands, "resolve", return_value=tmp_path), \
             patch.object(hands, "TRASH_DIR", trash_dir), \
             patch.object(hands, "_assert_inside_home", side_effect=lambda p: p.resolve()):
            del_res = h.do_delete(str(tmp_path), "secret_draft.txt", confirmed=True, can_confirm=True)
            assert del_res["ok"] is True
            assert del_res["deleted"] == 1
            assert not target.exists()

            listed = h.do_list_trash()
            assert len(listed["batches"]) == 1
            assert listed["batches"][0]["batch_id"] == del_res["batch_id"]

            undo_res = h.do_undo_delete()
            assert undo_res["ok"] is True
            assert undo_res["restored"] == 1
            assert target.exists()
            assert target.read_text() == "important words"

    def test_undo_never_overwrites_new_file(self, tmp_path: Path):
        target = tmp_path / "doc.txt"
        target.write_text("original")
        trash_dir = tmp_path / "_trash"
        h = _make_hands(tmp_path)

        with patch.object(hands, "resolve", return_value=tmp_path), \
             patch.object(hands, "TRASH_DIR", trash_dir), \
             patch.object(hands, "_assert_inside_home", side_effect=lambda p: p.resolve()):
            h.do_delete(str(tmp_path), "doc.txt", confirmed=True, can_confirm=True)
            target.write_text("newer")
            undo_res = h.do_undo_delete()
            assert undo_res["ok"] is True
            assert target.read_text() == "newer"
            restored_copy = tmp_path / "doc_restored.txt"
            assert restored_copy.exists()
            assert restored_copy.read_text() == "original"


class TestPairingAndE2EE:
    def _mock_store(self):
        mem = {}
        return mem

    def test_qr_sas_match_and_e2ee_anti_replay(self, tmp_path: Path):
        mem = {}
        with patch.object(secrets, "get_secret", side_effect=lambda k: mem.get(k)), \
             patch.object(secrets, "set_secret", side_effect=lambda k, v: mem.__setitem__(k, v)), \
             patch.object(secrets, "_protect", side_effect=lambda b: base64.b64encode(b).decode()), \
             patch.object(secrets, "_unprotect", side_effect=lambda s: base64.b64decode(s)):
            auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
            offer = auth.create_pairing_offer(web_url="https://oziel.vercel.app")
            assert offer["qr_url"].startswith("https://oziel.vercel.app/pair#")

            client_priv = X25519PrivateKey.generate()
            client_pub_raw = client_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            init = auth.initiate_pairing(
                offer["pairing_id"],
                offer["short_code"],
                pairing._b64u(client_pub_raw),
                device_name="Pixel Web",
            )
            assert init["ok"] is True

            # Client independently derives the exact same SAS + session key
            host_eph_raw = pairing._b64u_decode(offer["payload"]["eph"])
            shared = client_priv.exchange(pairing.X25519PublicKey.from_public_bytes(host_eph_raw))
            client_sas, client_key = pairing._derive_sas_and_key(
                shared, host_eph_raw, client_pub_raw, offer["pairing_id"]
            )
            assert client_sas == init["sas"]

            approved = auth.approve_pairing(offer["pairing_id"])
            assert approved["ok"] is True

            # Client decrypts the sealed grant & verifies anti-replay
            client_rx = pairing.E2EECipher(client_key, role="client")
            plain = client_rx.decrypt(approved["sealed_grant"])
            grant = json.loads(plain.decode())
            assert grant["token"] == approved["token"]
            with pytest.raises(ValueError, match="replayed"):
                client_rx.decrypt(approved["sealed_grant"])

            # Verify token works, then revoke cuts it off immediately
            assert auth.verify_token(approved["token"])["name"] == "Pixel Web"
            assert auth.list_devices()[0]["id"] == approved["device_id"]
            assert "token_hash" not in auth.list_devices()[0]
            assert auth.revoke_device(approved["device_id"]) is True
            assert auth.verify_token(approved["token"]) is None

    def test_wrong_pairing_code_locks_after_3_tries(self, tmp_path: Path):
        mem = {}
        with patch.object(secrets, "get_secret", side_effect=lambda k: mem.get(k)), \
             patch.object(secrets, "set_secret", side_effect=lambda k, v: mem.__setitem__(k, v)):
            auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
            offer = auth.create_pairing_offer()
            pub = pairing._b64u(X25519PrivateKey.generate().public_key().public_bytes(
                encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
            ))
            for _ in range(3):
                res = auth.initiate_pairing(offer["pairing_id"], "WRONG123", pub)
                assert res["ok"] is False
            res4 = auth.initiate_pairing(offer["pairing_id"], offer["short_code"], pub)
            assert res4["ok"] is False


class TestDaemonReplayAndAuth:
    def test_ws_auth_replay_and_screenshot_binary(self, tmp_path: Path):
        mem = {}

        async def _run():
            with patch.object(secrets, "get_secret", side_effect=lambda k: mem.get(k)), \
                 patch.object(secrets, "set_secret", side_effect=lambda k, v: mem.__setitem__(k, v)), \
                 patch.object(secrets, "_protect", side_effect=lambda b: base64.b64encode(b).decode()), \
                 patch.object(secrets, "_unprotect", side_effect=lambda s: base64.b64decode(s)):
                auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
                offer = auth.create_pairing_offer()
                pub = pairing._b64u(X25519PrivateKey.generate().public_key().public_bytes(
                    encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
                ))
                auth.initiate_pairing(offer["pairing_id"], offer["short_code"], pub, "WebPhone")
                token = auth.approve_pairing(offer["pairing_id"])["token"]

                hub = daemon.OzielHub(
                    auth=auth,
                    audit=daemon.AuditLog(tmp_path / "audit.jsonl"),
                    hand=_make_hands(tmp_path),
                )
                hub.publish({"type": "notice", "text": "missed-1"})
                hub.publish({"type": "notice", "text": "missed-2"})

                srv = daemon.LocalDaemonServer(hub, port=0)
                port = await srv.start()
                try:
                    # Bad token is rejected
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as bad_ws:
                        await bad_ws.send(json.dumps({"type": "auth", "token": "bad"}))
                        with pytest.raises(websockets.exceptions.ConnectionClosed):
                            await bad_ws.recv()

                    # Valid token receives welcome + missed events + live screenshot binary frame
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                        await ws.send(json.dumps({"type": "auth", "token": token, "last_seq": 1}))
                        welcome = json.loads(await ws.recv())
                        assert welcome["type"] == "welcome"
                        assert [m["text"] for m in welcome["missed"]] == ["missed-2"]

                        hub.publish_screenshot({"window": "screen", "size_kb": 1}, b"\xff\xd8FAKEJPEG")
                        meta = json.loads(await ws.recv())
                        blob = await ws.recv()
                        assert meta["type"] == "eyes.frame_meta"
                        assert isinstance(blob, bytes)
                        assert blob[0] == daemon.FRAME_SCREENSHOT
                        assert blob[1:] == b"\xff\xd8FAKEJPEG"

                        await ws.send(json.dumps({"type": "ping"}))
                        pong = json.loads(await ws.recv())
                        assert pong["type"] == "pong"
                finally:
                    await srv.stop()

        asyncio.run(_run())
