# Session Context, Learnings & Strategy — Oziel (Capstone #1)

**Updated:** 2026-12-25  
**Purpose:** Hand-off notes so any session opened inside `C:\Users\imman\GitHub\Oziel` has the complete strategic context, decisions, hardware constraints, and engineering state.

---

## 1. Builder Goal & Positioning

- **Pivot:** Emmanuel Chukwudebere is pivoting from **Product Designer → Product Engineer**, targeting **AI Product Engineering + Mobile / Systems Product Engineering** roles.
- **Business/licensing model (UPDATED 2026-12-25):** Oziel is a **free, closed-source (proprietary) product** — NOT open-source. Do not market it as MIT/OSS.
- **Portfolio philosophy:** Working, daily-usable products with real benchmarks and security/eval proofs beat passive UX case studies and gimmicky hardware demos.

---

## 2. Portfolio Lineup (5 Capstones — Zero Overlap)

| # | Project | Status | Core AI × Mobile/Systems Primitive |
|---|---|---|---|
| **1** | **Oziel + Oziel Remote** *(this repo)* | **Active — this track** | Free, closed-source phone-to-PC remote control (zero-account E2EE tunnel, browser PWA + optional Android app, vision-grounded clicking, screenshot delivery, parallel/chained actions, v2 ConPTY conductor) |
| **2** | **Zero-Drop AI Voice Memory** | Next session | "Google Recorder for every Android + millisecond-grounded memory" (WAL-style capture, hybrid local/BYOK STT, SQLite FTS5 + vectors, optional Oziel sync) |
| **3** | **Spry Mobile Engine** (`usespry.xyz`) | Already in progress (separate repo) | Bank SMS / receipt / voice → idempotent double-entry ledger + coaching engine |
| **4** | **Plain-English Phone Automator** | Later | Modern Tasker × AI compiler: NL → deterministic, inspectable, offline, zero-token Android trigger-action DAG |
| **5** | **Zero-Leak PDF & Contract Inspector** | Later | On-device OCR/layout + deterministic PII redaction *before* any cloud LLM call + bounding-box citations |

---

## 3. Core Product Decisions Locked (2026-12-25)

1. **Free, NOT open-source:** Ship free compiled desktop daemon + hosted PWA (`oziel.vercel.app`), keeping core implementation proprietary.
   - **Data locality:** The user's **Windows laptop** is the sole source of truth for conversation history, memory, audit logs, trash manifests, saved screenshots, device pairings, and settings. The phone fetches live data over the E2EE tunnel (zero history stored on Oziel servers).
2. **Zero-account, no-email, no-OAuth login:**
   - Hardware-bound Windows Host Identity Keypair (`Ed25519` + `X25519` sealed in DPAPI).
   - First-time pairing via **60 s single-use QR or 8-char short code** + **MitM-proof SAS match** (4-digit/emoji code shown on both laptop and phone) + Windows Hello/Approve click.
   - Returning login via **Passkey / WebAuthn** biometric unlock on phone/browser — zero emails, zero OTP codes, zero Google Auth, zero passwords.
   - Optional offline 12-word recovery phrase + instant device revocation from laptop.
3. **Browser-first (no mandatory app install):**
   - Phone can just open **`https://oziel.vercel.app` (PWA)** and connect through a **blind E2EE outbound tunnel relay** (Cloudflare Workers + Durable Objects) — no port forwarding, no Tailscale requirement, no mixed-content errors.
   - Optional native Android app later shares the exact same protocol for screen-off Foreground Service listening.
4. **Upgraded sight, clicking & screenshot delivery:**
   - Per-Monitor DPI awareness v2 (fixes 125/150/200% click drift).
   - `DwmGetWindowAttribute` + `PrintWindow(PW_RENDERFULLCONTENT)` + multi-monitor + `fast`/`sharp` capture modes.
   - Broadened UIA discovery (`LegacyIAccessible`, `Custom`/`Group`/`Text`/`Image`/`DataItem`/`Pane`) + **Set-of-Mark (SoM) + Gemini Vision `[0..1000]` coordinate grounding** fallback.
   - `click_at`, `scroll`, and **`take_screenshot`** (`save` to `Pictures/Oziel/`, `copy` as clipboard `CF_DIB`, `send_to_phone` binary frame `0x03`).
5. **Parallel actions & chained workflows:**
   - `live.py` dispatches independent tool calls concurrently while serializing UI-focus/input calls behind `_ui_lock`.
   - `run_chain` DAG tool executes multi-step workflows with parallel waves, dependency gating, stop-on-fail, and mid-chain go-phrase pause.

---

## 4. Rejected Ideas (Don't Re-Propose)

- **ThermoLens / DeskDeck / PocketQA / MacroLab (toy demos).**
- **Android Notification & Scam Firewall.**
- **Duplicate Private Finance Ledger** (already building **Spry**).
- **On-Device Semantic Screenshot/Photo Vault** (superseded by Pixel Screenshots / Google Photos Ask Photos / Gemini Android).

---

## 5. Hardware & Environment

- **Windows Host:** i7-8650U, 16 GB RAM, Python 3.13.
- **Android Test Device (Benchmark only — no root dependency):** UMIDIGI A11 (3 GB RAM, Helio G25, LineageOS 23.2 / Android 16). Target `<120 MB` idle / `<160 MB` active PSS for optional native app.
- **Baseline git commit:** `1462474` preserved the pre-M0 work. Current M0 fixes (`secrets.py`, hardened `_read_only`, atomic `config.py`, persistent `guard.Tries`, lazy `touch.py`, non-blocking `live.py`, 94 passing pytest tests) are in the working tree.

---

## 6. M0 / M0.5 Implementation Progress

- ✅ **F-01** DPAPI secret storage + hardened `_read_only()` + stdout redaction (`oziel/secrets.py`, `hands.py`, `config.py`)
- ✅ **F-03** Non-blocking async tool dispatch in `live.py`
- ✅ **F-04** Persistent lockout (`guard.Tries`) + thread locks + atomic `config.save()`
- ✅ **F-06** Shared `_assert_inside_home()` helper
- ✅ **F-07** Lazy UIA COM import in `touch.py`
- ✅ **F-08** `pytest` suite (94 passing tests before M0.5 additions)
- 🔄 **M0.5 (active):** Centralized models (`oziel/providers/models.py`), raw-PCM metering fix, DPI-aware input + `click_at` + `scroll` + `CF_DIB` clipboard, DWM/`PrintWindow` + multi-monitor + `fast`/`sharp` + SoM + vision coordinate grounding + `take_screenshot`, broadened `touch.py`, parallel tool dispatch + `run_chain` DAG tool.
