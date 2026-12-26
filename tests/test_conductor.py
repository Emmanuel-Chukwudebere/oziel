import sys
import time

from oziel import conductor


def test_conductor_runs_session_reads_output_and_finishes():
    events = []
    c = conductor.SessionConductor(on_event=events.append)
    cmd = f'"{sys.executable}" -c "print(\'hello from conducted session\')"'
    started = c.start_session(cmd)
    assert started["ok"] is True
    sid = started["session_id"]

    deadline = time.time() + 5.0
    snap = c.get_session(sid)
    while snap and snap["status"] == "running" and time.time() < deadline:
        time.sleep(0.05)
        snap = c.get_session(sid)

    assert snap is not None
    assert snap["status"] == "done"
    assert snap["exit_code"] == 0
    assert any("hello from conducted session" in ln for ln in snap["tail"])
    assert any(e.get("status") == "done" for e in events)


def test_conductor_human_input_wins_arbitration():
    events = []
    c = conductor.SessionConductor(on_event=events.append)
    cmd = f'"{sys.executable}" -c "import sys; print(\'ready?\', flush=True); line=sys.stdin.readline(); print(\'got:\'+line.strip(), flush=True)"'
    started = c.start_session(cmd)
    sid = started["session_id"]
    time.sleep(0.25)

    # Human takes control -> Oziel input must be refused
    y = c.yield_to_human(sid)
    assert y["human_control"] is True
    blocked = c.send_input(sid, "hello")
    assert blocked["ok"] is False
    assert blocked["status"] == "human_control"

    # Resume Oziel -> input lands cleanly
    r = c.take_over(sid)
    assert r["human_control"] is False
    sent = c.send_input(sid, "ship it")
    assert sent["ok"] is True

    deadline = time.time() + 5.0
    snap = c.get_session(sid)
    while snap and snap["status"] == "running" and time.time() < deadline:
        time.sleep(0.05)
        snap = c.get_session(sid)

    assert snap is not None
    assert any("got:ship it" in ln for ln in snap["tail"])


def test_conductor_discovers_and_reads_external_terminal_windows():
    from unittest.mock import patch
    from PIL import Image
    from oziel import eyes, secrets

    c = conductor.SessionConductor()
    fake_ext = [{
        "session_id": "win_12345",
        "command": "Windows Terminal - AGY",
        "cwd": "",
        "status": "running",
        "human_control": True,
        "external": True,
        "hwnd": 12345,
        "pid": 999,
        "exit_code": None,
        "elapsed_s": 0.0,
        "tail": ["External window (PID 999)"],
    }]
    with patch.object(c, "discover_external_sessions", return_value=fake_ext):
        listed = c.list_sessions()
        assert any(s["session_id"] == "win_12345" for s in listed)

    fake_img = Image.new("RGB", (320, 200), (12, 12, 12))
    with patch.object(secrets, "get_gemini_key", return_value="fake-key"), \
         patch.object(eyes, "capture_image", return_value=(fake_img, (0, 0, 320, 200))), \
         patch.object(eyes, "describe", return_value="Running pytest\n135 passed"):
        read = c.read_output("win_12345", tail=10)
    assert read["ok"] is True
    assert read["source"] == "vision"
    assert "135 passed" in "\n".join(read["tail"])
