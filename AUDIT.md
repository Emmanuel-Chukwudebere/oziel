# Oziel — Engineering & Security Audit

**Audit Date:** 2026-12-20  
**Target:** `C:\Users\imman\GitHub\Oziel` (HEAD `b6372f9`)  
**Scope:** Security, concurrency, architecture, reliability, cost accuracy, performance, and readiness for **Oziel Mobile** (Capstone #1).  
**Method:** Static review of all Python modules + `ui/app.html`, live dependency check, and live verification of `_read_only()` policy behavior.

---

## Executive Summary

Oziel has an unusually strong foundation: a clean full-duplex Gemini Live voice loop (`live.py`), hand-rolled local WeSpeaker ResNet34-LM voiceprint verification (`voiceprint.py`), two-stage local wake word (`wake.py`), UIA-based targeted automation (`touch.py` + `hands.py`), cellular-tuned screenshots (`eyes.py`), and a thoughtful go-phrase consent gate (`guard.py`).

However, **four P0/P1 issues must be fixed before exposing Oziel to remote mobile control**:
1. **Chained secret-exfiltration bypass (P0):** `run_command`'s `_read_only()` allowlist permits `get-content` / `dir` / `get-childitem` on `%APPDATA%\Oziel\config.json`, `.env`, and `.ssh`, exposing **both the Gemini API key and the plaintext go-phrase** to the cloud LLM with zero confirmation.
2. **UI-coupled daemon & reconnect lifecycle (P0 for Mobile):** Session orchestration, auto-reconnect, and sleep handoff live across `oziel/ui/window.py` and `oziel/ui/app.html` (`setTimeout(goLive, 600)`), blocking headless mobile control.
3. **Blocking tool execution inside the Live WebSocket receiver (P1):** Long tool calls (`run_command`, `open_app`, `look`) stall `receiver()` from reading `interrupted`, `goAway`, and keepalives — causing drops on cellular/long tasks.
4. **Zero automated tests & import-time COM hang (P1):** `touch.py` runs `cc.GetModule("UIAutomationCore.dll")` at module import time (observed **~18 s import stall** when importing `oziel.hands`), and no unit/security test suite exists yet.

---

## Verified Findings (Severity-Ranked)

### P0 — Critical Security & Architecture Blockers

#### F-01: `_read_only()` Allows Reading Secrets (Including the Plaintext Go-Phrase)
- **Where:** [hands.py](file:///C:/Users/imman/GitHub/Oziel/oziel/hands.py#L147-L169), [config.py](file:///C:/Users/imman/GitHub/Oziel/oziel/config.py#L13-L41)
- **Verified:** Executing `_read_only()` directly returned `True` for:
  - `get-content C:/Users/imman/GitHub/Oziel/.env`
  - `get-content C:/Users/imman/.ssh/id_rsa`
  - `get-childitem env:`
  - `get-wmiobject win32_process | select-object commandline`
  - `dir c:\users\imman\.env`
  - `get-service & calc` (single `&` is not blocked)
- **Impact:** Unlike `resolve()` (which blocks `AppData`), `run_command` has no path restriction. Prompt injection via a web page/window read (`read_text`) or model mistake can call `get-content C:\Users\<user>\AppData\Roaming\Oziel\config.json` and retrieve **both `gemini_api_key` and `confirm_phrase` in plaintext**, completely defeating the go-phrase gate.
- **Fix:**
  1. Move `gemini_api_key` and mobile device secrets to **Windows Credential Manager / DPAPI** (`keyring` or `CryptProtectData`).
  2. Never store `confirm_phrase` in plaintext inside a file readable by tools — keep a salted verifier (or normalize + HMAC-SHA256 n-grams) and block `%APPDATA%\Oziel`, `.env`, `.ssh`, `.aws`, and `env:` in `run_command` unconditionally (require explicit owner confirmation + redact secret patterns from stdout/stderr before returning to the LLM).
  3. Block standalone `&` (PowerShell call operator), `cmd`, `curl`, `Invoke-WebRequest`, and `env:` in `_read_only()`.

#### F-02: Lifecycle & Reconnect Coupled to WebView2 (`window.py` + `app.html`)
- **Where:** [window.py](file:///C:/Users/imman/GitHub/Oziel/oziel/ui/window.py#L683-L690), [app.html](file:///C:/Users/imman/GitHub/Oziel/oziel/ui/app.html#L579-L582)
- **Evidence:** `_restart_live_soon()` stops `self._live` and relies on JS in `app.html` (`if (fails++ < 3) setTimeout(goLive, 600)`) to reconnect.
- **Impact:** Oziel cannot run headless as a background daemon serving both desktop UI and an Android phone simultaneously.
- **Fix:** Extract a headless `OzielHub` / `Daemon` class (`oziel/daemon.py`) that owns the state machine (`ASLEEP | CONNECTING | LISTENING | SPEAKING | PAUSED | ERROR`), session restarts, reconnect backoff, audio routing mux (`laptop | phone`), and a sequence-numbered event bus. Both `window.py` (pywebview) and the WebSocket server (Android) become thin subscribers.

---

### P1 — High-Priority Reliability, Security & Concurrency Bugs

#### F-03: `receiver()` Blocks on Tool Execution
- **Where:** [live.py](file:///C:/Users/imman/GitHub/Oziel/oziel/live.py#L357-L369)
- **Issue:** `await loop.run_in_executor(None, self._on_tool, ...)` runs directly inside `async for raw in ws:`. While a tool runs (`run_command` up to 45 s, `winget` up to **600 s**, `look` up to 30 s, `open_app` up to 10 s), the websocket receiver stops consuming frames — blocking `interrupted` (barge-in), `goAway`, and `ping/pong` keepalives (20 s timeout!).
- **Fix:** Spawn tool calls as background `asyncio.create_task()` jobs with a send lock for `ws.send()`, emit live `{type: "tool_start" | "tool_done", id, name}` events (which Mobile also displays!), and return cancellation handles for the Abort/Kill switch.

#### F-04: In-Memory Lockout & Ungated Thread Races
- **Where:** [guard.py](file:///C:/Users/imman/GitHub/Oziel/oziel/guard.py#L43-L67), [window.py](file:///C:/Users/imman/GitHub/Oziel/oziel/ui/window.py#L371), [window.py](file:///C:/Users/imman/GitHub/Oziel/oziel/ui/window.py#L446-L450), [window.py](file:///C:/Users/imman/GitHub/Oziel/oziel/ui/window.py#L593-L596)
- **Issues:**
  - `guard.Tries` resets to `0` on app restart (trivial lockout bypass).
  - `self._pending = None` at `window.py:371` runs without `self._pending_lock`.
  - `self._transcript` is appended on the live thread and cleared on the `_handoff` thread without a lock.
  - Replaced `threading.Timer` instances in `_hand()` / `_change_phrase()` aren't explicitly cancelled (they rely on token check, which works, but leaves timers dangling).
- **Fix:** Persist `lockout_until` and `wrong_tries` in state storage; guard `_pending`, `_transcript`, and `cfg` writes with explicit locks; use atomic temp-file-rename saves in `config.save()`.

#### F-05: Dual-Mic Contention During Wake Enrollment
- **Where:** [window.py](file:///C:/Users/imman/GitHub/Oziel/oziel/ui/window.py#L640-L661)
- **Issue:** `_learn_wake()` calls `live.set_muted(True)`, which stops *uploading* audio but leaves `LiveSession`'s `sd.RawInputStream` **open**. Then `audio.record_until_silence()` opens a second `sd.InputStream` concurrently — fragile on Windows exclusive/Bluetooth drivers.
- **Fix:** Pause/close the active capture handle (or route audio from a single central mic ring-buffer) while recording wake takes.

#### F-06: `do_make_folder()` Prefix Check Bypass
- **Where:** [hands.py](file:///C:/Users/imman/GitHub/Oziel/oziel/hands.py#L835-L838)
- **Issue:** `str(target).startswith(str(HOME))` permits sibling prefixes like `C:\Users\imman2\...` (unlike `resolve()` at line 209, which properly uses `HOME in p.parents`).
- **Fix:** Replace with a shared `_assert_inside_home(target: Path)` helper using `target == HOME or HOME in target.parents` and rejecting `AppData`.

#### F-07: Import-Time COM Generation Stall (`~18 s`)
- **Where:** [touch.py](file:///C:/Users/imman/GitHub/Oziel/oziel/touch.py#L24-L25)
- **Verified:** Importing `oziel.hands` stalled ~18 seconds in test execution because `cc.GetModule("UIAutomationCore.dll")` executes eagerly at import time.
- **Fix:** Lazy-initialize the UIA module inside `uia()` behind a module lock, keeping daemon startup and unit-test imports near-instant (<200 ms).

#### F-08: Zero Automated Tests
- **Where:** Repository root (`*test*` search returned zero files).
- **Impact:** Security policy (`_read_only`, `resolve`, `phrase_heard`, `guard.Tries`), reconnect logic, and protocol serialization have zero regression coverage.
- **Fix:** Add `pytest` suite (`tests/`) covering:
  - `_read_only()` allow/deny matrix (including secret paths & operators)
  - `resolve()` / `_assert_inside_home()` traversal & sibling-prefix tests
  - `phrase_heard()` & `guard.Tries` persistence/lockout tests
  - `Daemon` event bus sequence numbers, replay buffer, and pairing auth tests

---

### P2 — Medium Cost, Consistency & Product Improvements

#### F-09: Inflated Bandwidth & Cost Telemetry (`~33%` Overcount)
- **Where:** [live.py](file:///C:/Users/imman/GitHub/Oziel/oziel/live.py#L271), [usage.py](file:///C:/Users/imman/GitHub/Oziel/oziel/usage.py#L18-L21)
- **Issue:** `self.sent_bytes += len(msg)` counts base64 + JSON envelope bytes (~1.33× raw PCM), inflating both `uplink_mb` and estimated cost. Meanwhile `usage.py` uses `gemini-2.0-flash-live` pricing constants while `live.py` runs `gemini-3.1-flash-live-preview`.
- **Fix:** Track `raw_pcm_bytes_in`, `wire_bytes_in` (JSON/TLS estimate), and `raw_pcm_bytes_out` separately; move pricing constants to a single model-config map.

#### F-10: Hardcoded & Mismatched Model IDs Across Files
- **Where:** [live.py](file:///C:/Users/imman/GitHub/Oziel/oziel/live.py#L27) (`gemini-3.1-flash-live-preview`), [eyes.py](file:///C:/Users/imman/GitHub/Oziel/oziel/eyes.py#L19) (`gemini-3.5-flash-lite`), [memory.py](file:///C:/Users/imman/GitHub/Oziel/oziel/memory.py#L66) (`gemini-3.5-flash-lite`), [providers/gemini.py](file:///C:/Users/imman/GitHub/Oziel/oziel/providers/gemini.py#L25-L26) (`gemini-3.1-flash-lite`, `gemini-3.1-flash-tts-preview`).
- **Issue:** `providers/gemini.py:23` explicitly notes `3.5-flash threw 503s`, yet `eyes.py` and `memory.py` still hardcode `gemini-3.5-flash-lite` and bypass `GeminiProvider` completely.
- **Fix:** Centralize all model IDs in `config.py` / `providers/models.py` with provider fallback support and route `eyes.py` + `memory.py` through `ModelProvider`.

#### F-11: Duplicate `_gemini_key()` & Per-Call Disk Reads
- **Where:** [hands.py](file:///C:/Users/imman/GitHub/Oziel/oziel/hands.py#L630-L641) vs [window.py](file:///C:/Users/imman/GitHub/Oziel/oziel/ui/window.py#L237-L256).
- **Fix:** Single `secrets.get_gemini_key()` dependency injected into `Hands`.

#### F-12: Ephemeral Timers
- **Where:** [hands.py](file:///C:/Users/imman/GitHub/Oziel/oziel/hands.py#L683-L688)
- **Issue:** `threading.Timer` timers vanish on daemon restart.
- **Fix:** Persist scheduled timers to `timers.json` and re-arm future timers on boot (with missed-timer notice).

#### F-13: Missing Audit Log & Outbound Privacy Redaction
- **Where:** Tool execution path (`window.py:468-491`).
- **Issue:** No durable log of executed tools, arguments, verdicts, or source device (`desktop` vs `mobile`). Needed both for trust and for Oziel Mobile's live feed.
- **Fix:** Append-only JSONL audit log (`%APPDATA%\Oziel\audit.jsonl`, secrets redacted, rotated).

#### F-14: Documentation Drift (`README.md` / `PRD.md`)
- `README.md` and `PRD.md` still state Oziel is Mistral-only with `M0 partial`, while code runs Gemini Live + WeSpeaker voiceprint + Win32 UIA hands. Reconcile docs once `MOBILE-PRD.md` is active.

#### F-15: Missing `winrt` & Version Sanity Checks / `requirements.txt` Cleanup
- All core runtime deps imported cleanly in this environment (`webview`, `sounddevice`, `numpy`, `websockets`, `onnxruntime`, `win32gui`, `pycaw`, `psutil`, `mss`, `pystray`, `PIL`, `comtypes`). Adding `pytest`, `cryptography`, and `qrcode` (or pure-Python pairing URI) will cover M1 testing & pairing.

---

## Pre-Mobile Remediation Checklist (Before M1 Goes Live)

- [ ] **F-01** Secret storage (DPAPI/Credential Manager) + `_read_only()` path/operator hardening + output redaction
- [ ] **F-06** Shared `_assert_inside_home()` helper
- [ ] **F-04** Persistent lockout + thread locks + atomic `config.save()`
- [ ] **F-07** Lazy UIA import in `touch.py`
- [ ] **F-03** Non-blocking async tool dispatch + abort handle in `live.py`
- [ ] **F-08** `pytest` security & policy test suite
- [ ] **F-02** Extract headless `OzielHub` daemon (`oziel/daemon.py`) from `window.py`
- [ ] **F-09 / F-10 / F-11** Accurate byte metering + centralized model IDs + single key accessor
