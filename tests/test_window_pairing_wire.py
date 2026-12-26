from pathlib import Path
from unittest.mock import patch

from oziel import cloud_sync, daemon, hands, pairing, relay_client, secrets


def test_hub_relay_and_pairing_wire_cleanly(tmp_path: Path):
    mem = {}
    with patch.object(secrets, "get_secret", side_effect=lambda k: mem.get(k)), \
         patch.object(secrets, "set_secret", side_effect=lambda k, v: mem.__setitem__(k, v)), \
         patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
        auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
        audit = daemon.AuditLog(tmp_path / "audit.jsonl")
        h = hands.Hands()
        hub = daemon.OzielHub(auth=auth, audit=audit, hand=h)
        bridge = relay_client.RelayBridge(hub)
        sync = cloud_sync.CloudBlobSync(auth)

        offer = auth.create_pairing_offer()
        assert offer["short_code"]
        assert offer["qr_url"].startswith("https://oziel.vercel.app/pair#")
        assert bridge.ws_url.endswith(f"/v1/ws/{auth.host_fingerprint}?role=host")
        assert sync.relay_http == "https://oziel-relay.oziel-relay.workers.dev"

        # Screenshot broadcast reaches hub binary subscribers
        frames = []
        unsub = hub.subscribe_binary(frames.append)
        hub.publish_screenshot({"window": "screen", "size_kb": 1}, b"\xff\xd8TEST")
        unsub()
        assert frames == [bytes([daemon.FRAME_SCREENSHOT]) + b"\xff\xd8TEST"]


def test_live_events_and_remote_approval_forward_to_hub(tmp_path: Path):
    import threading
    from oziel.ui import window

    with patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
        api = object.__new__(window.Api)
        api.auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
        api.audit = daemon.AuditLog(tmp_path / "audit.jsonl")
        api.hands = hands.Hands()
        api.hub = daemon.OzielHub(auth=api.auth, audit=api.audit, hand=api.hands)
        api._pending = None
        api._pending_lock = threading.Lock()
        api._transcript = []
        api._transcript_lock = threading.Lock()
        api._voice_verified = False
        api._live = None
        api._ui_q = __import__("queue").Queue()

        events = []
        unsub = api.hub.subscribe(events.append)
        try:
            api._on_live_event({"type": "you", "text": "check terminal"})
            api._on_live_event({"type": "oziel", "text": "Looking now."})
            api._on_live_event({"type": "tool_start", "id": "t1", "name": "read_text"})
            api._on_live_event({"type": "tool_done", "id": "t1", "name": "read_text", "ok": True})
            types = [e["type"] for e in events]
            assert types == ["you", "oziel", "tool.start", "tool.done"]

            # Remote approval resolves pending action cleanly
            ran = []
            api._pending = {
                "id": "appr-1",
                "name": "delete",
                "summary": "Delete temp.txt",
                "timer": None,
                "run": lambda: (ran.append(True) or {"ok": True}),
            }
            res = api._on_remote_approval("appr-1", False)
            assert res == {"ok": True, "approved": False}
            assert api._pending is None
            assert ran == []
        finally:
            unsub()
