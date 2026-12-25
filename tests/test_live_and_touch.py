"""Tests for lazy UIA import (F-07) and non-blocking LiveSession tools (F-03)."""
import asyncio
import json
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import websockets

from oziel import live


def test_import_oziel_hands_is_fast_and_touch_lazy():
    """F-07: importing oziel.hands must not eagerly invoke COM GetModule (~18s)."""
    code = (
        "import time;"
        "t0 = time.perf_counter();"
        "from oziel import hands, touch;"
        "dt = time.perf_counter() - t0;"
        "assert touch._U is None, 'UIAutomation loaded eagerly at import time';"
        "print(f'{dt:.3f}')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    elapsed = float(proc.stdout.strip())
    assert elapsed < 3.0, f"import oziel.hands took {elapsed:.2f}s (expected < 3.0s)"


class _DummyStream:
    def __init__(self, *args, **kwargs):
        self.latency = 0.0

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass


def _run_mock_live_test(tool_fn, client_steps):
    """Run LiveSession against an in-process mock WS server with dummy audio."""
    events = []
    events_lock = threading.Lock()
    tool_responses = []

    def on_event(evt):
        with events_lock:
            events.append((time.monotonic(), evt))

    async def server_main():
        done = asyncio.Event()

        async def handler(ws):
            _setup = json.loads(await ws.recv())
            await ws.send(json.dumps({"setupComplete": {}}))

            async def reader():
                async for raw in ws:
                    msg = json.loads(raw)
                    if "toolResponse" in msg:
                        tool_responses.append(msg["toolResponse"])
                        done.set()

            r = asyncio.create_task(reader())
            await client_steps(ws, done)
            r.cancel()
            try:
                await r
            except asyncio.CancelledError:
                pass

        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}"
            with patch.object(live, "WS_URL", url), \
                 patch.object(live.sd, "RawInputStream", _DummyStream), \
                 patch.object(live.sd, "RawOutputStream", _DummyStream):
                sess = live.LiveSession(
                    api_key="test-key",
                    system="test",
                    on_event=on_event,
                    on_tool=tool_fn,
                )
                sess.start()
                await asyncio.wait_for(done.wait(), timeout=5.0)
                await asyncio.sleep(0.05)
                sess.stop()
                sess.join(3.0)
                return sess

    sess = asyncio.run(server_main())
    return sess, events, tool_responses


def test_receiver_does_not_block_on_slow_tool():
    """F-03: interrupted & transcript events must arrive while a slow tool runs."""
    tool_finished_at = []

    def slow_tool(name, args):
        time.sleep(0.45)
        tool_finished_at.append(time.monotonic())
        return {"ok": True, "name": name}

    async def script(ws, done):
        await ws.send(json.dumps({
            "toolCall": {"functionCalls": [{"id": "c1", "name": "slow_op", "args": {}}]}
        }))
        await asyncio.sleep(0.05)
        await ws.send(json.dumps({"serverContent": {"interrupted": True}}))
        await ws.send(json.dumps({"serverContent": {"inputTranscription": {"text": "stop!"}}}))
        await asyncio.wait_for(done.wait(), timeout=4.0)

    _sess, events, responses = _run_mock_live_test(slow_tool, script)

    interrupted_times = [t for t, e in events if e.get("type") == "interrupted"]
    you_times = [t for t, e in events if e.get("type") == "you"]
    starts = [e for _t, e in events if e.get("type") == "tool_start"]
    dones = [e for _t, e in events if e.get("type") == "tool_done"]

    assert tool_finished_at, "tool never finished"
    assert interrupted_times and interrupted_times[0] < tool_finished_at[0], (
        "interrupted event was blocked behind slow tool execution!"
    )
    assert you_times and you_times[0] < tool_finished_at[0], (
        "transcription event was blocked behind slow tool execution!"
    )
    assert starts and starts[0]["id"] == "c1" and starts[0]["name"] == "slow_op"
    assert dones and dones[0]["id"] == "c1" and dones[0]["ok"] is True
    assert responses[0]["functionResponses"][0]["response"] == {"ok": True, "name": "slow_op"}


def test_abort_tools_cancels_inflight_tool_task():
    """F-03: abort_tools() cancels an active tool task and reports cancellation."""
    events = []
    release = threading.Event()
    tool_started = threading.Event()
    responses = []

    def hanging_tool(name, args):
        tool_started.set()
        release.wait(timeout=3.0)
        return {"ok": True}

    async def server_main():
        done = asyncio.Event()

        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"setupComplete": {}}))

            async def reader():
                async for raw in ws:
                    msg = json.loads(raw)
                    if "toolResponse" in msg:
                        responses.append(msg["toolResponse"])
                        done.set()

            r = asyncio.create_task(reader())
            await ws.send(json.dumps({
                "toolCall": {"functionCalls": [{"id": "c9", "name": "hang", "args": {}}]}
            }))
            await asyncio.wait_for(done.wait(), timeout=3.0)
            r.cancel()
            try:
                await r
            except asyncio.CancelledError:
                pass

        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with patch.object(live, "WS_URL", f"ws://127.0.0.1:{port}"), \
                 patch.object(live.sd, "RawInputStream", _DummyStream), \
                 patch.object(live.sd, "RawOutputStream", _DummyStream):
                sess = live.LiveSession(
                    api_key="test-key", system="test",
                    on_event=events.append, on_tool=hanging_tool,
                )
                sess.start()
                assert await asyncio.to_thread(tool_started.wait, 2.0)
                t0 = time.monotonic()
                assert sess.abort_tools() == 1
                await asyncio.wait_for(done.wait(), timeout=3.0)
                elapsed = time.monotonic() - t0
                sess.stop()
                sess.join(3.0)
                release.set()
                return elapsed

    elapsed = asyncio.run(server_main())
    assert elapsed < 1.0, f"abort took too long: {elapsed:.2f}s"
    cancelled_events = [e for e in events if e.get("type") == "tool_done" and e.get("cancelled")]
    assert cancelled_events
    assert responses[0]["functionResponses"][0]["response"]["cancelled"] is True
