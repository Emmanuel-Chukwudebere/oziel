import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import websockets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from oziel import daemon, hands, pairing, relay_client, secrets


def test_relay_bridge_connects_and_replies_e2ee(tmp_path: Path):
    mem = {}

    async def _run():
        import base64
        with patch.object(secrets, "get_secret", side_effect=lambda k: mem.get(k)), \
             patch.object(secrets, "set_secret", side_effect=lambda k, v: mem.__setitem__(k, v)), \
             patch.object(secrets, "_protect", side_effect=lambda b: base64.b64encode(b).decode()), \
             patch.object(secrets, "_unprotect", side_effect=lambda s: base64.b64decode(s)), \
             patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
            auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
            offer = auth.create_pairing_offer()
            c_priv = X25519PrivateKey.generate()
            c_pub = c_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            auth.initiate_pairing(offer["pairing_id"], offer["short_code"], pairing._b64u(c_pub), "Phone")
            approved = auth.approve_pairing(offer["pairing_id"])
            host_eph = pairing._b64u_decode(offer["payload"]["eph"])
            shared = c_priv.exchange(pairing.X25519PublicKey.from_public_bytes(host_eph))
            _sas, sess_key = pairing._derive_sas_and_key(shared, host_eph, c_pub, offer["pairing_id"])
            client_cipher = pairing.E2EECipher(sess_key, role="client")

            hub = daemon.OzielHub(
                auth=auth,
                audit=daemon.AuditLog(tmp_path / "audit.jsonl"),
                hand=hands.Hands(),
            )
            got_reply = {}
            got_pcm = []
            hub.subscribe_pcm_up(got_pcm.append)
            got_approvals = []
            hub.set_handlers(on_approval=lambda rid, ok: (got_approvals.append((rid, ok)) or {"ok": True}))

            async def fake_relay(ws):
                # Relay receives initial host_online announcement
                announce = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert announce["type"] == "relay.host_online"
                # Relay sends encrypted ping from phone to host
                env = client_cipher.encrypt(json.dumps({"type": "ping"}).encode("utf-8"))
                await ws.send(json.dumps(env))
                raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                pt = client_cipher.decrypt(json.loads(raw))
                got_reply.update(json.loads(pt.decode("utf-8")))

                # Relay sends binary 0x01 PCM uplink frame from phone mic
                await ws.send(bytes([daemon.FRAME_PCM_UP]) + b"\x01\x02\x03\x04")

                # Relay sends encrypted approval.respond from phone Approval Card
                env2 = client_cipher.encrypt(
                    json.dumps({"type": "approval.respond", "id": "req-1", "approved": True}).encode("utf-8")
                )
                await ws.send(json.dumps(env2))
                await asyncio.wait_for(ws.recv(), timeout=3.0)

            async with websockets.serve(fake_relay, "127.0.0.1", 0) as srv:
                port = srv.sockets[0].getsockname()[1]
                bridge = relay_client.RelayBridge(
                    hub,
                    relay_url=f"ws://127.0.0.1:{port}",
                    device_id=approved["device_id"],
                )
                await bridge._connect_once()
                assert got_reply["type"] == "pong"
                assert got_pcm == [b"\x01\x02\x03\x04"]
                assert got_approvals == [("req-1", True)]

    asyncio.run(_run())


def test_live_session_feed_pcm_and_on_audio_hook():
    import threading
    from oziel import live

    received = []
    sess = live.LiveSession("fake-key", "sys", lambda _e: None, on_audio=received.append)
    # Before loop starts, feed_pcm safely returns False
    assert sess.feed_pcm(b"\x00\x01") is False

    # Simulate live loop accepting injected remote PCM
    loop = asyncio.new_event_loop()
    injected = []
    sess._loop = loop
    sess._enqueue_fn = injected.append
    sess._thread = threading.Thread(target=loop.run_forever, daemon=True)
    sess._thread.start()
    try:
        assert sess.feed_pcm(b"\x10\x20\x30\x40") is True
        import time
        time.sleep(0.05)
        assert injected == [b"\x10\x20\x30\x40"]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        sess._thread.join(timeout=2.0)
        loop.close()


def test_local_audio_mute_and_screenshot_b64_fallback(tmp_path: Path):
    from oziel import live

    sess = live.LiveSession("fake-key", "sys", lambda _e: None)
    assert sess._local_audio is True
    sess.set_local_audio(False)
    assert sess._local_audio is False
    sess.set_local_audio(True)
    assert sess._local_audio is True

    with patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
        auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
        hub = daemon.OzielHub(
            auth=auth,
            audit=daemon.AuditLog(tmp_path / "audit.jsonl"),
            hand=hands.Hands(),
        )
        owners = []
        hub.set_handlers(on_audio_owner=owners.append)
        hub.handle_command({"type": "audio.claim"}, source="relay:phone1")
        assert owners == ["relay:phone1"]

        events = []
        bins = []
        hub.subscribe(events.append)
        hub.subscribe_binary(bins.append)
        hub.publish_screenshot({"window": "screen", "size_kb": 1}, b"\xff\xd8ABC")
        assert bins == [bytes([daemon.FRAME_SCREENSHOT]) + b"\xff\xd8ABC"]
        assert events[-1]["type"] == "eyes.frame_meta"
        assert events[-1].get("image_b64")
