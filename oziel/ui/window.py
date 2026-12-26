"""The Presence — Oziel's one window.

Live-first: after the key step, the app IS a realtime voice session
(Gemini Live, speech-to-speech). Setup happens inside that session —
Oziel conducts it conversationally and calls tools (save_name, set_voice,
save_phrase, finish_setup) as facts land. After setup the same plumbing
carries the hands (oziel/hands.py) and the settings.

pywebview renders ui/app.html; this Api class is the JS bridge. Each
bridge call runs on its own thread; live-session events flow back to JS
through window.evaluate_js.
"""
import difflib
import json
import queue
import re
import threading
import time
from pathlib import Path

import webview
import winsound

from oziel import (
    audio, cloud_sync, config, daemon, guard, hands, memory,
    pairing, relay_client, secrets, usage, voiceprint, wake,
)
from oziel.live import LiveSession
from oziel.providers.gemini import GeminiProvider

APP_HTML = Path(__file__).parent / "app.html"

VOICES = {
    "Charon": "calm and deep",
    "Puck": "bright and upbeat",
    "Kore": "firm and clear",
}

# who Oziel is. Both prompts carry it: the setup prompt once had none, and
# the model filled "who made you?" with whatever the word Windows suggested.
# Name no company as a maker — even a "never say X" plants X.
def _origin(owner: str | None) -> str:
    who = owner or "your owner"
    return (
        f"Who you are: {who} built you — hand-written code, a personal project "
        f"running on {who}'s own laptop. Your voice and reasoning come from "
        "Google's Gemini live model; everything else is theirs. If asked who "
        f"made you, say {who} built you. "
    )


SLEEP_TOOL = {
    "name": "sleep",
    "description": (
        "The owner wants you to stop listening — 'mute', 'go to sleep', "
        "'stop listening', 'that's all', 'goodbye'. Call it, then say one or "
        "two words ('Sleeping.'). Your mic closes as you finish; saying your "
        "name wakes you."
    ),
    "parameters": {"type": "OBJECT", "properties": {}},
}
WAKE_TOOL = {
    "name": "learn_wake_word",
    "description": (
        "Learn to hear your name in the owner's voice. First tell them: after "
        "each of three chimes, say 'Oziel'. Then call this; it plays the chimes "
        "and records the takes itself, and returns whether it worked."
    ),
    "parameters": {"type": "OBJECT", "properties": {}},
}
VOICE_TOOL = {
    "name": "set_voice",
    "description": (
        "Persist the owner's voice choice. Calling this with a voice other "
        "than the current one switches the session to that voice within a "
        "couple of seconds — the new voice then introduces itself."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {"voice": {
            "type": "STRING",
            "enum": list(VOICES.keys()),
        }},
        "required": ["voice"],
    },
}
SETTINGS_TOOLS = [
    VOICE_TOOL,
    {
        "name": "set_verbosity",
        "description": "brief = one-sentence replies; chatty = a few warm sentences.",
        "parameters": {"type": "OBJECT", "properties": {"level": {
            "type": "STRING", "enum": ["brief", "chatty"]}}, "required": ["level"]},
    },
    {
        "name": "set_audio_mode",
        "description": (
            "earbuds = full duplex, the owner can talk over you; speakers = "
            "your mic closes while you talk, so you never hear yourself."
        ),
        "parameters": {"type": "OBJECT", "properties": {"mode": {
            "type": "STRING", "enum": ["earbuds", "speakers"]}}, "required": ["mode"]},
    },
]
SETTINGS_TOOLS.append({
    "name": "change_go_phrase",
    "description": (
        "Change the owner's go-phrase. It works like a password: at least "
        "two words. First have them say the new phrase twice; if both match, "
        "call this with it. The laptop then asks for the CURRENT phrase "
        "before saving (if none is set, it saves at once). "
        "They can also type a new one in settings (gear icon) with Windows "
        "Hello — the private way, and the way if they've forgotten it."
    ),
    "parameters": {"type": "OBJECT", "properties": {"new_phrase": {"type": "STRING"}},
                   "required": ["new_phrase"]},
})
AWAKE_TOOLS = [SLEEP_TOOL, WAKE_TOOL, *SETTINGS_TOOLS, *hands.TOOLS]
PHRASE_WAIT = 45  # seconds the owner has to say the go-phrase


def phrase_heard(said: str, phrase: str) -> bool:
    """Did the owner's transcribed speech contain their go-phrase? Checked
    here on the laptop — the model never sees the phrase or decides this.
    Fuzzy, because transcripts wobble ("blue mango" / "blue mangoes")."""
    words = lambda t: re.sub(r"[^a-z0-9 ]+", " ", (t or "").lower()).split()
    heard, want = words(said), words(phrase)
    if not want:
        return False
    target = " ".join(want)
    for n in {len(want) - 1, len(want), len(want) + 1} - {0}:
        for i in range(max(1, len(heard) - n + 1)):
            got = " ".join(heard[i:i + n])
            if difflib.SequenceMatcher(None, got, target).ratio() >= 0.8:
                return True
    return False
# said by the owner, these put Oziel to sleep even if the model never calls
# the tool — the words are the command, the tool is only the fast path
SLEEP_WORDS = re.compile(
    r"\b(go(ing)? (back )?to sleep|stop listening|mute( yourself)?|"
    r"good ?night|sleep now)\b", re.I)
IDLE_SLEEP = 120  # seconds of quiet before Oziel sleeps (only once it can wake)

SETUP_TOOLS = [
    SLEEP_TOOL,
    {
        "name": "save_name",
        "description": (
            "Save the OWNER's name once they have said it and confirmed it. "
            "Never 'Oziel' — that is your own name, not theirs."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {"name": {"type": "STRING"}},
            "required": ["name"],
        },
    },
    VOICE_TOOL,
    {
        "name": "save_phrase",
        "description": (
            "Save the owner's go-phrase for risky actions. Only call after the "
            "owner said the phrase twice and both matched."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {"phrase": {"type": "STRING"}},
            "required": ["phrase"],
        },
    },
    WAKE_TOOL,
    {
        "name": "finish_setup",
        "description": "Mark first-run setup complete. Call once every step is done or skipped.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]


class Api:
    def __init__(self):
        self.cfg = config.load()
        key = self._gemini_key()
        self.provider = GeminiProvider(key) if key else None
        self._live: LiveSession | None = None
        self._window = None  # set by run() before webview.start()
        self._closing = False
        self._muted = False
        self._wake = wake.WakeListener(self._on_wake_heard)
        self.auth = pairing.DeviceAuth()
        self.audit = daemon.AuditLog()
        self.hands = hands.Hands(
            on_notice=self._timer_rang,
            on_screenshot=self._on_screenshot,
        )
        self.hub = daemon.OzielHub(auth=self.auth, audit=self.audit, hand=self.hands)
        self.hands.conductor = self.hub.conductor
        self.hub.set_handlers(
            on_abort=self._abort_tools,
            on_lock_pc=lambda: self.hands.do_system("lock"),
            on_approval=self._on_remote_approval,
            on_audio_owner=self._on_audio_owner,
        )
        self.hub.subscribe_pcm_up(self._on_remote_pcm)
        self.hub.subscribe(self._on_hub_event)
        self.relay = relay_client.RelayBridge(self.hub)
        self.relay.start()
        self.cloud = cloud_sync.CloudBlobSync(self.auth)
        self._pending: dict | None = None     # a risky action awaiting the go-phrase
        self._pending_lock = threading.Lock()
        self._cfg_lock = threading.RLock()
        self._tries = guard.Tries()           # wrong go-phrases -> lockout
        self._next_kickoff: str | None = None  # first words after a settings restart
        # the owner's speech this session, for refining the voiceprint
        self._speech = bytearray()
        self._adapts = 0
        self._voice_verified = False
        self._meter = usage.Meter(self.cfg)
        self._transcript = []           # [(who, text), ...] for memory
        self._transcript_lock = threading.Lock()
        self._tray = None               # pystray.Icon, set in run()
        # live events -> UI on a dedicated thread. evaluate_js is a blocking
        # round-trip into WebView2 (tens of ms); calling it from the live
        # session's asyncio loop stalled the mic uploader and dropped audio.
        self._ui_q: queue.Queue = queue.Queue()
        self._ui_pump = threading.Thread(target=self._drain_ui, daemon=True)

    # ---- state ----
    def get_state(self) -> dict:
        with self._cfg_lock:
            return {
                "setup_complete": self.cfg["setup_complete"],
                # setup gate: only a key saved through setup counts, so a wiped
                # config always starts from the key step (.env shows as a card)
                "has_key": secrets.has_secret("gemini_api_key"),
                "user_name": self.cfg.get("user_name"),
                "voice": self.cfg["voice"],
                "verbosity": self.cfg["verbosity"],
                "has_phrase": secrets.has_secret("confirm_phrase"),
                "echo_guard": bool(self.cfg.get("echo_guard")),
                "auto_backup": bool(self.cfg.get("auto_backup", False)),
                "muted": self._muted,
                "wake_enrolled": wake.enrolled(),
                # this session's mic uplink — for the usage sheet
                "uplink_mb": round(self._live.sent_bytes / 1e6, 2) if self._live else 0.0,
                "usage": self._meter.summary(),
                "remote": self.get_remote_status(),
            }

    # ---- remote phone bridge & private backup ----
    def _on_hub_event(self, evt: dict) -> None:
        if evt.get("type") == "pair.sas_ready":
            self._push_live(evt)

    def _on_screenshot(self, meta: dict, image_bytes: bytes) -> None:
        self.hub.publish_screenshot(meta, image_bytes)

    def _on_audio_owner(self, owner: str) -> None:
        if self._live:
            self._live.set_local_audio(owner == "laptop")

    def _on_remote_pcm(self, pcm_bytes: bytes) -> None:
        if self._live and self._live.running:
            self._live.feed_pcm(pcm_bytes)

    def _on_remote_approval(self, req_id: str, approved: bool) -> dict:
        with self._pending_lock:
            pending = self._pending
            if not pending:
                return {"ok": False, "error": "no pending action"}
            pid = pending.get("id")
            if req_id and req_id != "latest" and pid and req_id != pid:
                return {"ok": False, "error": "approval request no longer active"}
            self._cancel_timer(pending)
            self._pending = None
        summary = pending.get("summary") or pending.get("name") or "action"
        if not approved:
            self.hub.publish({"type": "notice", "text": f"Cancelled: {summary}"})
            if self._live:
                self._live.send_text(f"[Oziel] The owner cancelled: {summary}")
            return {"ok": True, "approved": False}
        def _exec():
            try:
                res = pending["run"]()
                ok = bool(res.get("ok"))
                self.hub.publish({"type": "notice", "text": f"Done: {summary}" if ok else f"Failed: {summary}"})
                if self._live:
                    self._live.send_text(f"[Oziel] Approved from phone. Result: {json.dumps(res)[:600]}")
            except Exception as e:
                self.hub.publish({"type": "notice", "text": f"Failed: {e}"})
        threading.Thread(target=_exec, daemon=True).start()
        return {"ok": True, "approved": True}

    def _abort_tools(self) -> None:
        if self._live:
            self._live.abort_tools()

    def get_remote_status(self) -> dict:
        return {
            "connected": bool(self.relay.connected),
            "relay_url": self.relay.relay_url,
            "host_id": self.auth.host_fingerprint,
            "devices": self.auth.list_devices(),
        }

    def create_pairing(self) -> dict:
        offer = self.auth.create_pairing_offer()
        qr_svg = ""
        try:
            import segno
            qr_svg = segno.make(offer["qr_url"], error="m").svg_inline(
                scale=4, border=2, dark="#111110", light="#F8F6F1"
            )
        except Exception:
            qr_svg = ""
        return {
            "ok": True,
            "pairing_id": offer["pairing_id"],
            "short_code": offer["short_code"],
            "expires_in": offer["expires_in"],
            "host_id": self.auth.host_fingerprint,
            "qr_url": offer["qr_url"],
            "qr_svg": qr_svg,
            "pair_page": f"{pairing.DEFAULT_WEB_URL}/pair/",
        }

    def approve_pairing(self, pairing_id: str) -> dict:
        res = self.auth.approve_pairing(str(pairing_id or ""))
        if res.get("ok"):
            self.hub.publish({
                "type": "pair.approved",
                "ok": True,
                "pairing_id": pairing_id,
                "device_id": res.get("device_id"),
                "host_id": self.auth.host_fingerprint,
            })
        return {**res, "devices": self.auth.list_devices()}

    def list_devices(self) -> list[dict]:
        return self.auth.list_devices()

    def revoke_device(self, device_id: str) -> dict:
        ok = self.auth.revoke_device(str(device_id or ""))
        return {"ok": ok, "devices": self.auth.list_devices()}

    def backup_now(self) -> dict:
        try:
            payload = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "profile": memory.load_profile(),
                "memory": memory.load(),
                "audit": self.audit.recent(limit=100),
                "settings": {k: v for k, v in self.cfg.items() if k not in config.SECRET_KEYS},
            }
            res = self.cloud.upload_json("history.json", payload)
            return {"ok": True, "size": res.get("size", 0)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:160]}

    def _auto_backup_async(self) -> None:
        """Silently upload an encrypted history/memory snapshot after sessions if opted in."""
        with self._cfg_lock:
            enabled = bool(self.cfg.get("auto_backup", False))
        if not enabled:
            return
        def _job():
            res = self.backup_now()
            if res.get("ok"):
                print(f"[backup] synced encrypted history ({res.get('size', 0)} bytes)")
        threading.Thread(target=_job, daemon=True).start()

    # ---- key ----
    def save_key(self, key: str) -> dict:
        key = (key or "").strip()
        if not key:
            return {"ok": False, "error": "The field came through empty — the paste may not have landed. Try Ctrl+V again, or use the key found on this machine."}
        provider = GeminiProvider(key)
        ok, reason = provider.validate_key()
        if not ok:
            return {"ok": False, "error": f"Key check failed ({len(key)} chars received). {reason}"}
        secrets.set_secret("gemini_api_key", key)
        self.provider = provider
        return {"ok": True}

    def _env_value(self, name: str) -> str | None:
        """Dev convenience: a .env at the repo root (never shipped in builds)."""
        return secrets.env_value(name)

    def local_key_available(self) -> bool:
        return secrets.env_value("GEMINI_API_KEY") is not None

    def use_local_key(self) -> dict:
        key = secrets.env_value("GEMINI_API_KEY")
        if not key:
            return {"ok": False, "error": "No local key found."}
        return self.save_key(key)

    def _gemini_key(self) -> str | None:
        return secrets.get_gemini_key()

    @staticmethod
    def _cancel_timer(pending: dict | None) -> None:
        timer = pending.get("timer") if pending else None
        if timer is not None:
            timer.cancel()

    # ---- the live session ----
    def _system_prompt(self) -> tuple[str, list | None, str | None]:
        """Returns (system, tools, kickoff) for the current phase."""
        name = self.cfg.get("user_name")
        voice = self.cfg["voice"]
        style = ("one short sentence" if self.cfg["verbosity"] == "brief"
                 else "two or three warm sentences")
        if self.cfg["setup_complete"]:
            system = (
                f"You are Oziel, a realtime voice assistant on the laptop "
                f"of {name or 'your owner'}. Ozi means errand in Igbo. "
                f"Replies are spoken: {style}, plain text. "
                + _origin(name) +
                "Your hands: your tools act on this laptop — apps, websites, "
                "windows, media, volume, brightness, files, search, clipboard, "
                "typing, clicking, reading what a window shows, timers, "
                "settings, and run_command (PowerShell) for anything else, "
                "including installing software with winget. "
                "Act as soon as you're asked. Typing, keys, clicks and reading "
                "always name the window with into: to write in Notepad, "
                "open_app Notepad first, then type_text into 'notepad'. For a "
                "website's box, open the site, then type_text with its field "
                "name (list_controls shows the names) and submit to send. "
                "Fix mistakes with fix_text. Results carry verified: report "
                "only what's verified ('Typed it — it's in Notepad.'). If "
                "verified is false or ok is false, say plainly what didn't "
                "happen; never claim success you can't see. Summarise results; "
                "never read long output aloud. You can see the screen: call "
                "look (mode='sharp' for small text/errors, mark_controls=true to "
                "number buttons). If click can't find a control by name, it "
                "automatically falls back to vision grounding — or use click_at "
                "for canvas/icon targets and scroll to scroll any window. To "
                "capture or send a screenshot, call take_screenshot (save, copy "
                "to clipboard for Ctrl+V, or send_to_phone=true). "
                "To send a screenshot or image into a chat app (WhatsApp, Telegram, "
                "Discord, Slack), ALWAYS call send_image — NEVER type a .png file "
                "path into the chat box. To record a short video of what is happening, "
                "call record_clip(seconds=6). "
                "Multi-step & parallel: call independent tools directly in the "
                "same turn, OR use run_chain (passing each step's arguments as "
                "args_json string). NEVER ask permission before looking, reading, "
                "or listing controls — start immediately. Whenever you have trouble "
                "finding a tab, button, or text, take a sharp screenshot with "
                "look(mode='sharp', mark_controls=true) to see what is really on screen. "
                "For terminals or coding agents (Windows Terminal, PowerShell, AGY, Claude Code), "
                "read_text automatically takes a sharp screenshot when UI text is empty or minimal — "
                "or call look(into='terminal', mode='sharp') directly to read and explain what the agent is doing. "
                "To launch or steer background coding/terminal runs, use session_start, session_list, "
                "session_read, session_input, and session_stop. "
                "Go-phrase: when a tool returns needs_go_phrase, say in a few "
                "words what you're about to do and ask the owner for their "
                "go-phrase. You don't know it and must never say, guess or "
                "hint at it — or repeat it if you hear it; the laptop checks "
                "it, not you. After they speak, just say 'Checking.' and wait "
                "for a message starting [Oziel], which tells you whether it "
                "matched and what happened; never claim it's done before "
                "that. Messages starting [Oziel] come from the app itself. If "
                "a tool returns locked, say risky actions stay locked until "
                "they set a go-phrase. "
                "When they tell you to mute, sleep or stop listening, call "
                "sleep. You wake when they say your name. If you mishear your "
                "name often, offer to relearn it with learn_wake_word.\n"
                "Multi-step: you can call several tools in one turn to "
                "get a job done — open an app, then type into it, then "
                "click send. Plan ahead and chain them."
            )
            mem = memory.prompt_block()
            if mem:
                system = system + "\n" + mem
            return system, AWAKE_TOOLS, None
        voices = "; ".join(f"{v} ({d})" for v, d in VOICES.items())
        done = []
        if name:
            done.append(f"name already saved: {name}")
        if secrets.has_secret("confirm_phrase"):
            done.append("go-phrase already saved")
        if wake.enrolled():
            done.append("wake word already learned")
        system = (
            "You are Oziel, a brand-new voice assistant being set up on your "
            "owner's laptop. Ozi means errand in Igbo. This is a live "
            "voice conversation. Speak in short, warm sentences — one or two.\n"
            + _origin(name) + "\n"
            "Conduct first-run setup, one step at a time, skipping any step "
            "already done:\n"
            "1. Greet and make sure they can hear you clearly.\n"
            "2. Ask what to call them. Repeat it back; when they confirm, call "
            "save_name with THEIR name. Your name is Oziel; the owner's is not.\n"
            f"3. Voice: you currently speak as {voice}. The options are {voices}. "
            "Offer to keep this voice or hear another. If they pick a different "
            "one, call set_voice — the switch takes a couple of seconds and the "
            "new voice introduces itself and asks if it's a keeper. When they "
            "settle, call set_voice with the final choice.\n"
            "4. Go-phrase: explain that it works like a password. Risky "
            "actions — deleting, sending, paying — stay locked until they say "
            "it, and only the laptop checks it. Tell them, briefly: it needs "
            "at least two words they'd never say by accident; changing it "
            "later means saying the current one first; three wrong tries lock "
            "it for five minutes; and if they forget it, they reset it from "
            "settings with their Windows PIN or fingerprint. Have them say "
            "one, then repeat it; if both match, call save_phrase with the "
            "exact phrase. They may skip; actions stay locked until it's set.\n"
            "5. Your name: explain that you sleep when told to — 'go to sleep' "
            "or 'mute' — and wake when they say 'Oziel', so you need to learn "
            "their voice saying it. Tell them: after each of three chimes, say "
            "'Oziel'. Then call learn_wake_word. If it fails, tell them why "
            "and offer one retry; they may skip.\n"
            "6. Call finish_setup, then tell them: just talk anytime, say 'go "
            "to sleep' to rest me and 'Oziel' to wake me, and ask me to do "
            "things on the laptop — open apps, music, files and more.\n"
            "Never call a tool for something the owner hasn't confirmed."
            + (" Already done: " + "; ".join(done) + "." if done else "")
        )
        kickoff = ("Begin setup now: greet your owner and check they can "
                   "hear you clearly.")
        return system, SETUP_TOOLS, kickoff

    def start_live(self, reason: str | None = None) -> dict:
        key = self._gemini_key()
        if not key:
            return {"ok": False, "error": "No Gemini key found — add GEMINI_API_KEY to .env."}
        self._wake.stop()  # hand the mic back to the live session
        if self._live and self._live.running:
            self._live.stop()
        system, tools, kickoff = self._system_prompt()
        if reason == "wake":
            kickoff = ("Your owner just said your name to wake you. Answer in "
                       "two or three words, like 'Yes?' or 'I'm here.'")
        elif self._next_kickoff:
            kickoff, self._next_kickoff = self._next_kickoff, None
        with self._pending_lock:
            self._cancel_timer(self._pending)
            self._pending = None  # a new session never inherits a half-asked action
        # only a session opened by a voice-checked wake learns from the mic
        self._voice_verified = reason == "wake" and voiceprint.PRINT.exists()
        self._speech.clear()
        self._adapts = 0
        awake = self.cfg["setup_complete"] and wake.enrolled()
        self._muted = False
        self._live = LiveSession(
            key, system, self._on_live_event,
            idle_sleep=IDLE_SLEEP if awake else None,
            echo_guard=bool(self.cfg.get("echo_guard")),
            voice=self.cfg.get("voice"),
            tools=tools,
            on_tool=self._on_tool,
            kickoff=kickoff,
            on_speech=self._heard_speech if self._voice_verified else None,
            on_audio=self.hub.publish_pcm_down,
        )
        self._live.start()
        return {"ok": True}

    def _sync_meter(self):
        """Pull byte counts from the live session into the meter."""
        if self._live:
            self._meter.session_up = self._live.sent_bytes
            self._meter.session_down = self._live.recv_bytes

    def stop_live(self) -> dict:
        self._wake.stop()
        if self._live:
            self._live.stop()
        return {"ok": True}

    def sleep(self) -> dict:
        """Close the socket and listen locally for "Oziel" (the Mute button)."""
        if self._live:
            self._live.stop()
            self._live.join(3.0)
        return {"ok": True, "can_wake": self._wake.start()}

    def _heard_speech(self, pcm: bytes) -> None:
        """Loop thread, so only buffer: the owner's gated speech, up to 8 s."""
        if len(self._speech) < 8 * 32000:
            self._speech.extend(pcm)

    def _learn_voice(self) -> None:
        """After a turn with enough of the owner's speech, fold it into the
        voiceprint — it learns their room and mic, not just the takes."""
        if self._adapts >= 3 or len(self._speech) < 2 * 32000:
            return
        pcm = bytes(self._speech)
        self._speech.clear()
        self._adapts += 1

        def work():
            import numpy as np
            vp = voiceprint.Voiceprint.load()
            if not vp:
                return
            speech = np.frombuffer(pcm, np.int16)
            s = vp.adapt(speech, floor=0.45)
            note = " — learned" if s is not None and s >= 0.45 else ""
            # a print from the enrollment takes alone that doesn't know the
            # owner's talking voice: this session was opened by their name,
            # so start the print over from what they actually sound like
            if s is not None and s < 0.45 and vp.weight < voiceprint.SEEDED:
                note = " — re-learned your voice from this chat" if vp.reseed(speech) else ""
            print(f"[voice] session speech scores {s if s is None else round(s, 2)}{note}")
        threading.Thread(target=work, daemon=True).start()

    def _on_live_event(self, evt: dict) -> None:
        if self._pending:
            self._check_phrase(evt)
        if evt.get("type") == "turn" and self._voice_verified:
            self._learn_voice()
        # transcript for memory
        if evt.get("type") == "you" and evt.get("text"):
            with self._transcript_lock:
                self._transcript.append(("you", evt["text"]))
        elif evt.get("type") == "oziel" and evt.get("text"):
            with self._transcript_lock:
                self._transcript.append(("oziel", evt["text"]))
        if (evt.get("type") == "you" and self._live
                and SLEEP_WORDS.search(evt.get("text", ""))):
            self._live.sleep_after_turn()  # after Oziel's reply, however short
        if evt.get("type") == "sleep":
            # Oziel put itself to sleep (asked, or idle): once the session has
            # let go of the mic, the wake listener takes it
            evt["can_wake"] = wake.enrolled()
            def _handoff(live=self._live):
                if live:
                    live.join(3.0)
                self._save_memory()
                self._sync_meter()
                self._meter.flush()
                self._wake.start()
            threading.Thread(target=_handoff, daemon=True).start()
        self._push_live(evt)
        etype = evt.get("type")
        if etype in ("you", "oziel", "state", "turn", "interrupted", "notice"):
            self.hub.publish(evt)
        elif etype == "tool_start":
            self.hub.publish({"type": "tool.start", "id": evt.get("id"), "name": evt.get("name")})
        elif etype == "tool_done":
            self.hub.publish({
                "type": "tool.done",
                "id": evt.get("id"),
                "name": evt.get("name"),
                "ok": bool(evt.get("ok", True)),
            })

    # ---- the hands and the go-phrase ----
    def _hand(self, name: str, args: dict) -> dict:
        has_phrase = secrets.has_secret("confirm_phrase")
        res = self.hands.call(name, args, can_confirm=has_phrase)
        if res.get("status") == "needs_go_phrase" and (wait := self._tries.locked_for()):
            return self._locked_out(wait)
        if res.get("status") == "needs_go_phrase":
            with self._pending_lock:
                same = (self._pending and self._pending["name"] == name
                        and self._pending["args"] == args)
                if not same:
                    self._cancel_timer(self._pending)
                    token = object()
                    req_id = f"appr-{int(time.time() * 1000)}"
                    timer = threading.Timer(PHRASE_WAIT, self._phrase_timeout,
                                            args=(token,))
                    self._pending = {"id": req_id, "name": name, "args": args, "token": token,
                                     "timer": timer,
                                     "summary": res["summary"],
                                     "run": lambda: self.hands.call(
                                         name, args, confirmed=True, can_confirm=True),
                                     "armed": False, "heard": False}
                    timer.start()
                    self.hub.publish({
                        "type": "approval.request",
                        "id": req_id,
                        "summary": res["summary"],
                    })
            self._push_live({"type": "notice", "text": "say your go-phrase"})
            res["next"] = ("Say what you're about to do in a few words and ask "
                           "for the go-phrase. Then wait for the [Oziel] message.")
        elif res.get("ok"):
            self._push_live({"type": "hand", "name": name})
        self.audit.append(name, "desktop", bool(res.get("ok")), str(res.get("status") or res.get("error") or ""))
        return res

    def _locked_out(self, wait: int) -> dict:
        return {"ok": False, "status": "locked",
                "error": (f"too many wrong go-phrases — go-phrase actions are "
                          f"locked for {max(1, round(wait / 60))} more minute(s)")}

    def _change_phrase(self, new: str) -> dict:
        """A new go-phrase needs the current one said first — like changing
        a password."""
        current = secrets.get_secret("confirm_phrase")
        if why := guard.phrase_problem(new, current):
            return {"ok": False, "error": why}
        if current and (wait := self._tries.locked_for()):
            return self._locked_out(wait)

        def run():
            secrets.set_secret("confirm_phrase", new)
            return {"ok": True, "note": "new go-phrase saved"}
        if not current:
            return run()
        token = object()
        timer = threading.Timer(PHRASE_WAIT, self._phrase_timeout, args=(token,))
        with self._pending_lock:
            self._cancel_timer(self._pending)
            self._pending = {"name": "change_go_phrase", "args": {}, "token": token,
                             "timer": timer,
                             "summary": "change the go-phrase", "run": run,
                             "armed": False, "heard": False}
        timer.start()
        self._push_live({"type": "notice", "text": "say your current go-phrase"})
        return {"ok": False, "status": "needs_go_phrase",
                "summary": "change the go-phrase",
                "next": ("Ask the owner to say their CURRENT go-phrase to "
                         "authorise the change. Then wait for the [Oziel] message.")}

    def _check_phrase(self, evt: dict) -> None:
        """Watches the owner's words while a risky action waits. Accepts the
        moment the phrase shows up in what they said; refuses when they
        spoke a whole turn after being asked without it."""
        kind = evt.get("type")
        with self._pending_lock:
            p = self._pending
            if not p:
                return
            if kind == "you":
                if phrase_heard(evt.get("text", ""), secrets.get_secret("confirm_phrase") or ""):
                    self._cancel_timer(p)
                    self._pending = None
                    verdict = "yes"
                elif p["armed"]:
                    p["heard"] = True
                    return
                else:
                    return
            elif kind == "turn":
                if not p["armed"]:
                    p["armed"] = True     # the asking turn is over
                    return
                if not p["heard"]:
                    return
                self._cancel_timer(p)
                self._pending = None
                verdict = "no"
            elif kind == "sleep":
                self._cancel_timer(p)
                self._pending = None
                return
            else:
                return
        threading.Thread(target=self._resolve, args=(p, verdict), daemon=True).start()

    def _resolve(self, p: dict, verdict: str) -> None:
        live = self._live
        if verdict == "yes":
            self._tries.right()
            res = p["run"]()
            self._push_live({"type": "notice", "text": "go-phrase ✓"})
            msg = (f"[Oziel] The go-phrase matched. Result of {p['summary']}: "
                   f"{json.dumps(res)[:1200]}. Tell the owner in a few words.")
        elif self._tries.wrong():
            self._push_live({"type": "notice", "text": "locked for 5 minutes"})
            msg = (f"[Oziel] Wrong go-phrase again — {p['summary']} is cancelled "
                   f"and go-phrase actions are locked for "
                   f"{guard.LOCKOUT // 60} minutes after {guard.MAX_TRIES} wrong "
                   "tries. Tell the owner briefly.")
        else:
            self._push_live({"type": "notice", "text": "go-phrase didn't match"})
            msg = (f"[Oziel] That wasn't the go-phrase, so nothing happened: "
                   f"{p['summary']} is cancelled. Tell the owner briefly; they "
                   "can ask again.")
        if live:
            live.send_text(msg)

    def _phrase_timeout(self, token) -> None:
        with self._pending_lock:
            p = self._pending
            if not p or p["token"] is not token:
                return
            self._pending = None
        self._push_live({"type": "notice", "text": "go-phrase timed out"})
        if self._live:
            self._live.send_text(f"[Oziel] No go-phrase came, so {p['summary']} "
                                 "is cancelled. Tell the owner in a few words.")

    def _save_memory(self):
        """Compress the conversation and save it for next time."""
        with self._transcript_lock:
            if not self._transcript:
                return
            text = "\n".join(f"{who}: {t}" for who, t in self._transcript[-40:])
            self._transcript.clear()
        key = self._gemini_key()
        if not key:
            return
        summary = memory.summarise_transcript(text, key)
        if summary:
            memory.add(summary)
            print(f"[memory] saved: {summary[:80]}…")
        learned = memory.extract_facts(text, key)
        if learned["user_facts"] or learned["device_facts"]:
            memory.merge_facts(learned["user_facts"], learned["device_facts"])
        # Automatically back up encrypted memory + history to Cloudflare R2
        self._auto_backup_async()

    def _timer_rang(self, label: str) -> None:
        self._push_live({"type": "notice", "text": f"⏰ {label}"})
        if self._live and self._live.running:
            self._live.send_text(f"[Oziel] The timer '{label}' just went off. "
                                 "Tell the owner.")

    def _on_wake_heard(self) -> None:
        self._show_window()
        self._push_live({"type": "wake"})

    def _to_front(self) -> None:
        """Wake brings the window forward, even over a full-screen app."""
        import os
        import win32con
        import win32gui
        import win32process
        me = os.getpid()
        found = []

        def cb(hwnd, _):
            if (win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd) == "Oziel"
                    and win32process.GetWindowThreadProcessId(hwnd)[1] == me):
                found.append(hwnd)
            return True
        win32gui.EnumWindows(cb, None)
        for hwnd in found[:1]:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            # topmost for a blink, then back: lifts it over everything
            # without pinning it there
            flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
            win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
            win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            hands._focus(hwnd)

    def _learn_wake(self) -> dict:
        """Three chimes, three takes of "Oziel", recorded here on the laptop —
        the takes never go up the socket (upload is muted meanwhile)."""
        live = self._live
        if live:
            live.wait_quiet(10)
            live.set_muted(True)
        try:
            takes = []
            for i in range(3):
                self._push_live({"type": "notice", "text": f"say \u201cOziel\u201d \u00b7 {i + 1} of 3"})
                winsound.Beep(880, 140)
                wav = audio.record_until_silence(max_seconds=3.0, trailing_silence=0.5)
                takes.append(wake.wav_to_pcm(wav))
            ok, info = wake.enroll(takes)
        finally:
            if live:
                live.set_muted(self._muted)
        if ok:
            self._push_live({"type": "setup", "step": "wake"})
            return {"ok": True, "note": info}
        return {"ok": False, "error": info}

    def shutdown(self, *_):
        """Window closed: end the session and wait for its thread, so the
        interpreter never exits with PortAudio callbacks still live."""
        with self._pending_lock:
            self._cancel_timer(self._pending)
            self._pending = None
        if self._live:
            self._live.stop()
            self._live.join(3.0)
        self._save_memory()
        self._sync_meter()
        self._meter.flush()
        self._wake.stop()
        self.hub.stop_stream()
        self.relay.stop()
        if self._tray:
            self._tray.stop()
        self._ui_q.put(None)

    def set_muted(self, muted: bool) -> dict:
        self._muted = bool(muted)
        if self._live:
            self._live.set_muted(self._muted)
        return {"ok": True, "muted": self._muted}

    def _restart_live_soon(self):
        """Stop the session after the tool response flushes; the UI's
        auto-reconnect brings it back with the updated config."""
        def _later():
            time.sleep(0.6)
            if self._live:
                self._live.stop()
        threading.Thread(target=_later, daemon=True).start()

    def _on_tool(self, name: str, args: dict) -> dict:
        if name in hands.NAMES:
            return self._hand(name, args)
        if name == "change_go_phrase":
            return self._change_phrase(str(args.get("new_phrase", "")).strip())
        if name == "set_verbosity":
            level = args.get("level")
            if level not in ("brief", "chatty"):
                return {"ok": False, "error": f"unknown level {level!r}"}
            self.set_verbosity(level)
            self._next_kickoff = "Your reply style just changed. Say 'Done.' in that style."
            self._restart_live_soon()
            return {"ok": True, "note": "reconnecting with the new style"}
        if name == "set_audio_mode":
            mode = args.get("mode")
            if mode not in ("earbuds", "speakers"):
                return {"ok": False, "error": f"unknown mode {mode!r}"}
            with self._cfg_lock:
                self.cfg["echo_guard"] = mode == "speakers"
                config.save(self.cfg)
            self._next_kickoff = f"You're now in {mode} mode. Say 'Done.'"
            self._restart_live_soon()
            return {"ok": True, "note": "reconnecting in the new mode"}
        if name == "sleep":
            if self._live:
                self._live.sleep_after_turn()
            return {"ok": True, "note": "say one or two words; the mic closes as you finish"}
        if name == "learn_wake_word":
            return self._learn_wake()
        if name == "save_name":
            owner = str(args.get("name", "")).strip()
            if not owner or owner.lower().strip(".!") == "oziel":
                return {"ok": False, "error": "That is your own name. Ask the "
                        "owner what to call them and confirm before saving."}
            with self._cfg_lock:
                self.cfg["user_name"] = owner
                config.save(self.cfg)
            self._push_live({"type": "setup", "step": "name"})
            return {"ok": True, "saved": owner}
        if name == "set_voice":
            voice = args.get("voice")
            if voice not in VOICES:
                return {"ok": False, "error": f"unknown voice {voice!r}"}
            with self._cfg_lock:
                switching = voice != self.cfg["voice"]
                self.cfg["voice"] = voice
                config.save(self.cfg)
                complete = self.cfg["setup_complete"]
            self._push_live({"type": "setup", "step": "voice"})
            if switching:
                if complete:
                    self._next_kickoff = (f"You just switched to the {voice} voice. "
                                          "Say a few words in it and ask if it's a keeper.")
                self._restart_live_soon()
                return {"ok": True, "note": "switching now — the session will "
                        "reconnect in the new voice"}
            return {"ok": True, "note": "keeping this voice"}
        if name == "save_phrase":
            phrase = str(args.get("phrase", "")).strip()
            if why := guard.phrase_problem(phrase):
                return {"ok": False, "error": why}
            if secrets.has_secret("confirm_phrase"):
                return {"ok": False, "error": "a go-phrase is already saved — "
                        "changing it needs change_go_phrase"}
            secrets.set_secret("confirm_phrase", phrase)
            self._push_live({"type": "setup", "step": "phrase"})
            return {"ok": True}
        if name == "finish_setup":
            with self._cfg_lock:
                self.cfg["setup_complete"] = True
                config.save(self.cfg)
            self._push_live({"type": "setup", "step": "done"})
            # this session still carries the setup prompt; after the closing
            # words, sleep — the owner's "Oziel" opens a fresh, post-setup one
            if self._live and wake.enrolled():
                self._live.sleep_after_turn()
            return {"ok": True}
        return {"ok": False, "error": f"unknown tool {name!r}"}

    def _push_live(self, evt: dict) -> None:
        """Any thread -> UI, never blocking the caller."""
        self._ui_q.put(evt)

    def _drain_ui(self) -> None:
        """One evaluate_js per burst: batch what is waiting, and keep only the
        newest of each streaming event so a slow webview never backs up."""
        newest_only = ("you", "oziel", "state", "voice")
        while True:
            evt = self._ui_q.get()
            done = evt is None
            batch = [] if done else [evt]
            while True:
                try:
                    nxt = self._ui_q.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    done = True
                    break
                batch.append(nxt)
            last = {}
            for i, e in enumerate(batch):
                if e.get("type") in newest_only:
                    last[e["type"]] = i
            batch = [e for i, e in enumerate(batch)
                     if e.get("type") not in newest_only or last[e["type"]] == i]
            if batch and self._window and not self._closing:
                js = ";".join(f"liveEvent({json.dumps(e)})" for e in batch)
                try:
                    self._window.evaluate_js(js)
                except Exception:
                    self._closing = True  # window disposed mid-session
            if done:
                return

    # ---- settings ----
    def choose_voice(self, slug: str) -> dict:
        if slug in VOICES:
            with self._cfg_lock:
                self.cfg["voice"] = slug
                config.save(self.cfg)
            if self._live and self._live.running:
                self._restart_live_soon()
        return {"ok": True}

    def set_verbosity(self, level: str) -> dict:
        if level in ("brief", "chatty"):
            with self._cfg_lock:
                self.cfg["verbosity"] = level
                config.save(self.cfg)
        return {"ok": True}

    def set_echo_guard(self, on: bool) -> dict:
        with self._cfg_lock:
            self.cfg["echo_guard"] = bool(on)
            config.save(self.cfg)
        if self._live and self._live.running:
            self._restart_live_soon()
        return {"ok": True}

    def set_auto_backup(self, on: bool) -> dict:
        with self._cfg_lock:
            self.cfg["auto_backup"] = bool(on)
            config.save(self.cfg)
        return {"ok": True, "auto_backup": bool(on)}

    def _prove_owner(self, reason: str) -> dict | None:
        """Windows Hello before anything that would wipe the go-phrase —
        otherwise anyone at the keyboard could clear it and set their own.
        None = go ahead; otherwise the refusal for the UI."""
        if not secrets.has_secret("confirm_phrase"):
            return None
        ok = guard.windows_hello(reason)
        if ok:
            return None
        if ok is None:
            return {"ok": False, "error": "Windows Hello isn't set up — add a PIN "
                    "in Settings > Accounts > Sign-in options first"}
        return {"ok": False, "error": "not verified — go-phrase kept"}

    def set_phrase(self, new: str, again: str) -> dict:
        """The settings box: type the new go-phrase twice, then Windows Hello.
        Works whether or not one is set, and if the old one is forgotten —
        the PIN or fingerprint is the proof, not the old phrase."""
        new, again = " ".join((new or "").split()), " ".join((again or "").split())
        if new.lower() != again.lower():
            return {"ok": False, "error": "those two don't match — type it again"}
        current = secrets.get_secret("confirm_phrase")
        if why := guard.phrase_problem(new, current):
            return {"ok": False, "error": why}
        ok = guard.windows_hello("Oziel: confirm it's you to set your go-phrase")
        if ok is False:
            return {"ok": False, "error": "not verified — go-phrase unchanged"}
        if ok is None and current:
            return {"ok": False, "error": "Windows Hello isn't set up — add a PIN in "
                    "Settings > Accounts > Sign-in options, or say "
                    "“change my go-phrase” and give the current one"}
        secrets.set_secret("confirm_phrase", new)
        self._tries.right()
        with self._pending_lock:
            self._cancel_timer(self._pending)
            self._pending = None
        return {"ok": True}

    def minimize_to_tray(self) -> dict:
        """JS calls this on sleep — hide the window, tray icon stays."""
        self._hide_window()
        return {"ok": True}

    def get_usage(self) -> dict:
        self._sync_meter()
        return self._meter.summary()

    def _show_window(self):
        """Bring the window forward (wake or tray click)."""
        if self._window:
            try:
                self._window.show()
                self._window.restore()
            except Exception:
                pass
        self._to_front()

    def _hide_window(self):
        """Minimize to tray on sleep."""
        if self._window:
            try:
                self._window.hide()
            except Exception:
                pass

    def reset_setup(self) -> dict:
        """Wipe everything and start over — powers the Reset button in settings.
        That wipes the go-phrase too, so it needs Windows Hello first."""
        if refused := self._prove_owner("Oziel: confirm it's you to reset Oziel"):
            return refused
        if self._live:
            self._live.stop()
        self._wake.stop()
        with self._cfg_lock:
            self.cfg = dict(config.DEFAULTS)
            config.save(self.cfg)
        secrets.clear_all()
        wake.TEMPLATES.unlink(missing_ok=True)
        self.provider = None
        return {"ok": True}


def _fit_client(window):
    """The window frame steals ~14x37px, so a 800x600 window renders the page
    at 786x563 — the design's bands then fight for the missing pixels. Grow
    the window by whatever the frame took, once, after the page loads."""
    try:
        inner = window.evaluate_js("[innerWidth, innerHeight]")
    except Exception:
        return
    if not inner:
        return
    w, h = inner
    if w and h and (w, h) != (800, 600):
        window.resize(800 + (800 - w), 600 + (600 - h))


def _make_tray_icon(api):
    """System tray icon — Oziel lives here when asleep."""
    try:
        import pystray
        from PIL import Image as PILImage
    except ImportError:
        return None
    # 32×32 amber dot on dark background
    img = PILImage.new("RGB", (32, 32), "#101010")
    for x in range(10, 22):
        for y in range(10, 22):
            if (x - 16) ** 2 + (y - 16) ** 2 <= 36:
                img.putpixel((x, y), (212, 162, 78))

    def on_show(icon, item):
        api._show_window()

    def on_quit(icon, item):
        icon.stop()
        if api._window:
            api._window.destroy()

    menu = pystray.Menu(
        pystray.MenuItem("Show Oziel", on_show, default=True),
        pystray.MenuItem("Quit", on_quit),
    )
    return pystray.Icon("Oziel", img, "Oziel", menu)


def run():
    api = Api()
    api._window = webview.create_window(
        "Oziel",
        url=APP_HTML.as_uri(),
        js_api=api,
        width=800,
        height=600,
        resizable=False,
        background_color="#101010",
    )
    api._window.events.loaded += lambda: _fit_client(api._window)
    api._window.events.closing += lambda: setattr(api, "_closing", True)
    api._window.events.closed += api.shutdown

    # tray icon: runs in its own thread, survives window hide/show
    tray = _make_tray_icon(api)
    if tray:
        api._tray = tray
        threading.Thread(target=tray.run, daemon=True).start()

    api._ui_pump.start()
    webview.start()
    api.shutdown()  # belt and braces if the closed event never fired
