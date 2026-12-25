from pathlib import Path
from unittest.mock import patch

from PIL import Image

from oziel import config, daemon, eyes, hands, memory, pairing


def test_auto_backup_defaults_off_and_skips_when_disabled():
    import threading
    from oziel.ui import window

    assert config.DEFAULTS["auto_backup"] is False
    dummy = object.__new__(window.Api)
    dummy._cfg_lock = threading.RLock()
    dummy.cfg = {"auto_backup": False}
    called = []
    dummy.backup_now = lambda: (called.append(True) or {"ok": True, "size": 10})
    dummy._auto_backup_async()
    assert called == []


def test_memory_learns_user_and_device_facts_deduped(tmp_path: Path):
    with patch.object(memory, "MEMORY_PATH", tmp_path / "memory.json"), \
         patch.object(memory, "PROFILE_PATH", tmp_path / "profile.json"):
        memory.merge_facts(
            user_facts=["Prefers brief spoken replies", "prefers brief spoken replies"],
            device_facts=["Uses Chrome and Windows Terminal"],
        )
        memory.add("Checked pytest results and sent screenshot.")
        block = memory.prompt_block()
        assert "Prefers brief spoken replies" in block
        assert block.lower().count("prefers brief spoken replies") == 1
        assert "Uses Chrome and Windows Terminal" in block
        assert "Checked pytest results" in block


def test_hub_live_stream_start_and_stop(tmp_path: Path):
    with patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
        auth = pairing.DeviceAuth(devices_path=tmp_path / "devices.json")
        hub = daemon.OzielHub(
            auth=auth,
            audit=daemon.AuditLog(tmp_path / "audit.jsonl"),
            hand=hands.Hands(),
        )
        frames = []
        hub.subscribe_binary(frames.append)
        fake_img = Image.new("RGB", (160, 120), (10, 20, 30))
        with patch.object(eyes, "capture_image", return_value=(fake_img, (0, 0, 160, 120))):
            res = hub.handle_command({"type": "stream.start", "fps": 4, "mode": "fast"})
            assert res["ok"] is True
            import time
            time.sleep(0.35)
            stop_res = hub.handle_command({"type": "stream.stop"})
            assert stop_res["ok"] is True
        assert hub.streaming is False
        assert len(frames) >= 1
        assert frames[0][0] == daemon.FRAME_SCREENSHOT
