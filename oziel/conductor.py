"""Coding & Terminal Session Conductor (M4).

Hosts long-running terminal or coding-agent sessions (e.g. Claude Code, builds,
test suites) with:
- Rolling output tail (last 400 lines) for phone inspection or spoken summaries.
- Human-input-wins arbitration (`yield_to_human` pauses Oziel writes until
  explicitly resumed with `take_over`).
- Completion/failure/input-needed callbacks routed to OzielHub & phone remote.
"""
import os
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

_NEEDS_INPUT_RE = re.compile(
    r"(\[y/n\]|\(y/n\)|continue\?|approve|press enter|password:|passphrase:|choose an option)",
    re.I,
)


@dataclass
class ManagedSession:
    session_id: str
    command: str
    cwd: str
    proc: subprocess.Popen | None = None
    status: str = "running"          # running | needs_input | done | failed | stopped
    human_control: bool = False      # human-input-wins arbitration flag
    exit_code: int | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    lines: deque = field(default_factory=lambda: deque(maxlen=400))
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self, tail: int = 20) -> dict:
        with self.lock:
            return {
                "session_id": self.session_id,
                "command": self.command,
                "cwd": self.cwd,
                "status": self.status,
                "human_control": self.human_control,
                "exit_code": self.exit_code,
                "elapsed_s": round((self.ended_at or time.time()) - self.started_at, 1),
                "tail": list(self.lines)[-max(1, min(80, int(tail))):],
            }


class SessionConductor:
    """Manages conducted subprocess sessions and emits live status events."""

    def __init__(self, on_event: Callable[[dict], None] | None = None):
        self._on_event = on_event
        self._sessions: dict[str, ManagedSession] = {}
        self._lock = threading.RLock()

    def _emit(self, evt: dict) -> None:
        if self._on_event:
            try:
                self._on_event(evt)
            except Exception:
                pass

    def start_session(self, command: str, cwd: str | None = None) -> dict:
        cmd = (command or "").strip()
        if not cmd:
            return {"ok": False, "error": "empty command"}
        work_dir = cwd or os.path.expanduser("~")
        sid = "sess_" + uuid.uuid4().hex[:8]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=work_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=flags,
        )
        sess = ManagedSession(session_id=sid, command=cmd, cwd=work_dir, proc=proc)
        with self._lock:
            self._sessions[sid] = sess
        threading.Thread(target=self._watch, args=(sess,), daemon=True).start()
        self._emit({"type": "session.status", "session_id": sid, "status": "running", "command": cmd})
        return {"ok": True, **sess.snapshot(tail=5)}

    def _watch(self, sess: ManagedSession) -> None:
        proc = sess.proc
        if proc is None:
            return
        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    with sess.lock:
                        sess.lines.append(line)
                        if sess.status == "running" and _NEEDS_INPUT_RE.search(line):
                            sess.status = "needs_input"
                            needs_alert = True
                        else:
                            needs_alert = False
                    if needs_alert:
                        self._emit({
                            "type": "session.status",
                            "session_id": sess.session_id,
                            "status": "needs_input",
                            "line": line[:200],
                        })
            rc = proc.wait()
            with sess.lock:
                sess.exit_code = rc
                sess.ended_at = time.time()
                if sess.status != "stopped":
                    sess.status = "done" if rc == 0 else "failed"
                final = sess.status
            self._emit({
                "type": "session.status",
                "session_id": sess.session_id,
                "status": final,
                "exit_code": rc,
            })
        except Exception as e:
            with sess.lock:
                sess.ended_at = time.time()
                sess.status = "failed"
                sess.lines.append(f"[conductor error] {e}")
            self._emit({
                "type": "session.status",
                "session_id": sess.session_id,
                "status": "failed",
                "error": str(e),
            })

    def send_input(self, session_id: str, text: str) -> dict:
        with self._lock:
            sess = self._sessions.get(session_id)
        if not sess:
            return {"ok": False, "error": f"unknown session {session_id!r}"}
        with sess.lock:
            if sess.human_control:
                return {
                    "ok": False,
                    "status": "human_control",
                    "error": "you have control of this session — resume Oziel first",
                }
            if sess.proc is None or sess.proc.poll() is not None or sess.proc.stdin is None:
                return {"ok": False, "error": "session is no longer running"}
            sess.proc.stdin.write(text.rstrip("\n") + "\n")
            sess.proc.stdin.flush()
            if sess.status == "needs_input":
                sess.status = "running"
        return {"ok": True, "session_id": session_id, "sent": text}

    def yield_to_human(self, session_id: str) -> dict:
        with self._lock:
            sess = self._sessions.get(session_id)
        if not sess:
            return {"ok": False, "error": f"unknown session {session_id!r}"}
        with sess.lock:
            sess.human_control = True
        self._emit({"type": "session.status", "session_id": session_id, "human_control": True})
        return {"ok": True, "session_id": session_id, "human_control": True}

    def take_over(self, session_id: str) -> dict:
        with self._lock:
            sess = self._sessions.get(session_id)
        if not sess:
            return {"ok": False, "error": f"unknown session {session_id!r}"}
        with sess.lock:
            sess.human_control = False
        self._emit({"type": "session.status", "session_id": session_id, "human_control": False})
        return {"ok": True, "session_id": session_id, "human_control": False}

    def stop_session(self, session_id: str) -> dict:
        with self._lock:
            sess = self._sessions.get(session_id)
        if not sess:
            return {"ok": False, "error": f"unknown session {session_id!r}"}
        with sess.lock:
            sess.status = "stopped"
            proc = sess.proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        with sess.lock:
            sess.ended_at = time.time()
        self._emit({"type": "session.status", "session_id": session_id, "status": "stopped"})
        return {"ok": True, "session_id": session_id, "status": "stopped"}

    def discover_external_sessions(self) -> list[dict]:
        """Discover already-open terminal & coding-agent windows on Windows."""
        found: list[dict] = []
        try:
            import win32gui
            import win32process
        except Exception:
            return found

        proc_re = re.compile(
            r"\b(windowsterminal|powershell|pwsh|cmd|conhost|bash|wsl|agy|claude|codex|cursor|code|windsurf)\b",
            re.I,
        )
        title_re = re.compile(
            r"(windows terminal|powershell|command prompt|cmd\.exe|claude|codex|agy|antigravity|terminal|wsl|bash|npm |pytest|python|node )",
            re.I,
        )

        def _enum(hwnd, _):
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if not title:
                    return True
                cls = (win32gui.GetClassName(hwnd) or "").strip()
                _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
                if title_re.search(title) or proc_re.search(cls) or cls in ("CASCADIA_HOSTING_WINDOW_CLASS", "ConsoleWindowClass"):
                    found.append({
                        "session_id": f"win_{hwnd}",
                        "command": title[:120],
                        "cwd": "",
                        "status": "running",
                        "human_control": True,
                        "external": True,
                        "hwnd": hwnd,
                        "pid": pid,
                        "exit_code": None,
                        "elapsed_s": 0.0,
                        "tail": [f"External window (PID {pid}) — tap Peek Screen or ask Oziel to read it."],
                    })
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_enum, None)
        except Exception:
            return []
        return found

    def list_sessions(self, tail: int = 8, include_external: bool = True) -> list[dict]:
        with self._lock:
            items = list(self._sessions.values())
        out = [s.snapshot(tail=tail) for s in items]
        if include_external:
            out.extend(self.discover_external_sessions())
        return out

    def read_output(self, session_id: str, tail: int = 30) -> dict:
        if str(session_id).startswith("win_"):
            try:
                hwnd = int(str(session_id)[4:])
                from oziel import eyes, secrets
                key = secrets.get_gemini_key()
                img, _rect = eyes.capture_image(hwnd=hwnd)
                if key:
                    desc = eyes.describe(
                        eyes._compress(img, mode="sharp"),
                        "Summarize what this terminal or coding agent is currently doing, including recent commands, errors, or prompts waiting for input.",
                        key,
                    )
                    return {
                        "ok": True,
                        "session_id": session_id,
                        "external": True,
                        "source": "vision",
                        "tail": desc.splitlines()[:tail],
                    }
                return {"ok": False, "error": "no Gemini key to read terminal screenshot"}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        snap = self.get_session(session_id, tail=tail)
        if snap is None:
            return {"ok": False, "error": f"unknown session {session_id!r}"}
        return {"ok": True, **snap}

    def get_session(self, session_id: str, tail: int = 25) -> dict | None:
        with self._lock:
            sess = self._sessions.get(session_id)
        return sess.snapshot(tail=tail) if sess else None

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._sessions.keys())
        for sid in ids:
            self.stop_session(sid)
