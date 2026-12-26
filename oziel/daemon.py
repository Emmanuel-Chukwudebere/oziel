"""Headless OzielHub daemon + local WebSocket bridge (M1).

The user's Windows laptop is the sole source of truth for conversation history,
memory, audit logs, trash manifests, saved screenshots, device pairings, and
settings. Both the desktop Presence window and remote clients (oziel.vercel.app
PWA or optional Android app) subscribe to this hub.

Binary frame tags (1-byte prefix):
  0x01: Phone -> Host uplink PCM (16 kHz mono int16)
  0x02: Host  -> Phone downlink PCM (24 kHz mono int16)
  0x03: Host  -> Phone Screenshot bytes (JPEG/PNG)
"""
import asyncio
import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

import websockets

from oziel import conductor, config, eyes, hands, memory, pairing, secrets

FRAME_PCM_UP = 0x01
FRAME_PCM_DOWN = 0x02
FRAME_SCREENSHOT = 0x03

AUDIT_PATH = config.CONFIG_DIR / "audit.jsonl"


class AuditLog:
    """Append-only, secret-redacted JSONL audit log stored on the laptop."""

    def __init__(self, path: Path | None = None):
        self._path = path
        self._lock = threading.Lock()

    def _file(self) -> Path:
        return self._path if self._path is not None else AUDIT_PATH

    def append(self, action: str, source: str, ok: bool, summary: str = "") -> dict:
        entry = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "action": str(action),
            "source": str(source),
            "ok": bool(ok),
            "summary": secrets.redact(str(summary))[:300],
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            p = self._file()
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(line)
        return entry

    def recent(self, limit: int = 40) -> list[dict]:
        p = self._file()
        if not p.exists():
            return []
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for ln in lines[-max(1, min(200, int(limit))):]:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out


class OzielHub:
    """Central state machine, sequence-numbered replay ring, and subscriber bus."""

    def __init__(
        self,
        auth: pairing.DeviceAuth | None = None,
        audit: AuditLog | None = None,
        hand: hands.Hands | None = None,
        replay_size: int = 500,
    ):
        self.auth = auth or pairing.DeviceAuth()
        self.audit = audit or AuditLog()
        self.hands = hand or hands.Hands(
            on_notice=self._on_notice,
            on_screenshot=self.publish_screenshot,
        )
        self.state = "asleep"
        self.audio_owner = "laptop"  # "laptop" or "device:<id>"
        self._seq = 0
        self._replay: deque[dict] = deque(maxlen=replay_size)
        self._lock = threading.RLock()
        self._subscribers: list[Callable[[dict], None]] = []
        self._binary_subscribers: list[Callable[[bytes], None]] = []
        self._pcm_up_subscribers: list[Callable[[bytes], None]] = []
        self._on_abort: Callable[[], None] | None = None
        self._on_lock_pc: Callable[[], dict] | None = None
        self._on_approval: Callable[[str, bool], dict] | None = None
        self._on_audio_owner: Callable[[str], None] | None = None
        self._last_shot_b64: str | None = None
        self._stream_stop = threading.Event()
        self._stream_thread: threading.Thread | None = None
        self.streaming = False
        self.conductor = conductor.SessionConductor(on_event=self.publish)

    def set_handlers(
        self,
        on_abort: Callable[[], None] | None = None,
        on_lock_pc: Callable[[], dict] | None = None,
        on_approval: Callable[[str, bool], dict] | None = None,
        on_audio_owner: Callable[[str], None] | None = None,
    ) -> None:
        self._on_abort = on_abort
        self._on_lock_pc = on_lock_pc
        self._on_approval = on_approval
        self._on_audio_owner = on_audio_owner

    def subscribe_pcm_up(self, fn: Callable[[bytes], None]) -> Callable[[], None]:
        with self._lock:
            self._pcm_up_subscribers.append(fn)

        def _unsub():
            with self._lock:
                if fn in self._pcm_up_subscribers:
                    self._pcm_up_subscribers.remove(fn)

        return _unsub

    def feed_pcm_up(self, pcm_bytes: bytes) -> None:
        """Route incoming 16 kHz mono int16 PCM uplink audio from phone/PWA."""
        with self._lock:
            subs = list(self._pcm_up_subscribers)
        for fn in subs:
            try:
                fn(pcm_bytes)
            except Exception:
                pass

    def publish_pcm_down(self, pcm_bytes: bytes) -> None:
        """Send 24 kHz mono int16 PCM downlink audio (0x02) to remote clients."""
        frame = bytes([FRAME_PCM_DOWN]) + pcm_bytes
        with self._lock:
            subs = list(self._binary_subscribers)
        for fn in subs:
            try:
                fn(frame)
            except Exception:
                pass

    def subscribe(self, fn: Callable[[dict], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(fn)

        def _unsub():
            with self._lock:
                if fn in self._subscribers:
                    self._subscribers.remove(fn)

        return _unsub

    def subscribe_binary(self, fn: Callable[[bytes], None]) -> Callable[[], None]:
        with self._lock:
            self._binary_subscribers.append(fn)

        def _unsub():
            with self._lock:
                if fn in self._binary_subscribers:
                    self._binary_subscribers.remove(fn)

        return _unsub

    def publish(self, event: dict) -> dict:
        """Assign monotonic seq, record in replay buffer, notify subscribers."""
        with self._lock:
            self._seq += 1
            msg = dict(event)
            msg["seq"] = self._seq
            if msg.get("type") == "state" and msg.get("value"):
                self.state = str(msg["value"])
            self._replay.append(msg)
            subs = list(self._subscribers)
        for fn in subs:
            try:
                fn(msg)
            except Exception:
                pass
        return msg

    def publish_screenshot(self, meta: dict, image_bytes: bytes) -> None:
        """Emit metadata JSON + tagged binary frame (0x03) to all clients."""
        import base64
        payload = {"type": "eyes.frame_meta", **meta}
        if len(image_bytes) <= 650_000:
            payload["image_b64"] = base64.b64encode(image_bytes).decode("ascii")
        self.publish(payload)
        frame = bytes([FRAME_SCREENSHOT]) + image_bytes
        with self._lock:
            subs = list(self._binary_subscribers)
        for fn in subs:
            try:
                fn(frame)
            except Exception:
                pass

    def replay_since(self, last_seq: int) -> list[dict]:
        """Return every buffered event with seq > last_seq for reconnect catch-up."""
        with self._lock:
            return [e for e in self._replay if e["seq"] > int(last_seq)]

    @property
    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def _on_notice(self, text: str) -> None:
        self.publish({"type": "notice", "text": text})

    def handle_command(self, cmd: dict, source: str = "desktop") -> dict:
        """Handle control commands from Desktop UI, Web PWA, or Android app."""
        kind = str(cmd.get("type") or "")
        if kind == "ping":
            return {"type": "pong", "ts": time.time(), "seq": self.current_seq}
        if kind == "hello":
            last_seq = int(cmd.get("last_seq") or 0)
            missed = self.replay_since(last_seq) if last_seq >= 0 else []
            return {
                "type": "welcome",
                "state": self.state,
                "seq": self.current_seq,
                "audio_owner": self.audio_owner,
                "missed": missed,
            }
        if kind == "history.get":
            limit = int(cmd.get("limit") or 30)
            return {
                "type": "history",
                "sessions": memory.load()[-limit:],
                "audit": self.audit.recent(limit=limit),
            }
        if kind == "trash.list":
            return {"type": "trash", **self.hands.do_list_trash(limit=int(cmd.get("limit") or 10))}
        if kind == "trash.undo":
            res = self.hands.do_undo_delete(batch_id=str(cmd.get("batch_id") or ""))
            self.audit.append("trash.undo", source, bool(res.get("ok")), str(res.get("restored", "")))
            return {"type": "trash.undo_result", **res}
        if kind == "eyes.capture":
            into = str(cmd.get("into") or "")
            mode = str(cmd.get("mode") or "sharp")
            res = self.hands.do_take_screenshot(
                into=into, save=bool(cmd.get("save", False)), send_to_phone=True, mode=mode
            )
            self.audit.append("eyes.capture", source, bool(res.get("ok")), into or "screen")
            return {"type": "eyes.capture_result", **res}
        if kind == "stream.start":
            fps = max(1, min(4, int(cmd.get("fps") or 2)))
            mode = str(cmd.get("mode") or "fast")
            into = str(cmd.get("into") or "")
            self.start_stream(fps=fps, mode=mode, into=into)
            self.audit.append("stream.start", source, True, f"{fps}fps {mode}")
            return {"type": "ack", "action": "stream.start", "ok": True, "fps": fps}
        if kind == "stream.stop":
            self.stop_stream()
            self.audit.append("stream.stop", source, True, "stopped live view")
            return {"type": "ack", "action": "stream.stop", "ok": True}
        if kind == "session.list":
            return {"type": "sessions", "sessions": self.conductor.list_sessions()}
        if kind == "session.start":
            res = self.conductor.start_session(str(cmd.get("command") or ""), cwd=cmd.get("cwd"))
            self.audit.append("session.start", source, bool(res.get("ok")), str(cmd.get("command") or "")[:100])
            return {"type": "session.started", **res}
        if kind == "session.input":
            res = self.conductor.send_input(str(cmd.get("session_id") or ""), str(cmd.get("text") or ""))
            self.audit.append("session.input", source, bool(res.get("ok")), str(cmd.get("session_id") or ""))
            return {"type": "session.input_result", **res}
        if kind == "session.yield":
            return {"type": "session.yield_result", **self.conductor.yield_to_human(str(cmd.get("session_id") or ""))}
        if kind == "session.take_over":
            return {"type": "session.take_over_result", **self.conductor.take_over(str(cmd.get("session_id") or ""))}
        if kind == "session.stop":
            res = self.conductor.stop_session(str(cmd.get("session_id") or ""))
            self.audit.append("session.stop", source, bool(res.get("ok")), str(cmd.get("session_id") or ""))
            return {"type": "session.stopped", **res}
        if kind == "tool.abort":
            if self._on_abort:
                self._on_abort()
            self.audit.append("tool.abort", source, True, "aborted inflight tools")
            self.publish({"type": "notice", "text": "aborted running action"})
            return {"type": "ack", "action": "tool.abort", "ok": True}
        if kind == "system.lock":
            if self._on_lock_pc:
                res = self._on_lock_pc()
            else:
                res = self.hands.do_system("lock")
            self.audit.append("system.lock", source, bool(res.get("ok")), "locked PC")
            return {"type": "ack", "action": "system.lock", **res}
        if kind == "approval.respond":
            req_id = str(cmd.get("id") or cmd.get("request_id") or "")
            approved = bool(cmd.get("approved"))
            if self._on_approval:
                res = self._on_approval(req_id, approved)
            else:
                res = {"ok": True, "id": req_id, "approved": approved}
            self.audit.append("approval.respond", source, bool(res.get("ok")), f"{req_id} approved={approved}")
            self.publish({"type": "approval.resolved", "id": req_id, "approved": approved})
            return {"type": "ack", "action": "approval.respond", **res}
        if kind == "audio.claim":
            with self._lock:
                self.audio_owner = source
            if self._on_audio_owner:
                try:
                    self._on_audio_owner(source)
                except Exception:
                    pass
            self.publish({"type": "audio.owner", "owner": source})
            return {"type": "ack", "action": "audio.claim", "owner": source}
        return {"type": "error", "error": f"unknown command {kind!r}"}

    def start_stream(self, fps: int = 2, mode: str = "fast", into: str = "", max_seconds: int = 600) -> None:
        """Opt-in live screen stream (binary 0x03 frames) with 10-minute auto-stop."""
        self.stop_stream()
        self._stream_stop.clear()
        interval = 1.0 / max(1, min(4, int(fps)))
        self.streaming = True

        def _pump():
            deadline = time.monotonic() + max_seconds
            hwnd = None
            if into:
                try:
                    hwnd, _t = self.hands._target(into)
                except Exception:
                    hwnd = None
            try:
                while not self._stream_stop.is_set() and time.monotonic() < deadline:
                    t0 = time.monotonic()
                    try:
                        img, _rect = eyes.capture_image(hwnd=hwnd, monitor="primary")
                        jpeg = eyes._compress(img, mode=mode if mode in eyes.MODES else "fast")
                        meta = {
                            "window": into or "live",
                            "size_kb": round(len(jpeg) / 1024),
                            "live": True,
                        }
                        self.publish_screenshot(meta, jpeg)
                    except Exception:
                        pass
                    elapsed = time.monotonic() - t0
                    self._stream_stop.wait(max(0.05, interval - elapsed))
            finally:
                self.streaming = False
                self.publish({"type": "notice", "text": "live view stopped"})

        self._stream_thread = threading.Thread(target=_pump, daemon=True)
        self._stream_thread.start()

    def stop_stream(self) -> None:
        self._stream_stop.set()
        if self._stream_thread and self._stream_thread.is_alive():
            self._stream_thread.join(timeout=2.0)
        self.streaming = False


class LocalDaemonServer:
    """Authenticated local WebSocket server (`ws://127.0.0.1:8765/v1/stream`)."""

    def __init__(self, hub: OzielHub, host: str = "127.0.0.1", port: int = 8765):
        self.hub = hub
        self.host = host
        self.port = port
        self._server = None

    async def start(self) -> int:
        self._server = await websockets.serve(
            self._handler, self.host, self.port, max_size=4 * 1024 * 1024
        )
        bound = self._server.sockets[0].getsockname()
        self.port = int(bound[1])
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handler(self, ws):
        # First frame must authenticate with a paired bearer token
        try:
            raw_auth = await asyncio.wait_for(ws.recv(), timeout=10.0)
            auth_msg = json.loads(raw_auth)
        except Exception:
            await ws.close(code=4401, reason="auth required")
            return
        if auth_msg.get("type") != "auth":
            await ws.close(code=4401, reason="expected auth frame")
            return
        device = self.hub.auth.verify_token(str(auth_msg.get("token") or ""))
        if not device:
            await ws.close(code=4403, reason="invalid or revoked token")
            return

        source = f"device:{device['id']}"
        loop = asyncio.get_running_loop()
        out_q: asyncio.Queue = asyncio.Queue(maxsize=256)

        def _push_json(evt: dict):
            try:
                loop.call_soon_threadsafe(out_q.put_nowait, json.dumps(evt))
            except (RuntimeError, asyncio.QueueFull):
                pass

        def _push_bin(frame: bytes):
            try:
                loop.call_soon_threadsafe(out_q.put_nowait, frame)
            except (RuntimeError, asyncio.QueueFull):
                pass

        unsub_j = self.hub.subscribe(_push_json)
        unsub_b = self.hub.subscribe_binary(_push_bin)

        async def _writer():
            while True:
                item = await out_q.get()
                await ws.send(item)

        writer_task = asyncio.create_task(_writer())
        try:
            # Acknowledge auth + replay any missed events
            welcome = self.hub.handle_command(
                {"type": "hello", "last_seq": auth_msg.get("last_seq", 0)},
                source=source,
            )
            await ws.send(json.dumps({**welcome, "device": device}))
            async for raw in ws:
                if isinstance(raw, bytes):
                    # Binary PCM uplink (0x01) — ready for M2 audio mux
                    continue
                try:
                    cmd = json.loads(raw)
                except json.JSONDecodeError:
                    await ws.send(json.dumps({"type": "error", "error": "bad json"}))
                    continue
                reply = await loop.run_in_executor(
                    None, self.hub.handle_command, cmd, source
                )
                await ws.send(json.dumps(reply))
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            unsub_j()
            unsub_b()
            writer_task.cancel()
            try:
                await writer_task
            except asyncio.CancelledError:
                pass
