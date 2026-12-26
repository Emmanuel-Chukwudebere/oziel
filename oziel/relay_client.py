"""Outbound E2EE tunnel client connecting Windows OzielHub to Cloudflare Relay.

Connects outbound over WSS (zero port forwarding, works behind any NAT/firewall):
  wss://oziel-relay.oziel-relay.workers.dev/v1/ws/<host_fingerprint>?role=host

Every JSON control message is encrypted/decrypted with the active paired device's
AES-256-GCM session cipher (`oziel.pairing.E2EECipher`). The relay only ever
sees opaque ciphertext frames.
"""
import asyncio
import json
import threading

import websockets

from oziel import daemon, pairing

DEFAULT_RELAY_WSS = pairing.DEFAULT_RELAY_URL
USER_AGENT = "Oziel-Client/1.0"


class RelayBridge:
    """Background daemon thread keeping OzielHub connected to oziel-relay."""

    def __init__(
        self,
        hub: daemon.OzielHub,
        relay_url: str = DEFAULT_RELAY_WSS,
        device_id: str | None = None,
    ):
        self.hub = hub
        self.relay_url = relay_url.rstrip("/")
        self.device_id = device_id
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cached_cipher: pairing.E2EECipher | None = None
        self._cached_dev_id: str | None = None
        self.connected = False

    @property
    def ws_url(self) -> str:
        return f"{self.relay_url}/v1/ws/{self.hub.auth.host_fingerprint}?role=host"

    def _active_cipher(self, role: str = "host") -> pairing.E2EECipher | None:
        target_id = self.device_id
        if not target_id:
            devices = self.hub.auth.list_devices()
            if not devices:
                return None
            target_id = devices[-1]["id"]
        if self._cached_cipher is not None and self._cached_dev_id == target_id:
            return self._cached_cipher
        c = self.hub.auth.get_session_cipher(target_id, role=role)
        if c is not None:
            self._cached_cipher = c
            self._cached_dev_id = target_id
        return c

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def _run(self) -> None:
        try:
            asyncio.run(self._loop())
        except Exception:
            pass

    async def _loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await self._connect_once()
                backoff = 1.0
            except Exception:
                self.connected = False
                await asyncio.sleep(min(backoff, 30.0))
                backoff *= 1.8

    async def _connect_once(self) -> None:
        loop = asyncio.get_running_loop()
        out_q: asyncio.Queue = asyncio.Queue(maxsize=128)
        cipher = self._active_cipher(role="host")

        def _enqueue_json(evt: dict):
            try:
                raw = json.dumps(evt).encode("utf-8")
                is_pair_plain = evt.get("type") in ("pair.initiated", "pair.approved")
                active = None if is_pair_plain else (cipher or self._active_cipher(role="host"))
                payload = json.dumps(active.encrypt(raw)) if active else json.dumps(evt)
                loop.call_soon_threadsafe(out_q.put_nowait, payload)
            except Exception:
                pass

        def _enqueue_bin(blob: bytes):
            try:
                loop.call_soon_threadsafe(out_q.put_nowait, blob)
            except Exception:
                pass

        async with websockets.connect(
            self.ws_url,
            additional_headers={"User-Agent": USER_AGENT},
            ping_interval=25,
            ping_timeout=20,
            max_size=4 * 1024 * 1024,
        ) as ws:
            self.connected = True
            unsub_j = self.hub.subscribe(_enqueue_json)
            unsub_b = self.hub.subscribe_binary(_enqueue_bin)
            await ws.send(json.dumps({"type": "relay.host_online", "host_online": True}))

            async def _writer():
                while not self._stop.is_set():
                    item = await out_q.get()
                    await ws.send(item)

            writer = asyncio.create_task(_writer())
            try:
                async for raw in ws:
                    if isinstance(raw, bytes):
                        if raw and raw[0] == daemon.FRAME_PCM_UP:
                            self.hub.feed_pcm_up(raw[1:])
                        continue
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("type") in ("relay.status", "relay.host_online"):
                        continue
                    # Single-use 60s pairing handshake (verified by short code + X25519)
                    if msg.get("type") == "pair.initiate":
                        res = self.hub.auth.initiate_pairing(
                            str(msg.get("pairing_id") or ""),
                            str(msg.get("short_code") or ""),
                            str(msg.get("client_pub") or ""),
                            str(msg.get("device_name") or "Phone Browser"),
                        )
                        if res.get("ok"):
                            self.hub.publish({"type": "pair.sas_ready", **res})
                        await ws.send(json.dumps({"type": "pair.initiated", **res}))
                        continue
                    if "ct" in msg:
                        active = cipher or self._active_cipher(role="host")
                        if not active:
                            continue
                        cipher = active
                        try:
                            pt = active.decrypt(msg)
                            msg = json.loads(pt.decode("utf-8"))
                        except Exception:
                            continue
                    reply = await loop.run_in_executor(
                        None,
                        self.hub.handle_command,
                        msg,
                        f"relay:{self.device_id or 'paired'}",
                    )
                    reply_bytes = json.dumps(reply).encode("utf-8")
                    active = cipher or self._active_cipher(role="host")
                    out = json.dumps(active.encrypt(reply_bytes)) if active else json.dumps(reply)
                    await ws.send(out)
            finally:
                self.connected = False
                unsub_j()
                unsub_b()
                writer.cancel()
                try:
                    await writer
                except asyncio.CancelledError:
                    pass
