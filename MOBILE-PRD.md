# Product Requirements Document (PRD): Oziel + Oziel Mobile

**Capstone:** #1 of 5 (AI × Mobile / Systems Portfolio)  
**Owner:** Emmanuel Chukwudebere  
**Status:** Draft v1.0 — Active Build  
**Date:** 2026-12-20  
**Related Docs:** [`PRD.md`](PRD.md) (original desktop vision), [`AUDIT.md`](AUDIT.md) (current codebase audit)

---

## 1. Executive Summary & Positioning

**Oziel Mobile** lets you **run your Windows computer remotely from your Android phone** — by voice, quick controls, live screen peek, and human-in-the-loop approval cards — with **zero monthly subscription**, **no third-party cloud relay owning your data**, and **full coding-session orchestration** built in.

### Why This Beats Existing Tools
| Tool | What It Does | Gap Oziel Mobile Fills |
|---|---|---|
| **Claude Duet** | Proactive mobile agent + remote coding approvals | Closed-source, requires paid Claude Pro/Max/Ultra/Team plan, Anthropic-only, cloud-first |
| **Claude Code Remote (`claude rc`)** | Mirrors one Claude Code terminal to mobile | Coding-only — cannot control Windows apps, files, screen, or media |
| **Happy (OSS)** | E2EE mobile relay for coding CLIs | Terminal/agent wrapper only — no full desktop voice assistant, UIA action ladder, or voiceprint gate |
| **Remote Desktop (AnyDesk / Parsec)** | Raw video streaming + tiny cursor | Painful one-handed on a phone, high bandwidth on cellular, zero AI/voice orchestration |

**Oziel Mobile's wedge:** One **free, open-source, BYOK, provider-swappable** mobile control plane for your **entire computer**: apps, files, browser, media, screen inspection, **risk-gated approvals**, and **ConPTY coding agents**.

---

## 2. Target Hardware & Constraints

- **Host:** Windows 10/11 PC (existing: i7-8650U, 16 GB RAM, Python 3.13 + existing `oziel/` package).
- **Mobile Primary / Worst-Case Benchmark:** Android phone — explicitly benchmarked on **UMIDIGI A11** (3 GB RAM, Helio G25, LineageOS 23.2 / Android 16) so performance holds on low-end devices. *Zero dependency on root or obscure sensors — installs cleanly on any Android 10+ phone.*
- **Network:** Local LAN Wi-Fi **or** direct encrypted overlay (**Tailscale** / WireGuard) over cellular — zero third-party Oziel relay servers required for v1.

---

## 3. Target User & Core Jobs-to-be-Done

1. **Away-from-desk control (kitchen / bed / commute):** *"Oziel, check if my build finished, read the error, open VS Code, and tell me what's on screen."*
2. **Safe remote authorization:** Approve or deny a risky file move, PowerShell command, delete, or `git push` from your phone with **Android BiometricPrompt + go-phrase** — never blindly auto-executed.
3. **Emergency visibility & kill switch:** See every action Oziel takes in real time, peek at the desktop screenshot (~60–120 KB JPEG), pause listening, abort a running tool, or **lock Windows** in one tap.
4. **Hands-free coding conductor (v2):** Run Claude Code / terminal sessions under an Oziel-owned ConPTY, read summaries aloud, inspect diffs on mobile, dictate instructions with read-back confirmation, and get notified when a session finishes or blocks.

---

## 4. System Architecture

```text
┌────────────────────────────────────────────────────────────────┐
│  Android Client (oziel-mobile / Kotlin + Jetpack Compose)      │
│  ────────────────────────────────────────────────────────────  │
│  • Foreground Service (mic + audio + WS, survives screen-off)  │
│  • Audio Engine (16 kHz PCM in / 24 kHz PCM out / barge-in)    │
│  • Presence Orb + Live Transcript + Audio Route (earbuds/spk)  │
│  • Live Tool Feed + Pause / Abort Tool / Lock PC kill-switch   │
│  • Approval Cards (BiometricPrompt + optional go-phrase)       │
│  • Remote Eyes Sheet (on-demand JPEG frame + refresh + zoom)   │
│  • Sessions Tab (v2: ConPTY coding-agent stream & diffs)       │
│  • QR Pairing + Encrypted Keystore Token Storage               │
└───────────────────────────┬────────────────────────────────────┘
                            │  WSS / WS over LAN or Tailscale
                            │  Control: JSON-RPC + seq IDs
                            │  Audio:   Binary PCM frames (1B tag)
                            ▼
┌────────────────────────────────────────────────────────────────┐
│  Windows Host Daemon (oziel/daemon.py — extracted from UI)     │
│  ────────────────────────────────────────────────────────────  │
│  • OzielHub: single state machine & sequence-numbered event bus│
│  • Auth & Pairing Manager (QR nonce, per-device token, revoke) │
│  • Audio Mux (active source: laptop | phone:<device_id>)       │
│  • Non-blocking LiveSession (async tool tasks + abort handles) │
│  • Security Layer (DPAPI secrets, hardened _read_only, audit)  │
│  • Existing engines: hands.py, eyes.py, touch.py, memory.py,   │
│    voiceprint.py, wake.py, usage.py, providers/                │
│  • v2: conductor.py (ConPTY PTY host, human-input-wins)        │
└───────────┬───────────────────────────────────────┬────────────┘
            │ Local IPC / Event Bus                 │ Outbound API
            ▼                                       ▼
┌───────────────────────────┐       ┌────────────────────────────┐
│  Desktop Presence Window  │       │  ModelProvider (BYOK)      │
│  (pywebview thin client)  │       │  Gemini Live / Mistral /   │
└───────────────────────────┘       │  future local fallback     │
                                    └────────────────────────────┘
```

---

## 5. Wire Protocol (v1 — Minimal & Versioned)

**Endpoint:** `ws://<host>:<port>/v1/stream` (default port `8765`, bound to `127.0.0.1` + LAN/Tailscale IP only when pairing enabled — never `0.0.0.0` without auth).

### 5.1 Pairing Flow (Zero Cloud)
1. Host runs `oziel pair` (or clicks **Pair Phone** in Desktop Settings).
2. Host generates a single-use **60-second pairing QR** containing: `{ "v": 1, "urls": ["ws://192.168.x.x:8765", "ws://100.x.y.z:8765"], "code": "<32B base64url>", "host_fp": "<sha256 cert/host key>" }`.
3. Phone scans QR → calls `POST /v1/pair` with `code`, `device_name`, and client public key/nonce → receives a **revocable per-device token** (stored in Android EncryptedSharedPreferences/Keystore; host stores only SHA-256 hash + metadata in `%APPDATA%\Oziel\devices.json`).
4. Subsequent connections authenticate via `Authorization: Bearer <token>` (or WebSocket handshake header) + challenge-response nonce against replay.

### 5.2 Control Frames (JSON Text)
Every server→client event carries `"seq"` (monotonic integer) so mobile can request missed events after Wi-Fi ↔ cellular drops (`hello { last_seq }`).

- **Client → Host:** `hello`, `session.start`, `session.sleep`, `session.mute`, `audio.claim`, `tool.abort`, `approval.respond { id, decision, proof }`, `eyes.capture { into? }`, `system.lock`, `ping`, *(v2: `pty.input`, `pty.interrupt`, `pty.attach`)*.
- **Host → Client:** `state`, `voice`, `you`, `oziel`, `turn`, `interrupted`, `tool.start`, `tool.done`, `approval.request`, `eyes.frame_meta`, `audit.entry`, `notice`, `usage`, `error`, `pong`, *(v2: `pty.output`, `pty.status`)*.

### 5.3 Binary Frames (Low Overhead for Cellular)
1-byte frame tag prefix + raw payload:
- `0x01`: Phone → Host uplink PCM (`16 kHz`, mono, `int16`, 100 ms chunks = 3,200 bytes)
- `0x02`: Host → Phone downlink PCM (`24 kHz`, mono, `int16`)
- `0x03`: Host → Phone JPEG frame (`eyes.py` snapshot, ~60–120 KB)

*Bandwidth discipline:* Local speech gate runs on the phone before sending `0x01` frames, preserving Oziel's cellular-saving guarantee (silence never leaves the phone).

---

## 6. Functional Requirements

### 6.1 P0 — Host Hardening & Headless Refactor (from `AUDIT.md`)
- **FR-1.1:** Fix `AUDIT.md` **F-01** (DPAPI secrets + hardened `_read_only()` blocking `.env`, `.ssh`, `AppData\Oziel`, `env:`, `&` + stdout secret redaction).
- **FR-1.2:** Fix **F-03, F-04, F-06, F-07** (non-blocking async tool tasks + abort handle, persistent lockout, thread locks + atomic `config.save()`, shared `_assert_inside_home()`, lazy UIA import).
- **FR-1.3:** Extract headless `OzielHub` daemon (`oziel/daemon.py`) owning the state machine, reconnect backoff, audio mux, and sequence-numbered replay ring buffer (last 500 events). Desktop `window.py` keeps full feature parity as a thin subscriber.
- **FR-1.4:** Append-only, secret-redacted JSONL audit log (`%APPDATA%\Oziel\audit.jsonl`) tagging every action with `source: desktop | mobile:<name>`.
- **FR-1.5:** Centralize model IDs (`providers/models.py`), fix byte metering (`raw_pcm` vs JSON envelope), and add a `pytest` suite covering policy/security/protocol invariants.

### 6.2 P0 — Android Voice Remote & Kill Switch (M2)
- **FR-2.1:** QR pairing screen + device list/revoke support on both host and Android.
- **FR-2.2:** Native Kotlin + Jetpack Compose app with a **Foreground Service** (`microphone` + `dataSync`/`connectedDevice`) that keeps voice & control alive when the screen turns off or another app is open.
- **FR-2.3:** Audio route selector (`Earbuds / Bluetooth` full-duplex with barge-in vs `Speaker` echo-guard) and push-to-talk / hardware-button wake toggle.
- **FR-2.4:** Real-time **Activity & Control screen**: live orb + transcript, real-time tool execution cards (`name`, summary, status, duration), **Pause/Sleep**, **Abort Running Tool**, and **Lock PC** buttons.
- **FR-2.5:** Resilient reconnect: exponential backoff + `hello { last_seq }` event replay across Wi-Fi ↔ cellular drops, with honest connection-status pill (`LAN` / `Tailscale` / `Reconnecting` / `Offline`).

### 6.3 P1 — Remote Eyes & Risk-Gated Mobile Approvals (M3)
- **FR-3.1:** **Remote Eyes Peek:** Tap **Peek** (or say *"show me my screen"*) to fetch a live compressed `eyes.py` JPEG frame over binary tag `0x03`, with pinch-to-zoom, window picker, and manual refresh (zero continuous video spam).
- **FR-3.2:** **High-Priority Approval Cards:** When `hands.py` returns `needs_go_phrase` while mobile is active, host pushes an `approval.request` notification + modal card showing exact action summary, risk class, and countdown (`45 s` timeout, fail-closed).
- **FR-3.3:** **Two-Factor Mobile Approval:** Risky approval requires **Android `BiometricPrompt` (fingerprint/PIN)** — and for destructive/command actions, optional go-phrase confirmation — before the host executes with `confirmed=True`. Never bypassable by the LLM.
- **FR-3.4:** **Persistent Timers & Proactive Alerts:** Persist timers to disk and push high-priority Android notifications when timers ring or background tools finish.

### 6.4 P1 — Coding-Session Conductor (M4 / v2 Differentiator)
- **FR-4.1:** Host-side `oziel/conductor.py` spawns coding agents (starting with **Claude Code**) inside a Windows **ConPTY** pseudo-terminal — always visible on the desktop, never hidden.
- **FR-4.2:** **Human-input-wins arbitration:** Typing directly on the laptop keyboard immediately yields Oziel control until told *"take over again"* (or tapped on phone).
- **FR-4.3:** Mobile **Sessions Tab**: live tail of active ConPTY output, summarized status badge (`running | waiting input | blocked | done | failed`), dictated follow-up with read-back confirmation, `Ctrl+C` / interrupt button, and push notification on completion/block.

---

## 7. Non-Functional Requirements & Hard Budgets

| Metric | Budget | Verification Target |
|---|---|---|
| **Android resident PSS RAM** | `< 120 MB` idle / `< 160 MB` active audio | Measured via `adb shell dumpsys meminfo` on 3 GB UMIDIGI A11 |
| **Host daemon idle RAM** | `< 350 MB` resident (no local LLM) | Measured via `psutil` on Windows host |
| **Audio uplink (silence)** | `0 KB/s` (gated locally on phone) | Packet/byte counter during 60 s quiet room |
| **Voice E2E latency (LAN)** | `≤ 2.0 s` median end-of-speech → first audio byte on phone | 20-turn measured benchmark script |
| **Reconnect + replay time** | `≤ 3.0 s` after network toggle | Toggle Wi-Fi off→on mid-session; verify zero lost tool events |
| **Security invariant** | `0` risky commands executed unapproved; `0` secrets leaked in `_read_only` | Automated `pytest` adversarial suite + manual pen-check |
| **Cost** | `$0/mo` platform fee (owner BYOK free-tier Gemini / future Mistral) | Accurate raw-PCM meter reported in Desktop + Mobile |

---

## 8. Milestones & Acceptance Criteria

| Milestone | Scope | Done When |
|---|---|---|
| **M0 — Audit Fixes & Safety** | `AUDIT.md` F-01, F-03, F-04, F-06, F-07, F-08, F-09, F-10, F-11 | `pytest` green; secret-path `_read_only` tests blocked; `import oziel.hands` < 1 s; non-blocking tool execution verified |
| **M1 — Headless Daemon + WS Protocol** | `oziel/daemon.py`, pairing CLI/QR, WS server, replay ring, desktop thin client | Python CLI test client pairs via token, sends audio, receives replies + tool events + replay after forced disconnect; desktop UI still works identically |
| **M2 — Android Voice Remote** | `oziel-mobile/` Kotlin/Compose app, Foreground Service, QR pair, voice loop, tool feed, kill switches | Install APK on phone, lock screen, say *"Oziel, check battery and open Notepad"* → executes on PC and speaks reply back on phone; RAM < 160 MB on A11 |
| **M3 — Remote Eyes + Approvals** | JPEG peek sheet, `approval.request` push notifications, `BiometricPrompt` gate, persistent timers | Trigger `delete` / non-read-only `run_command` remotely → blocked until biometric-approved; timeout fails closed; Eyes frame loads < 1.5 s |
| **M4 — ConPTY Conductor (v2)** | `conductor.py` + Mobile Sessions tab | Complete one real coding task on laptop away from keyboard using phone monitoring + dictation + completion alert |

---

## 9. Out of Scope (v1)

- Public multi-tenant cloud relay / user accounts / subscription billing (Tailscale/LAN covers v1 at `$0`).
- iOS client (Android first; clean JSON/binary protocol keeps iOS easy later).
- Full 60 FPS remote desktop video streaming (on-demand `eyes.py` snapshots + voice + UIA beats tiny-screen remote video on cellular).
- Replacing `Spry` or building **Capstone #2 (Zero-Drop Voice Memory)** inside this repo (keep clean optional API seam later).

---

## 10. Open Design Decisions to Confirm Before M2

1. **Android transport encryption on LAN:** Require **Tailscale** (free WireGuard E2EE out of the box) as primary remote transport + self-signed pinned TLS on local LAN? *(Recommended: yes — zero third-party relay and real E2EE on day one.)*
2. **Audio mode default on phone:** Default to `earbuds` (full-duplex barge-in) or `speakers` (echo-guard)? *(Recommended: detect Bluetooth/headset route automatically — earbuds full-duplex, built-in speaker echo-guard.)*
3. **Destructive mobile approval:** Biometric-only for quick one-handed approvals, or **Biometric + typed/spoken go-phrase** for `run_command` / `delete`? *(Recommended: Biometric alone for medium-risk, Biometric + go-phrase for arbitrary `run_command` & `delete`.)*
