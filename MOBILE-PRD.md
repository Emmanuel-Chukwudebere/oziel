# Product Requirements Document (PRD): Oziel + Oziel Remote

**Capstone:** #1 of 5 (AI × Mobile / Systems Portfolio)  
**Owner:** Emmanuel Chukwudebere  
**Distribution:** **Free, closed-source** (proprietary desktop binary + hosted PWA client; BYOK free-tier AI)  
**Status:** Draft v2.0 — Active Build  
**Date:** 2026-12-25  
**Related Docs:** [`PRD.md`](PRD.md) (original desktop vision), [`AUDIT.md`](AUDIT.md) (codebase audit), [`CONTEXT.md`](CONTEXT.md) (strategy & learnings)

---

## 1. Executive Summary & Positioning

**Oziel Remote** lets you **run your Windows computer remotely from your phone — directly in any mobile browser (no app install required) or via the optional Android app** — using voice, quick controls, live screenshots, risk-gated approvals, and coding-session orchestration.

It is **free to use**, **closed-source**, collects **zero email addresses or passwords**, and routes traffic through an **end-to-end encrypted (E2EE) outbound tunnel** so the relay never sees your audio, screenshots, or commands.

### Why This Beats Existing Tools
| Tool | What It Does | Gap Oziel Remote Fills |
|---|---|---|
| **Claude Duet** | Proactive mobile agent + remote coding approvals | Paid Pro/Max/Ultra/Team plan required, Anthropic-only, cloud-first, coding/chat focused |
| **Claude Code Remote (`claude rc`)** | Mirrors one Claude Code terminal to mobile | Coding-only — cannot control Windows apps, files, screen, or media |
| **Happy** | E2EE relay for coding CLIs | Terminal/agent wrapper only — no full desktop voice assistant, vision-grounded clicking, or voiceprint gate |
| **Remote Desktop (AnyDesk / Parsec)** | Raw video stream + tiny cursor | Painful one-handed on a phone, heavy bandwidth on cellular, zero AI/voice orchestration |

**Oziel Remote's wedge:** **Free + zero-account + browser-first (PWA) + E2EE tunnel** controlling your **entire Windows computer** (apps, files, browser, vision-grounded UI clicking, screenshots sent to your phone, risk-gated approvals, and v2 ConPTY coding agents).

---

## 2. Target Hardware & Constraints

- **Host:** Windows 10/11 PC (existing: i7-8650U, 16 GB RAM, Python 3.13 + `oziel/` package).
- **Primary Remote Client:** **Mobile Web App (PWA)** at `https://oziel.vercel.app` (Chrome on Android, Safari on iOS — **no app install required**).
- **Optional Enhanced Client:** Native Android app (for background screen-off Foreground Service & hardware-button wake), sharing the exact same E2EE protocol and benchmarked on **UMIDIGI A11** (3 GB RAM, Helio G25, LineageOS 23.2 / Android 16).
- **Network:** Outbound-only **E2EE Tunnel Relay** (works on ANY mobile network/Wi-Fi with zero port forwarding and zero Tailscale install) + optional WebRTC/LAN direct fast-path.

---

## 3. Zero-Account Login & Security Model (No Email, No Codes, No OAuth)

Users **never** give an email, password, phone number, SMS/email OTP, or Google account.

### 3.1 Root of Trust — Hardware-Bound Identity
- On first launch on Windows, Oziel generates a **Host Identity Keypair**:
  - `Ed25519` (signing device certificates & challenge responses)
  - `X25519` (ephemeral E2EE key agreement)
  - Private keys sealed in **Windows DPAPI** (bound to user account + OS).
- An **optional offline 12-word Recovery Phrase** (or printable Recovery QR) is offered once so users can restore identity if they replace their laptop — zero server-side reset flow needed.

### 3.2 First-Time Device Pairing (Web PWA or Android App)
1. User clicks **Pair Phone** on the laptop (or runs `oziel pair`).
2. Laptop displays a single-use **60-second QR code** AND an **8-character short code** (e.g. `7K4M-9Q2P` if typing instead of scanning):
   ```json
   { "v": 1, "relay": "wss://relay.oziel.dev", "pid": "<pairing_id>", "hfp": "<host_pubkey_sha256>", "eph": "<x25519_pub_b64>" }
   ```
3. Phone opens `https://oziel.vercel.app/pair` (via QR or typing the URL + short code).
4. Phone generates a **non-extractable device keypair** (WebCrypto `ECDSA P-256` / `X25519` persisted in IndexedDB on web, or **Android Keystore** on native app).
5. **MitM-Proof SAS Confirmation:** Both screens compute and display the **same 4-digit code + 2 emoji** derived from `HKDF(X25519_shared, host_pub, client_pub, pairing_id)`. User verifies they match and clicks **Approve** on the laptop (confirmed via Windows Hello if enabled).
6. Host signs and sends a **revocable Device Capability Token** over the newly encrypted channel.

### 3.3 Returning Login (Zero Email, Zero Friction)
- **Web / PWA:** User opens `https://oziel.vercel.app` → taps **Unlock** → **Passkey (WebAuthn — Face ID / Fingerprint / Device PIN)** unlocks the local device credential and signs a fresh server challenge over the E2EE tunnel.
- **No password, no phishing, no email inbox, no OAuth tracking.**
- **Revocation:** Laptop shows all paired devices with last-seen time & one-click **Revoke** (instant cryptographic cutoff; host deletes the device's public key hash).
- **Brute-force protection:** Short pairing codes expire in 60 s, single-use, max 3 wrong attempts triggers lockout (persisted via `guard.Tries`).

---

## 4. Tunnel & Dual-Client Architecture

Why a blind E2EE relay instead of `ws://192.168.x.x:8765`?
- An **`https://` website cannot open `ws://` LAN sockets** (browser mixed-content block), and self-signed LAN TLS certs fail browser trust.
- An outbound-only **`wss://` tunnel** solves **NAT, firewalls, cellular networks, mixed-content, and zero-install UX** in one move.

```text
┌────────────────────────────────────────────────────────────────┐
│  Phone Browser (PWA: oziel.vercel.app)  [OR Android APK]     │
│  • WebCrypto E2EE (X25519 + AES-256-GCM) + IndexedDB keys      │
│  • Passkey (WebAuthn) returning unlock                         │
│  • AudioWorklet (16 kHz PCM in / 24 kHz PCM out / speech gate) │
│  • Presence Orb + Live Transcript + Tool/Chain Progress Cards  │
│  • Screenshot Inbox (receives live PNG/JPEG + pinch-to-zoom)   │
│  • Approval Cards (Biometric/Passkey + go-phrase for high risk)│
│  • Pause / Abort Chain / Lock PC kill-switch                   │
└───────────────────────────┬────────────────────────────────────┘
                            │  wss://relay.oziel.dev (E2EE ciphertext ONLY)
                            ▼
┌────────────────────────────────────────────────────────────────┐
│  Blind E2EE Tunnel Relay (Cloudflare Worker + Durable Object)  │
│  • Routes opaque ciphertext frames by host_id + room           │
│  • Enforces rate limits, pairing TTL, and signature checks     │
│  • ZERO access to audio, screenshots, commands, or keys        │
└───────────────────────────┬────────────────────────────────────┘
                            │  Outbound wss:// (no open ports!)
                            ▼
┌────────────────────────────────────────────────────────────────┐
│  Windows Host Daemon (oziel/daemon.py — proprietary binary)    │
│  • OzielHub: state machine, seq-numbered replay ring (500 ev)  │
│  • DeviceAuth: Ed25519/X25519 keys, SAS verify, token revoke   │
│  • Audio Mux: laptop | web:<device> | android:<device>         │
│  • LiveSession: parallel non-blocking tools + chain DAG engine │
│  • Upgraded Eyes/Touch: DPI-aware, DWM capture, SoM + Vision   │
│    grounding, click_at/scroll, screenshot save/copy/send       │
│  • Security Layer: DPAPI secrets, hardened _read_only, audit   │
│  • v2: conductor.py (ConPTY coding-agent host, human-wins)     │
└────────────────────────────────────────────────────────────────┘
```

*Note:* For same-Wi-Fi power users, WebRTC DataChannel (signaled via the same relay) or direct LAN/Tailscale serves as an optional low-latency fast-path.

---

## 5. Upgraded Sight, Clicking & Screenshot Delivery

### 5.1 Root Causes Fixed
- **DPI coordinate mismatch** (125% / 150% / 200% Windows scaling made `SetCursorPos` miss UIA rects) → **Per-Monitor DPI Awareness v2** (`SetProcessDpiAwarenessContext(-4)`).
- **Window capture shadow/occlusion bugs** → **`DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)`** + **`PrintWindow(PW_RENDERFULLCONTENT)`** fallback + **multi-monitor support**.
- **Blurry screenshots (`1280px, q55`)** → **`fast`** (`1280px, q60`) for quick glance vs **`sharp`** (`1920px, q84` / PNG) for reading code, small buttons, and coordinate grounding.
- **UIA blind spots** (Electron, Chrome canvas, Spotify, Discord, custom Win32/Qt controls) → broadened control types (`Custom`, `Group`, `Text`, `Image`, `DataItem`, `Document`, `Pane` when named/actionable) + `LegacyIAccessiblePattern` fallback + **Set-of-Mark (SoM) vision grounding (`eyes.locate_target`)** returning exact `[0..1000]` coordinates mapped to screen pixels.
- **No direct mouse primitives** → `click_at(x, y, button="left|right|double")`, `scroll(direction, amount, into)`.
- **No screenshot output** → **`take_screenshot`** tool supporting `save` (`Pictures/Oziel/`), `copy` (clipboard `CF_DIB` ready to paste into WhatsApp/Slack/Discord/email), and **`send_to_phone`** (streams binary frame `0x03` directly to the connected web/mobile client!).

---

## 6. Parallel Actions & Multi-Step Action Chains

- **Concurrent Tool Dispatch (`live.py`):** When the model returns multiple tool calls in a single turn, **independent non-UI tools run in parallel** (e.g., `status` + `volume` + `take_screenshot` at once), while **UI-focus/input tools** (`type_text`, `click`, `click_at`, `press_keys`, `scroll`, `window`, `open_app`) serialize safely behind a single `_ui_lock` so actions never fight over focus or clipboard.
- **`run_chain` DAG Tool (`hands.py`):** Explicit multi-step workflow executor supporting:
  - `steps: [{ id, tool, args, depends_on?: [...], on_error?: "stop" | "continue" }]`
  - **Parallel wave execution** — all ready steps with satisfied dependencies execute simultaneously.
  - **Strict dependency gating** — downstream steps are skipped cleanly if a prerequisite fails (`ok: false`).
  - **Mid-chain go-phrase pause** — if any step triggers `needs_go_phrase`, dependent steps halt and return the approval request without ever bypassing security.
  - **Abort support** — cancelling a chain interrupts pending waves cleanly.

---

## 7. Wire Protocol (v1 — E2EE Envelope)

All payloads over the relay are wrapped in an E2EE frame:
`{ "sid": "<session_id>", "ctr": <nonce_u64>, "ct": "<base64url AES-256-GCM ciphertext>" }`

Inside the decrypted payload:
- **Control JSON (seq-numbered for reconnect replay):**
  - Client → Host: `hello`, `session.start`, `session.sleep`, `session.mute`, `audio.claim`, `tool.abort`, `chain.abort`, `approval.respond`, `eyes.capture`, `system.lock`, `ping`, *(v2: `pty.input`, `pty.interrupt`, `pty.attach`)*.
  - Host → Client: `state`, `voice`, `you`, `oziel`, `turn`, `interrupted`, `tool.start`, `tool.done`, `chain.progress`, `approval.request`, `eyes.frame_meta`, `audit.entry`, `notice`, `usage`, `error`, `pong`.
- **Binary payloads (1-byte tag prefix inside E2EE):**
  - `0x01`: Phone → Host PCM (`16 kHz`, mono, `int16`)
  - `0x02`: Host → Phone PCM (`24 kHz`, mono, `int16`)
  - `0x03`: Host → Phone Screenshot (`JPEG/PNG` bytes for `take_screenshot` / `eyes.capture`)

---

## 8. Milestones & Acceptance Criteria

| Milestone | Scope | Done When |
|---|---|---|
| **M0 — Security, Sight, Clicking & Chains** | `AUDIT.md` P0/P1 fixes + centralized models + DPI/DWM/SoM `eyes.py` + broader `touch.py` + `take_screenshot` + `click_at` + `scroll` + parallel `live.py` + `run_chain` DAG + `pytest` | Full `pytest` suite green; secret-path `_read_only` blocked; `click` falls back to vision grounding; `take_screenshot` saves/copies/emits; parallel & chained actions proven in tests |
| **M1 — Headless Daemon + Device Key Auth** | `oziel/daemon.py`, `oziel/pairing.py` (Ed25519/X25519 + SAS + short code + revoke), local WS + replay ring, desktop thin client | Pair a client via QR/short code + SAS match, execute commands, stream screenshot bytes, replay missed events after disconnect |
| **M2 — Blind E2EE Relay + Mobile Web PWA** | Cloudflare Worker + Durable Object relay (`wss://`), `oziel.vercel.app` PWA (WebCrypto E2EE + Passkey unlock + AudioWorklet + Screenshot inbox + Kill switches) | Open URL on phone (no app install!), pair in <15 s with zero email/OAuth, talk to control laptop, receive screenshot, lock PC |
| **M3 — Native Android Upgrade (Optional)** | Kotlin/Compose app sharing same E2EE protocol (screen-off Foreground Service + `BiometricPrompt` + hardware wake) | `<120 MB` idle / `<160 MB` active PSS RAM on 3 GB UMIDIGI A11 |
| **M4 — ConPTY Coding Conductor (v2)** | `oziel/conductor.py` + Sessions tab on PWA/Android | Direct one real Claude Code session away from keyboard via phone |

---

## 9. Non-Functional Budgets

| Metric | Budget |
|---|---|
| **Host daemon idle RAM** | `< 350 MB` resident (no local LLM) |
| **Audio uplink (silence)** | `0 KB/s` (gated locally in browser/phone) |
| **Voice E2E latency** | `≤ 2.2 s` median via relay / `≤ 2.0 s` LAN |
| **Screenshot send size** | `~70–120 KB` (`fast`) / `~220–450 KB` (`sharp`) |
| **Reconnect + replay** | `≤ 3.0 s` after network switch |
| **Auth / Privacy invariant** | `0` emails/passwords collected; `0` plaintext keys in relay; `0` unapproved risky commands |
| **Platform fee** | `$0/mo` for users (free product, BYOK free-tier AI) |
