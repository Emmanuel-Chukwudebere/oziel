# Session Context, Learnings & Strategy — Oziel (Capstone #1)

**Saved:** 2026-12-20  
**Purpose:** Hand-off notes so any future session opened inside `C:\Users\imman\GitHub\Oziel` has the full strategic context, competitive research, hardware constraints, and engineering learnings from the initial planning & audit session.

---

## 1. Builder Goal & Positioning

- **Pivot:** Emmanuel Chukwudebere is pivoting from **Product Designer → Product Engineer**, targeting **AI Product Engineering + Mobile / Systems Product Engineering** roles.
- **Portfolio philosophy (2026/2027 hiring bar):** Working, installable, daily-usable products with real benchmarks and security/eval proofs beat passive UX case studies and gimmicky hardware demos.
- **Hard constraint:** Do **not** build web-only CRUD dashboards or tinkerer stunts. Build genuinely **usable, technically challenging** products across mobile + systems + real AI engineering.

---

## 2. Portfolio Lineup (5 Capstones — Zero Overlap)

| # | Project | Status | Core AI × Mobile/Systems Primitive |
|---|---|---|---|
| **1** | **Oziel + Oziel Mobile** *(this repo)* | **Active — this track** | Free, open-source phone-to-PC remote control & autonomous coding-agent conductor (E2EE daemon, non-blocking Live audio loop, ConPTY arbitration, biometric/go-phrase gate) |
| **2** | **Zero-Drop AI Voice Memory** | Next session | "Google Recorder for every Android + millisecond-grounded memory" (WAL-style resilient capture, hybrid local/BYOK STT, SQLite FTS5 + vectors, optional Oziel sync) |
| **3** | **Spry Mobile Engine** (`usespry.xyz`) | Already in progress (separate repo) | Bank SMS / receipt / voice → idempotent double-entry ledger + anomaly/coaching engine (no Plaid lock-in) |
| **4** | **Plain-English Phone Automator** | Later | Modern Tasker × AI compiler: plain English → deterministic, inspectable, offline, zero-token Android trigger-action DAG |
| **5** | **Zero-Leak PDF & Contract Inspector** | Later | On-device OCR/layout + deterministic PII redaction *before* any cloud LLM call, clause risk/diff engine, PDF bounding-box citations |

---

## 3. Ideas Explicitly Rejected (and Why — Don't Re-Propose)

- **ThermoLens / DeskDeck / PocketQA / MacroLab (toy demos):** Felt like portfolio stunts / tinkerer gimmicks rather than products real users would install and use every day.
- **Android Notification & Scam Firewall:** Valid problem, but Emmanuel explicitly doesn't want to build it.
- **Duplicate Private Finance Ledger:** Already building **Spry** (`usespry.xyz`).
- **On-Device Semantic Screenshot/Photo Vault:** Killed by OS incumbents — **Pixel Screenshots** (Gemini Nano + secure cloud hybrid), **Google Photos Ask Photos**, and the **Gemini Android app** make standalone photo search un-defendable.

---

## 4. Competitive Learnings for Oziel Mobile (#1)

- **Claude Duet:** Strong proactive mobile agent + remote coding approvals — **but** closed-source, Anthropic-only, cloud-first, and bundled inside paid Pro/Max/Ultra/Team plans.
- **Claude Code Remote (`claude rc`):** Official terminal mirror — coding-only, cannot run desktop apps, files, media, or screen peek.
- **Happy (MIT OSS):** Good E2EE relay for coding CLIs (`Claude Code`, `Codex`, `Grok`) — still agent-CLI-only, no full desktop assistant, UIA action ladder, or local voiceprint gate.
- **Remote Desktop (AnyDesk/Parsec):** Raw video + tiny cursor — awful one-handed on cellular, no voice/AI orchestration.
- **Oziel Mobile's wedge:** **Free + open-source + BYOK + provider-swappable**, running the **entire Windows computer** remotely from Android (voice, apps, files, browser, `eyes.py` peek, risk-gated approvals, and v2 ConPTY coding conductor) with zero subscription and zero third-party cloud relay owning audio/screenshots.

*(Note for future #2 session — Voice Memory: **Google Recorder** is the free offline gold standard but Pixel-locked; **Otter/AudioPen/Voicenotes/Granola** are cloud/subscription-centric; **Limitless/Plaud** require external hardware; Play Store Whisper apps are fragile flat-text utilities. #2 wins on non-Pixel resilience + zero-drop WAL capture + exact-millisecond citations + BYOK hybrid routing.)*

---

## 5. Hardware & Local Environment Reality

- **Windows Host:** i7-8650U, 16 GB RAM, Python 3.13. All core Oziel deps already import cleanly (`webview`, `sounddevice`, `numpy`, `websockets`, `onnxruntime`, `win32gui`, `pycaw`, `psutil`, `mss`, `pystray`, `PIL`, `comtypes`).
- **Android Test Device (Worst-Case Benchmark):** Rooted **UMIDIGI A11** (3 GB RAM / 64 GB eMMC, Helio G25, LineageOS 23.2 / Android 16, Magisk 31.1).
  - **Key framing:** Do **not** depend on root or the A11's IR thermometer! Treat the 3 GB Helio G25 strictly as a **worst-case performance benchmark** — if Oziel Mobile runs under `<120 MB` idle / `<160 MB` active PSS RAM there, it flies on any modern Android 10+ phone.
  - Platform tools (`adb.exe`) exist locally at `C:\Users\imman\GitHub\Playground\umidigi-a11\tools\platform-tools\adb.exe`.
- **Uncommitted Pre-Existing Work (Handle Carefully!):** Before touching code, note these were already dirty in `git status`:
  - Modified: `oziel/hands.py`, `oziel/live.py`, `oziel/ui/app.html`, `oziel/ui/window.py`, `requirements.txt`
  - Untracked: `oziel/eyes.py`, `oziel/memory.py`, `oziel/usage.py`
  - **Recommendation:** Commit a clean baseline snapshot (or branch) before starting M0 fixes so nothing prior is lost.

---

## 6. Key Engineering Learnings from the Audit (See [`AUDIT.md`](AUDIT.md))

1. **Chained P0 vulnerability verified live:** `_read_only()` in `oziel/hands.py` allowed `get-content` on `.env`, `.ssh/id_rsa`, `env:`, `dir .env`, and `get-service & calc`. Combined with plaintext `gemini_api_key` and plaintext `confirm_phrase` in `%APPDATA%\Oziel\config.json`, a prompt-injected read could steal both secrets with zero approval.
2. **UI-coupled state machine:** Auto-reconnect (`setTimeout(goLive, 600)`) lives in `oziel/ui/app.html`, not Python — must extract a headless `OzielHub` daemon (`oziel/daemon.py`) before building mobile.
3. **Blocking Live WS receiver:** `live.py` awaits `run_in_executor(..., self._on_tool, ...)` inline inside `async for raw in ws`, stalling barge-in (`interrupted`), `goAway`, and keepalives during long commands (`winget` up to 600 s).
4. **Eager COM generation stall:** `oziel/touch.py` runs `cc.GetModule("UIAutomationCore.dll")` at import time — observed ~18 s stall on `import oziel.hands`. Lazy-load inside `uia()`.
5. **Other verified hygiene issues:** `do_make_folder()` `.startswith(str(HOME))` prefix bypass, in-memory `guard.Tries` lockout (resets on restart), ungated `_pending` / `_transcript` mutations across threads, dual-mic contention during `_learn_wake()`, `~33%` uplink overcount in `usage.py` (counts base64 JSON instead of raw PCM), mismatched model IDs (`3.5-flash-lite` vs `3.1-flash-lite`), duplicate `_gemini_key()`, ephemeral timers, zero automated tests.

---

## 7. Next Action & Open Decisions (from [`MOBILE-PRD.md`](MOBILE-PRD.md))

Before starting **M0** (audit hardening + `pytest` suite), confirm these 3 defaults (or accept recommended):
1. **Remote transport:** **Tailscale** (free WireGuard E2EE, zero third-party relay) primary + pinned self-signed TLS on LAN. *(Recommended)*
2. **Phone audio mode:** Auto-detect route (`earbuds`/BT = full-duplex barge-in; `speaker` = echo-guard). *(Recommended)*
3. **Mobile approval tier:** Biometric-only for medium risk; **Biometric + go-phrase** for `run_command` & `delete`. *(Recommended)*

**Resume prompt for a fresh session in `Oziel`:**
> `Read CONTEXT.md, AUDIT.md, and MOBILE-PRD.md. Confirm our M0 scope, preserve pre-existing uncommitted work cleanly, and start M0 (fixing F-01/F-03/F-04/F-06/F-07 + pytest suite).`
