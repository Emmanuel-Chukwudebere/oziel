import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from oziel import eyes, hands, live, memory, usage
from oziel.providers import gemini, models


class TestModelsAndMetering:
    def test_single_source_of_truth(self):
        assert live.MODEL == models.LIVE_MODEL
        assert eyes.VISION_MODEL == models.VISION_MODEL
        assert gemini.CHAT_MODEL == models.CHAT_MODEL
        assert gemini.TTS_MODEL == models.TTS_MODEL
        assert (usage.COST_PER_TOKEN_IN, usage.COST_PER_TOKEN_OUT) == models.live_pricing()
        assert memory.models.MEMORY_MODEL == models.MEMORY_MODEL


class TestEyesGeometryAndExport:
    def test_norm_to_screen_primary_and_offset_monitor(self):
        assert eyes.norm_to_screen(500, 500, (0, 0, 1920, 1080)) == (960, 540)
        assert eyes.norm_to_screen(0, 1000, (-1920, 100, 1920, 1080)) == (-1920, 1180)
        # Clamp out-of-bounds values cleanly
        assert eyes.norm_to_screen(-50, 1200, (100, 200, 1000, 500)) == (100, 700)

    def test_annotate_marks_draws_overlays(self):
        img = Image.new("RGB", (400, 300), (20, 24, 30))
        marked = eyes.annotate_marks(img, (100, 100, 400, 300), [
            (150, 150, 250, 200, "Send"),
            (300, 220, 380, 260, "Cancel"),
        ])
        assert marked.size == img.size
        assert marked.tobytes() != img.tobytes()

    def test_save_png_avoids_overwrite(self, tmp_path: Path):
        img = Image.new("RGB", (64, 48), (12, 34, 56))
        p1 = eyes.save_png(img, tmp_path, prefix="Shot")
        p2 = eyes.save_png(img, tmp_path, prefix="Shot")
        assert p1.exists() and p2.exists()
        assert p1 != p2

    def test_locate_target_parses_json_and_maps_pixels(self):
        with patch.object(
            eyes,
            "_vision_call",
            return_value='```json\n{"found": true, "x": 250, "y": 500, "label": "Send", "confidence": 0.94}\n```',
        ):
            res = eyes.locate_target(b"jpg", "Send button", (100, 200, 1000, 600), "fake-key")
        assert res["found"] is True
        assert res["x"] == 350
        assert res["y"] == 500
        assert res["label"] == "Send"
        assert res["confidence"] == pytest.approx(0.94)

    def test_locate_target_handles_not_found(self):
        with patch.object(eyes, "_vision_call", return_value='{"found": false, "reason": "obscured"}'):
            res = eyes.locate_target(b"jpg", "Hidden", (0, 0, 800, 600), "fake-key")
        assert res["found"] is False
        assert "obscured" in res["reason"]


class TestScreenshotAndVisionClick:
    def _make_hands(self, **kwargs):
        with patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
            return hands.Hands(**kwargs)

    def test_take_screenshot_saves_copies_and_sends(self, tmp_path: Path):
        sent = []
        h = self._make_hands(on_screenshot=lambda meta, data: sent.append((meta, data)))
        fake_img = Image.new("RGB", (320, 240), (10, 20, 30))
        with patch.object(eyes, "capture_image", return_value=(fake_img, (0, 0, 320, 240))), \
             patch.object(hands, "_known", return_value=tmp_path), \
             patch.object(hands.keys, "copy_image_dib") as mock_copy:
            res = h.do_take_screenshot(save=True, copy=True, send_to_phone=True, mode="fast")

        assert res["ok"] is True
        assert Path(res["path"]).exists()
        assert res["copied"] is True
        mock_copy.assert_called_once()
        assert res["sent_to_phone"] is True
        assert len(sent) == 1
        assert sent[0][0]["mime"] == "image/jpeg"
        assert len(sent[0][1]) > 0

    def test_click_at_gates_risky_visual_label(self):
        h = self._make_hands()
        fake_img = Image.new("RGB", (200, 200), (0, 0, 0))
        with patch.object(h, "_gemini_key", return_value="fake-key"), \
             patch.object(eyes, "screenshot_with_rect", return_value=(b"jpg", fake_img, (0, 0, 200, 200))), \
             patch.object(eyes, "locate_target", return_value={"found": True, "x": 50, "y": 50, "label": "Pay Now", "confidence": 0.9}), \
             patch.object(hands.keys, "click_at") as mock_click:
            res = h.do_click_at(target="the orange button", can_confirm=True)

        assert res["ok"] is False
        assert res["status"] == "needs_go_phrase"
        mock_click.assert_not_called()

    def test_click_at_direct_coords(self):
        h = self._make_hands()
        with patch.object(hands.keys, "click_at") as mock_click:
            res = h.do_click_at(x=420, y=310, button="double")
        assert res["ok"] is True
        assert res["source"] == "coords"
        mock_click.assert_called_once_with(420, 310, button="double")


class TestParallelAndChainExecution:
    def _make_hands(self, **kwargs):
        with patch.object(hands._Apps, "_refresh", lambda self: self.ready.set()):
            return hands.Hands(**kwargs)

    def test_chain_runs_independent_steps_in_parallel(self):
        h = self._make_hands()
        barrier = threading.Barrier(2, timeout=2.0)

        def fake_call(name, args, confirmed=False, can_confirm=False):
            if name in ("a", "b"):
                barrier.wait()  # only succeeds if BOTH run concurrently
                return {"ok": True, "tool": name}
            return {"ok": True, "tool": name}

        with patch.object(h, "call", side_effect=fake_call):
            res = h.do_run_chain([
                {"id": "s1", "tool": "a", "args": {}},
                {"id": "s2", "tool": "b", "args": {}},
                {"id": "s3", "tool": "c", "args": {}, "depends_on": ["s1", "s2"]},
            ])

        assert res["ok"] is True
        assert set(res["waves"][0]) == {"s1", "s2"}
        assert res["waves"][1] == ["s3"]

    def test_chain_skips_dependent_step_on_failure(self):
        h = self._make_hands()
        ran = []

        def fake_call(name, args, confirmed=False, can_confirm=False):
            ran.append(name)
            if name == "fail":
                return {"ok": False, "error": "boom"}
            return {"ok": True}

        with patch.object(h, "call", side_effect=fake_call):
            res = h.do_run_chain([
                {"id": "s1", "tool": "fail", "args": {}, "on_error": "continue"},
                {"id": "s2", "tool": "after", "args": {}, "depends_on": ["s1"]},
            ])

        assert res["ok"] is False
        assert "after" not in ran
        assert res["results"]["s2"]["skipped"] is True

    def test_chain_pauses_on_needs_go_phrase(self):
        h = self._make_hands()
        ran = []

        def fake_call(name, args, confirmed=False, can_confirm=False):
            ran.append(name)
            if name == "delete":
                return {"ok": False, "status": "needs_go_phrase", "summary": "delete file"}
            return {"ok": True}

        with patch.object(h, "call", side_effect=fake_call):
            res = h.do_run_chain([
                {"id": "s1", "tool": "delete", "args": {}},
                {"id": "s2", "tool": "after", "args": {}, "depends_on": ["s1"]},
            ], can_confirm=True)

        assert res["ok"] is False
        assert res["status"] == "needs_go_phrase"
        assert res["paused_at"] == "s1"
        assert "after" not in ran

    def test_chain_rejects_cycles(self):
        h = self._make_hands()
        with pytest.raises(ValueError, match="circular"):
            h.do_run_chain([
                {"id": "a", "tool": "status", "args": {}, "depends_on": ["b"]},
                {"id": "b", "tool": "status", "args": {}, "depends_on": ["a"]},
            ])

    def test_ui_tools_sets_stay_consistent(self):
        assert "click_at" in live.UI_TOOLS
        assert "scroll" in live.UI_TOOLS
        assert "click_at" in hands._UI_EXCLUSIVE
        assert "run_chain" not in live.UI_TOOLS
        assert "take_screenshot" not in live.UI_TOOLS

    def test_chain_accepts_args_json_for_gemini_live_schema(self):
        h = self._make_hands()
        seen = []

        def fake_call(name, args, confirmed=False, can_confirm=False):
            seen.append((name, args))
            return {"ok": True}

        with patch.object(h, "call", side_effect=fake_call):
            res = h.do_run_chain([
                {"id": "s1", "tool": "click", "args_json": '{"into": "chrome", "target": "Oziel"}'},
            ])
        assert res["ok"] is True
        assert seen == [("click", {"into": "chrome", "target": "Oziel"})]

    def test_read_text_falls_back_to_vision_when_uia_empty(self):
        h = self._make_hands()
        fake_img = Image.new("RGB", (320, 200), (15, 15, 15))
        with patch.object(h, "_target", return_value=(123, "Windows Terminal")), \
             patch.object(h, "_gemini_key", return_value="fake-key"), \
             patch.object(hands, "_com"), \
             patch.object(hands.touch, "uia", return_value=object()), \
             patch.object(hands.touch, "controls", return_value=[]), \
             patch.object(hands, "_front", return_value=999), \
             patch.object(eyes, "capture_image", return_value=(fake_img, (0, 0, 320, 200))), \
             patch.object(eyes, "describe", return_value="Running pytest -q: 119 passed"):
            res = h.do_read_text(into="Windows Terminal")

        assert res["ok"] is True
        assert res["source"] == "vision"
        assert "119 passed" in res["text"]

    def test_open_app_reuses_existing_window_without_spawning_explorer(self):
        h = self._make_hands()
        with patch.object(hands, "_find_window", return_value=(456, "Google Chrome", "chrome")), \
             patch.object(hands.keys, "focus", return_value=True) as mock_focus, \
             patch.object(hands.os, "startfile") as mock_start:
            res = h.do_open_app("chrome")
        assert res["ok"] is True
        assert res["already_open"] is True
        mock_focus.assert_called_once_with(456)
        mock_start.assert_not_called()

    def test_send_image_pastes_real_image_not_path(self, tmp_path: Path):
        h = self._make_hands()
        img_file = tmp_path / "shot.png"
        Image.new("RGB", (64, 48), (10, 20, 30)).save(img_file, "PNG")
        with patch.object(h, "_target", return_value=(789, "WhatsApp")), \
             patch.object(hands, "resolve", return_value=img_file), \
             patch.object(hands.keys, "copy_image_dib") as mock_dib, \
             patch.object(hands.keys, "focus", return_value=True), \
             patch.object(hands.touch, "keys_into", return_value=True) as mock_keys, \
             patch.object(hands.touch, "type_into") as mock_type, \
             patch.object(hands.time, "sleep"):
            res = h.do_send_image(into="WhatsApp", path=str(img_file), submit=True)

        assert res["ok"] is True
        assert res["pasted"] is True
        assert res["sent"] is True
        mock_dib.assert_called_once()
        mock_type.assert_not_called()
        assert (789, 0x11, 0x56) == mock_keys.call_args_list[0].args
        assert (789, 0x0D) == mock_keys.call_args_list[1].args

    def test_read_text_falls_back_to_vision_on_empty_or_short_terminal_uia(self):
        h = self._make_hands()
        fake_img = Image.new("RGB", (320, 200), (15, 15, 15))
        # Empty string from UIA must still trigger vision fallback
        with patch.object(h, "_target", return_value=(123, "Windows Terminal")), \
             patch.object(h, "_gemini_key", return_value="fake-key"), \
             patch.object(hands, "_com"), \
             patch.object(hands.touch, "uia", return_value=object()), \
             patch.object(hands.touch, "controls", return_value=[(object(), "document", "doc")]), \
             patch.object(hands.touch, "value", return_value="   "), \
             patch.object(hands, "_front", return_value=123), \
             patch.object(eyes, "capture_image", return_value=(fake_img, (0, 0, 320, 200))), \
             patch.object(eyes, "describe", return_value="pytest: 132 passed"):
            res = h.do_read_text(into="Windows Terminal")
        assert res["ok"] is True
        assert res["source"] == "vision"
        assert "132 passed" in res["text"]

        # Short title-like text on a terminal must also trigger vision fallback
        with patch.object(h, "_target", return_value=(123, "Windows Terminal")), \
             patch.object(h, "_gemini_key", return_value="fake-key"), \
             patch.object(hands, "_com"), \
             patch.object(hands.touch, "uia", return_value=object()), \
             patch.object(hands.touch, "controls", return_value=[(object(), "document", "doc")]), \
             patch.object(hands.touch, "value", return_value="PowerShell"), \
             patch.object(hands, "_front", return_value=123), \
             patch.object(eyes, "capture_image", return_value=(fake_img, (0, 0, 320, 200))), \
             patch.object(eyes, "describe", return_value="Agent is running tests"):
            res2 = h.do_read_text(into="Windows Terminal")
        assert res2["ok"] is True
        assert res2["source"] == "vision"
        assert "Agent is running tests" in res2["text"]

    def test_run_chain_parses_string_steps_args_and_empty_args_json(self):
        import json
        h = self._make_hands()
        seen = []

        def fake_call(name, args, confirmed=False, can_confirm=False):
            seen.append((name, args))
            return {"ok": True, "tool": name}

        steps_str = json.dumps([
            {"id": "s1", "tool": "status", "args_json": ""},
            {"id": "s2", "tool": "look", "args": '{"mode":"sharp"}', "depends_on": "s1"},
        ])
        with patch.object(h, "call", side_effect=fake_call):
            res = h.do_run_chain(steps_str)
        assert res["ok"] is True
        assert seen == [("status", {}), ("look", {"mode": "sharp"})]

    def test_conductor_voice_tools_start_list_read_stop(self):
        import sys
        from oziel import conductor
        cond = conductor.SessionConductor()
        h = self._make_hands(conductor=cond)

        # Non-read-only command must gate without confirm
        gated = h.call("session_start", {"command": "Remove-Item foo"}, can_confirm=True)
        assert gated["ok"] is False
        assert gated["status"] == "needs_go_phrase"

        cmd = f'"{sys.executable}" -c "print(\'hello from conductor\')"'
        started = h.call("session_start", {"command": cmd}, confirmed=True)
        assert started["ok"] is True
        sid = started["session_id"]
        time.sleep(0.5)

        listed = h.call("session_list", {})
        assert listed["ok"] is True
        assert any(s["session_id"] == sid for s in listed["sessions"])

        read = h.call("session_read", {"session_id": sid, "tail": 10})
        assert read["ok"] is True
        assert any("hello from conductor" in ln for ln in read["tail"])

        stopped = h.call("session_stop", {"session_id": sid})
        assert stopped["ok"] is True

