"""The hands — what Oziel can do on the laptop, rungs 1-2 of the ladder.

Rung 1: apps (open, close), files (list, make, move, rename, delete).
Rung 2: media keys, volume, lock, show desktop.

Everything runs locally through Win32 — no downloads, no network. Risky
calls (any delete, a move of many files) never run on the model's word:
call() answers needs_go_phrase and the window layer checks the owner's own
spoken go-phrase before calling again with confirmed=True. The model never
sees or passes the phrase.

File actions stay inside the owner's profile folders; nothing touches
system folders, AppData, or the profile root itself.
"""
import contextlib
import ctypes
import difflib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import winsound

import comtypes
import psutil
import win32api
import win32clipboard
import win32con
import win32gui
import win32process
from pycaw.pycaw import AudioUtilities
from win32com.shell import shell, shellcon

from oziel import config, eyes, keys, touch

BIG_MOVE = 20  # moving more files than this needs the go-phrase
APPS_CACHE = config.CONFIG_DIR / "apps.json"

# ---- keys ----
MEDIA = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1, "stop": 0xB2}
VOL_UP, VOL_DOWN, VOL_MUTE = 0xAF, 0xAE, 0xAD
_tap, _focus, _VK = keys.tap, keys.focus, keys.VK
_user32 = ctypes.windll.user32


_STATUS = {4: "playing", 5: "paused", 3: "stopped", 2: "changing", 1: "opened", 0: "closed"}


def _winrt(coro_fn):
    """WinRT calls are async; tool calls arrive on plain worker threads."""
    import asyncio
    try:
        return asyncio.run(coro_fn())
    except Exception:
        return None


def now_playing() -> dict | None:
    """What Windows' media session says is playing, or None."""
    async def go():
        from winrt.windows.media.control import \
            GlobalSystemMediaTransportControlsSessionManager as M
        s = (await M.request_async()).get_current_session()
        if not s:
            return None
        info = await s.try_get_media_properties_async()
        return {"app": s.source_app_user_model_id.removesuffix(".exe"),
                "title": info.title, "artist": info.artist,
                "status": _STATUS.get(int(s.get_playback_info().playback_status), "?")}
    return _winrt(go)


def _media_session(action: str):
    async def go():
        from winrt.windows.media.control import \
            GlobalSystemMediaTransportControlsSessionManager as M
        s = (await M.request_async()).get_current_session()
        if s:
            await {"play_pause": s.try_toggle_play_pause_async,
                   "next": s.try_skip_next_async,
                   "previous": s.try_skip_previous_async,
                   "stop": s.try_stop_async}[action]()
    _winrt(go)


BROWSERS = {"chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc"}
RISKY_CLICK = re.compile(
    r"\b(buy|pay|purchase|checkout|check out|place order|order now|subscribe|"
    r"donate|transfer|withdraw|delete|remove|uninstall|erase|format|reset|"
    r"sign out|log out|deactivate)\b", re.I)


def _flat(s: str | None) -> str:
    return " ".join((s or "").split())


def _alive(hwnd: int) -> bool:
    return bool(win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd))


def _front() -> int:
    return win32gui.GetAncestor(win32gui.GetForegroundWindow(), 2)


def _find_window(name: str) -> tuple[int, str, str] | None:
    """The open window best matching a spoken app/window name; the one in
    front wins ties."""
    q = _norm(name)
    if not q:
        return None
    fg = win32gui.GetForegroundWindow()
    hits = [w for w in _windows() if q in _norm(w[2]) or q in _norm(w[1])]
    if not hits:
        words = [w for w in q.split() if len(w) > 2]
        hits = [w for w in _windows()
                if words and all(x in _norm(w[1]) + " " + _norm(w[2]) for x in words)]
    if not hits:
        return None
    return next((w for w in hits if w[0] == fg), hits[0])


@contextlib.contextmanager
def _com():
    """Tool calls land on worker threads; COM wants initialising per thread."""
    comtypes.CoInitialize()
    try:
        yield
    finally:
        comtypes.CoUninitialize()


def _ps(command: str, timeout: float = 45) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, timeout=timeout, cwd=str(HOME),
        creationflags=subprocess.CREATE_NO_WINDOW)


# commands built only from these run without the go-phrase: they look, they
# don't touch. Anything else — or anything clever — asks first.
_SAFE_VERBS = ("get-", "test-", "measure-", "select-", "sort-", "where-",
               "format-", "group-", "out-string", "resolve-", "compare-")
_SAFE_WORDS = {"ipconfig", "hostname", "whoami", "systeminfo", "ping",
               "tasklist", "where.exe", "winget", "dir", "ls", "echo"}
_SAFE_WINGET = re.compile(r"^winget\s+(search|list|show|--version)\b", re.I)


def _read_only(command: str) -> bool:
    if re.search(r"[>`$@{}\n\r]|&&|\|\||\binvoke-|\biex\b|-encodedcommand|start-process"
                 r"|\bset-|\bremove-|\bnew-|\bstop-|\bcopy-|\bmove-|\brename-"
                 r"|\bformat-volume\b", command, re.I):
        return False
    for seg in re.split(r"[|;\n\r]", command):
        seg = seg.strip()
        if not seg:
            continue
        word = seg.split()[0].lower()
        if word == "winget":
            if not _SAFE_WINGET.match(seg):
                return False
        elif not (word.startswith(_SAFE_VERBS) or word in _SAFE_WORDS):
            return False
    return True


_SKIP_DIRS = {"AppData", "node_modules", "__pycache__", "venv", ".venv", "site-packages"}
_NEVER_OPEN = {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".msi", ".lnk", ".reg", ".scr"}


# ---- folders ----
_KNOWN = {
    "desktop": "Desktop", "downloads": "Downloads", "documents": "Documents",
    "pictures": "Pictures", "photos": "Pictures", "music": "Music",
    "videos": "Videos",
}


def _known(name: str) -> Path:
    fid = getattr(shellcon, "FOLDERID_" + _KNOWN[name])
    return Path(shell.SHGetKnownFolderPath(fid))  # follows OneDrive redirects


HOME = Path.home()


def resolve(where: str) -> Path:
    """'downloads', 'documents/invoices', or a full path inside the profile.
    Raises ValueError for anything outside it."""
    raw = (where or "").strip().strip('"').replace("\\", "/")
    if not raw:
        raise ValueError("no folder given")
    head, _, rest = raw.partition("/")
    key = head.lower().rstrip(":")
    if key in _KNOWN:
        p = _known(key) / rest
    elif key in ("home", "~"):
        p = HOME / rest
    else:
        p = Path(raw)
        if not p.is_absolute():
            p = _known("documents") / raw
    p = p.resolve()
    if p != HOME and HOME not in p.parents:
        raise ValueError(f"{p} is outside your folders — I only touch those")
    if (HOME / "AppData") == p or (HOME / "AppData") in p.parents:
        raise ValueError("app data is off limits")
    return p


def _pick(folder: Path, pattern: str) -> list[Path]:
    """Files/folders in one folder (not recursive) matching a name or glob."""
    pattern = (pattern or "").strip()
    if not pattern:
        return []
    if not any(ch in pattern for ch in "*?["):
        exact = folder / pattern
        if exact.exists():
            return [exact]
        pattern = f"*{pattern}*"  # "the invoice" -> anything with invoice in it
    return sorted(p for p in folder.iterdir()
                  if fnmatch.fnmatch(p.name.lower(), pattern.lower()))


def _names(paths: list[Path], n: int = 5) -> str:
    shown = ", ".join(p.name for p in paths[:n])
    return shown + (f" and {len(paths) - n} more" if len(paths) > n else "")


def _recycle(paths: list[Path]):
    """To the Recycle Bin (undoable), never a hard delete."""
    flags = (shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION
             | shellcon.FOF_SILENT | shellcon.FOF_NOERRORUI)
    res, aborted = shell.SHFileOperation(
        (0, shellcon.FO_DELETE, "\0".join(str(p) for p in paths), None, flags))
    if res or aborted:
        raise OSError(f"the Recycle Bin refused (code {res})")


# ---- apps ----
class _Apps:
    """Start-menu apps. Get-StartApps takes ~7s, so the list is cached on
    disk and refreshed in the background at launch."""

    def __init__(self):
        self.items: list[dict] = []
        if APPS_CACHE.exists():
            try:
                self.items = json.loads(APPS_CACHE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        self.ready = threading.Event()
        if self.items:
            self.ready.set()
        threading.Thread(target=self._refresh, daemon=True).start()

    def _refresh(self):
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-StartApps | ConvertTo-Json -Compress"],
                capture_output=True, text=True, timeout=60,
                creationflags=subprocess.CREATE_NO_WINDOW).stdout
            items = [{"name": a["Name"], "id": a["AppID"]} for a in json.loads(out)]
            if items:
                self.items = items
                config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
                APPS_CACHE.write_text(json.dumps(items), encoding="utf-8")
        except Exception:
            pass
        self.ready.set()

    def find(self, name: str) -> dict | None:
        self.ready.wait(15)
        q = _norm(name)
        if not q:
            return None
        names = [_norm(a["name"]) for a in self.items]
        for test in (lambda n: n == q, lambda n: n.startswith(q),
                     lambda n: re.search(rf"\b{re.escape(q)}", n)):
            hits = [a for a, n in zip(self.items, names) if test(n)]
            if hits:
                return min(hits, key=lambda a: len(a["name"]))
        close = difflib.get_close_matches(q, names, n=1, cutoff=0.7)
        return self.items[names.index(close[0])] if close else None


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split())


def _windows() -> list[tuple[int, str, str]]:
    """(hwnd, title, exe stem) for every visible top-level window."""
    me = os.getpid()
    out = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid == me:
            return True
        try:
            h = win32api.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            exe = Path(win32process.GetModuleFileNameEx(h, 0)).stem
            win32api.CloseHandle(h)
        except Exception:
            exe = ""
        out.append((hwnd, title, exe))
        return True

    win32gui.EnumWindows(cb, None)
    return out


# ---- the executor ----
class Hands:
    def __init__(self, on_notice=None):
        self.apps = _Apps()
        self.on_notice = on_notice  # callable(text): a timer rang

    def call(self, name: str, args: dict, confirmed: bool = False,
             can_confirm: bool = False) -> dict:
        fn = getattr(self, "do_" + name, None)
        if fn is None:
            return {"ok": False, "error": f"unknown action {name!r}"}
        try:
            return fn(confirmed=confirmed, can_confirm=can_confirm, **args)
        except (ValueError, OSError) as e:
            return {"ok": False, "error": str(e)}
        except TypeError as e:
            return {"ok": False, "error": f"bad arguments: {e}"}

    @staticmethod
    def _gate(summary: str, can_confirm: bool) -> dict:
        if not can_confirm:
            return {"ok": False, "status": "locked",
                    "error": "No go-phrase is set, so risky actions stay locked. "
                             "The owner can say 'change my go-phrase' or type one in settings."}
        return {"ok": False, "status": "needs_go_phrase", "summary": summary}

    # rung 2 — keys
    def do_media(self, action: str, **_):
        """Through Windows' media session (the thing the volume flyout shows),
        so it can say what is actually playing afterwards."""
        if action not in MEDIA:
            raise ValueError(f"unknown media action {action!r}")
        before = now_playing()
        if before is None:
            _tap(MEDIA[action])          # no session to talk to: the key is all we have
            time.sleep(0.8)
            after = now_playing()
            if after is None:
                return {"ok": False, "verified": False,
                        "error": "nothing is playing and no media app is open — "
                                 "open one first (e.g. Spotify), then play"}
        else:
            _media_session(action)
            after = before
            for _ in range(10):          # wait for the app to act on it
                time.sleep(0.2)
                after = now_playing() or after
                if action == "play_pause" and after["status"] != before["status"]:
                    break
                if action in ("next", "previous") and after["title"] != before["title"]:
                    break
                if action == "stop" and after["status"] != "playing":
                    break
        want = {"play_pause": after["status"] != before["status"] if before else True,
                "next": not before or after["title"] != before["title"],
                "previous": True, "stop": after["status"] != "playing"}[action]
        return {"ok": True, "verified": bool(want), "now": after}

    def do_volume(self, action: str, level: int | None = None, **_):
        with _com():
            ep = AudioUtilities.GetSpeakers().EndpointVolume
            now = round(ep.GetMasterVolumeLevelScalar() * 100)
            if action in ("up", "down"):
                step = int(level) if level else 10
                level = now + (step if action == "up" else -step)
            elif action == "mute":
                ep.SetMute(1, None)
                return {"ok": True, "muted": True}
            elif action == "unmute":
                ep.SetMute(0, None)
                return {"ok": True, "muted": False, "level": now}
            elif action == "set":
                if level is None:
                    raise ValueError("set needs a level 0-100")
            else:
                raise ValueError(f"unknown volume action {action!r}")
            level = max(0, min(100, int(level)))
            ep.SetMute(0, None)
            ep.SetMasterVolumeLevelScalar(level / 100, None)
            _tap(VOL_UP)                 # nudge so Windows shows its volume flyout
            _tap(VOL_DOWN)
            return {"ok": True, "level": round(ep.GetMasterVolumeLevelScalar() * 100)}

    def do_status(self, **_):
        """Battery, volume, memory, disk and time — one call for 'how's my laptop'."""
        out = {"ok": True, "time": time.strftime("%A %d %B, %H:%M")}
        b = psutil.sensors_battery()
        if b:
            out["battery"] = {"percent": b.percent, "charging": b.power_plugged,
                              "minutes_left": (None if b.power_plugged or b.secsleft < 0
                                               else b.secsleft // 60)}
        with _com():
            ep = AudioUtilities.GetSpeakers().EndpointVolume
            out["volume"] = round(ep.GetMasterVolumeLevelScalar() * 100)
            out["muted"] = bool(ep.GetMute())
        m = psutil.virtual_memory()
        out["memory_used_percent"] = m.percent
        out["cpu_percent"] = psutil.cpu_percent(interval=0.3)
        d = shutil.disk_usage(HOME.anchor)
        out["disk_free_gb"] = round(d.free / 1e9, 1)
        out["now_playing"] = now_playing()
        return out

    def do_brightness(self, level: int, **_):
        level = max(0, min(100, int(level)))
        r = _ps(f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods)"
                f".WmiSetBrightness(1,{level});Start-Sleep -Milliseconds 400;"
                f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightness).CurrentBrightness")
        if r.returncode:
            return {"ok": False, "error": "this screen doesn't take brightness commands"}
        try:
            now = int(r.stdout.split()[-1])
        except (ValueError, IndexError):
            return {"ok": True, "level": level, "verified": False}
        return {"ok": True, "level": now, "verified": abs(now - level) <= 5}

    # rung 2 — windows
    @staticmethod
    def _target(into: str) -> tuple[int, str]:
        w = _find_window(into or "")
        if not w:
            raise ValueError(f"no open window matching {into!r} — open it first "
                             "(open_app or open_website), then try again")
        return w[0], w[1]

    def do_window(self, name: str, action: str, **_):
        hwnd, title = self._target(name)
        if action == "minimize":
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            time.sleep(0.3)
            return {"ok": True, "window": title, "verified": bool(win32gui.IsIconic(hwnd))}
        if action == "maximize":
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        elif action not in ("focus", "snap_left", "snap_right"):
            raise ValueError(f"unknown window action {action!r}")
        elif win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        front = keys.focus(hwnd)
        if action in ("snap_left", "snap_right") and front:
            _tap(0x5B, 0x25 if action == "snap_left" else 0x27)  # Win+arrow
        time.sleep(0.3)
        ok = front and (action != "maximize" or bool(win32gui.IsZoomed(hwnd)))
        res = {"ok": True, "window": title, "verified": ok}
        if not front:
            res["note"] = "Windows kept another window in front"
        return res

    # rung 2 — keys and text, always aimed at a named window
    def _aim(self, u, into: str, field: str | None):
        """Front the window (and a named field in it). Returns (hwnd, title,
        element to read back). Raises rather than type somewhere else."""
        hwnd, title = self._target(into)
        if not keys.focus(hwnd):
            raise OSError(f"couldn't bring {title!r} to the front, so nothing was "
                          "typed — Windows kept focus elsewhere")
        el = None
        if field:
            hit = touch.find(u, hwnd, field, touch.FIELDS)
            if not hit:
                names = [n for _e, _k, n in touch.controls(u, hwnd, touch.FIELDS) if n]
                raise ValueError(f"no field called {field!r} in {title!r}"
                                 + (f"; fields there: {names[:12]}" if names else ""))
            el = hit[0]
            try:
                el.SetFocus()
            except Exception:
                touch.press(el, hwnd)       # some web fields only take a click
            time.sleep(0.15)
        return hwnd, title, el or touch.focused(u)

    def do_press_keys(self, keys: str, into: str = "", **_):
        """'ctrl+s', 'enter' — into a named window, never wherever focus is."""
        chord, vks = keys, []
        for k in _norm(chord.replace("+", " plus ")).split(" plus "):
            k = k.strip()
            if k not in _VK and not (len(k) == 1 and k.isalnum()):
                raise ValueError(f"unknown key {k!r}")
            vks.append(_VK.get(k) or ord(k.upper()))
        hwnd, title = self._target(into)
        if not _focus(hwnd) or not touch.keys_into(hwnd, *vks):
            return {"ok": False, "error": f"couldn't get {title!r} in front — no keys pressed"}
        time.sleep(0.4)
        return {"ok": True, "window": title, "window_now": win32gui.GetWindowText(_front())}

    def do_type_text(self, text: str, into: str = "", field: str | None = None,
                     replace: bool = False, submit: bool = False, **_):
        """Type into a named window (and optionally a named field in it),
        then read the field back to prove it landed."""
        if len(text) > 2000:
            raise ValueError("that's a lot to type — put it on the clipboard instead")
        with _com():
            u = touch.uia()
            hwnd, title, el = self._aim(u, into, field)
            if replace and not (touch.set_value(el, "") if el else False):
                if not touch.keys_into(hwnd, 0x11, 0x41) or not touch.keys_into(hwnd, 0x2E):
                    return {"ok": False, "error": f"lost {title!r} before clearing it"}
            sent = touch.type_into(hwnd, text)
            if sent < len(text):
                return {"ok": False, "verified": False, "typed": text[:sent],
                        "error": f"focus left {title!r} after {sent} of {len(text)} "
                                 "characters, so I stopped rather than type elsewhere"}
            time.sleep(0.25)
            got = touch.value(el) if el else None
            res = {"ok": True, "window": title, "typed": len(text)}
            if got is None:
                res["verified"] = False
                res["note"] = "typed, but this field won't let me read it back"
            else:
                res["verified"] = _flat(text) in _flat(got)
                res["field_now"] = got[-300:]
            if submit:
                if not touch.keys_into(hwnd, 0x0D):
                    res.update(ok=False, error=f"lost {title!r} before pressing Enter")
                    return res
                time.sleep(0.8)
                after = touch.value(el) if el else None
                # chat boxes empty themselves once a message is sent
                res["sent"] = after is not None and _flat(text) not in _flat(after)
                if not res["sent"]:
                    res["note"] = "pressed Enter, but the text is still in the field"
            return res

    def do_fix_text(self, into: str, find: str, replace_with: str,
                    field: str | None = None, **_):
        """Correct text already typed: select the wrong words in place and
        type over them, then read back."""
        with _com():
            u = touch.uia()
            hwnd, title, el = self._aim(u, into, field)
            before = touch.value(el) if el else None
            if before is None:
                return {"ok": False, "error": f"can't read the text in {title!r}, so "
                        "I can't find what to fix"}
            if find not in before:
                return {"ok": False, "error": f"{find!r} isn't in the text",
                        "text_now": before[-400:]}
            if touch.select_text(el, find):
                if replace_with:
                    done = touch.type_into(hwnd, replace_with) == len(replace_with)
                else:
                    done = touch.keys_into(hwnd, 0x2E)
            else:
                i = before.rindex(find)
                done = touch.set_value(el, before[:i] + replace_with + before[i + len(find):])
            if not done:
                return {"ok": False, "error": f"couldn't edit {title!r} — focus moved"}
            time.sleep(0.25)
            after = touch.value(el) or ""
            want = before[:before.rindex(find)] + replace_with
            return {"ok": True, "window": title,
                    "verified": _flat(want) in _flat(after) or
                                (replace_with and replace_with in after
                                 and after.count(find) < before.count(find)),
                    "text_now": after[-400:]}

    def do_read_text(self, into: str, field: str | None = None, **_):
        """What a window shows: a named field, the focused one, or the page."""
        hwnd, title = self._target(into)
        with _com():
            u = touch.uia()
            if field:
                hit = touch.find(u, hwnd, field, touch.FIELDS)
                if not hit:
                    raise ValueError(f"no field called {field!r} in {title!r}")
                got = touch.value(hit[0])
            else:
                # the page or document first — the focused field may just be
                # the address bar
                docs = touch.controls(u, hwnd, {50030: "document"})
                got = next((v for e, _k, _n in docs if (v := touch.value(e))), None)
                if not got and _front() == hwnd:
                    got = touch.value(touch.focused(u))
            if got is None:
                return {"ok": False, "error": f"{title!r} doesn't share its text"}
            return {"ok": True, "window": title, "text": got[-3000:],
                    "cut": len(got) > 3000}

    def do_list_controls(self, into: str, **_):
        """The named buttons, links and fields in a window — to know what can
        be clicked or typed into."""
        hwnd, title = self._target(into)
        with _com():
            u = touch.uia()
            fields = [f"{n} ({k})" for _e, k, n in touch.controls(u, hwnd, touch.FIELDS) if n]
            clicks = [f"{n} ({k})" for _e, k, n in touch.controls(u, hwnd, touch.CLICKABLE) if n]
        return {"ok": True, "window": title, "fields": fields[:20],
                "clickable": clicks[:50], "more": len(clicks) > 50}

    def do_look(self, question: str = "What is on the screen?",
               into: str = "", **_):
        """Take a screenshot and ask Gemini what it sees."""
        hwnd = None
        title = "the screen"
        if into:
            hwnd, title = self._target(into)
        jpeg, w, h = eyes.screenshot(hwnd)
        kb = len(jpeg) / 1024
        # the API key comes from env or config — never from the model
        key = self._gemini_key()
        if not key:
            return {"ok": False, "error": "no Gemini key for vision"}
        desc = eyes.describe(jpeg, question, key)
        return {"ok": True, "window": title, "size_kb": round(kb),
                "description": desc[:2000]}

    # needs the key without going through the Api class
    @staticmethod
    def _gemini_key():
        pass  # originally imported GeminiProvider here; only the key is needed
        key = config.load().get("gemini_api_key")
        if key:
            return key
        env = Path(__file__).resolve().parents[1] / ".env"
        if env.exists():
            for line in env.read_text(encoding="utf-8").splitlines():
                if line.startswith("GEMINI_API_KEY=") and line.split("=", 1)[1].strip():
                    return line.split("=", 1)[1].strip()
        return None

    def do_click(self, into: str, target: str, confirmed=False, can_confirm=False, **_):
        """Press a button, link, tab or menu item by its name."""
        hwnd, title = self._target(into)
        with _com():
            u = touch.uia()
            hit = (touch.find(u, hwnd, target, touch.CLICKABLE)
                   or touch.find(u, hwnd, target, touch.FIELDS))
            if not hit:
                names = [n for _e, _k, n in touch.controls(u, hwnd, touch.CLICKABLE) if n]
                near = difflib.get_close_matches(target, names, n=8, cutoff=0.3) or names[:15]
                return {"ok": False, "error": f"nothing called {target!r} in {title!r}",
                        "there": near}
            el, kind, name = hit
            if not confirmed and RISKY_CLICK.search(name):
                return self._gate(f"click '{name}' in {title}", can_confirm)
            how = touch.press(el, hwnd)
            time.sleep(0.8)
        now = win32gui.GetWindowText(hwnd) if _alive(hwnd) else None
        return {"ok": True, "clicked": f"{name} ({kind})", "how": how,
                "window_now": now or "closed",
                "changed": now != title,
                "note": "to confirm the effect, read_text or list_controls"}

    def do_clipboard(self, action: str, text: str = "", **_):
        win32clipboard.OpenClipboard()
        try:
            if action == "read":
                try:
                    got = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                except TypeError:
                    return {"ok": True, "text": None, "note": "clipboard holds no text"}
                return {"ok": True, "text": got[:2000]}
            if action == "write":
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
                return {"ok": True}
        finally:
            win32clipboard.CloseClipboard()
        raise ValueError(f"unknown clipboard action {action!r}")

    def do_set_timer(self, minutes: float, label: str = "timer", **_):
        secs = float(minutes) * 60
        if not 0 < secs <= 24 * 3600:
            raise ValueError("timers run from a few seconds to a day")
        threading.Timer(secs, self._ring, args=(label,)).start()
        return {"ok": True, "rings_at": time.strftime("%H:%M", time.localtime(time.time() + secs))}

    def _ring(self, label: str):
        for _ in range(3):
            winsound.Beep(988, 180)
            winsound.Beep(784, 260)
        if self.on_notice:
            self.on_notice(label)

    # rung 1 — search and open
    def do_find_files(self, name: str, where: str = "home", **_):
        root = resolve(where)
        q = name.lower()
        pat = q if any(ch in q for ch in "*?[") else f"*{q}*"
        hits, deadline = [], time.monotonic() + 6
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
            for f in files + dirs:
                if fnmatch.fnmatch(f.lower(), pat):
                    hits.append(Path(dirpath) / f)
            if len(hits) >= 40 or time.monotonic() > deadline:
                break
        hits.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        return {"ok": True, "found": [str(p) for p in hits[:15]],
                "more": len(hits) > 15}

    def do_open_path(self, path: str, **_):
        p = resolve(path)
        if not p.exists():
            raise ValueError(f"nothing at {p}")
        if p.suffix.lower() in _NEVER_OPEN:
            raise ValueError(f"I don't launch {p.suffix} files by voice — use run_command")
        os.startfile(str(p))
        return {"ok": True, "opened": p.name}

    # the open end — anything PowerShell can do, including installing apps
    def do_run_command(self, command: str, why: str = "",
                       confirmed=False, can_confirm=False, **_):
        command = command.strip()
        if not command:
            raise ValueError("empty command")
        if not confirmed and not _read_only(command):
            return self._gate(f"run: {command}" + (f" ({why})" if why else ""), can_confirm)
        timeout = 600 if re.search(r"\bwinget\s+(install|upgrade)\b", command, re.I) else 45
        try:
            r = _ps(command, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"still running after {timeout}s — gave up waiting"}
        out = (r.stdout or "").strip()
        err = (r.stderr or "").strip()
        res = {"ok": r.returncode == 0, "output": out[-1500:]}
        if err:
            res["errors"] = err[-600:]
        return res

    def do_system(self, action: str, **_):
        if action == "lock":
            _user32.LockWorkStation()
        elif action == "show_desktop":
            _tap(0x5B, 0x44)            # Win+D
            time.sleep(0.5)
            cls = win32gui.GetClassName(_front()) if _front() else ""
            return {"ok": True, "verified": cls in ("WorkerW", "Progman", "")}
        else:
            raise ValueError(f"unknown system action {action!r}")
        return {"ok": True}

    # rung 1 — apps
    def do_open_app(self, name: str, **_):
        app = self.apps.find(name)
        if not app:
            return {"ok": False, "error": f"no app called {name!r} in the Start menu"}
        before = {w[0] for w in _windows()}
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app['id']}"])
        win = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not win:
            time.sleep(0.4)
            new = [w for w in _windows() if w[0] not in before]
            match = _find_window(app["name"]) or _find_window(app["name"].split()[0])
            if match and match[0] not in before:
                win = match
            elif new and time.monotonic() > deadline - 7:
                win = new[0]            # launched under another name
            elif match and time.monotonic() > deadline - 7:
                win = match             # already open: single-instance apps
        if not win:
            return {"ok": False, "verified": False, "opened": app["name"],
                    "error": f"asked Windows to open {app['name']}, but no window "
                             "appeared within 10 seconds"}
        front = keys.focus(win[0])
        return {"ok": True, "verified": True, "opened": app["name"],
                "window": win[1], "in_front": front}

    def do_open_website(self, url: str, **_):
        url = url.strip()
        if not re.match(r"^https?://", url):
            url = "https://" + url
        if not re.match(r"^https?://[\w.-]+\.[a-z]{2,}(/\S*)?$", url, re.I):
            raise ValueError(f"{url!r} doesn't look like a web address")
        before = {w[0]: w[1] for w in _windows() if w[2].lower() in BROWSERS}
        os.startfile(url)
        site = re.sub(r"^https?://(www\.)?", "", url).split("/")[0].split(".")[0].lower()
        deadline, seen = time.monotonic() + 10, None
        while time.monotonic() < deadline:
            time.sleep(0.5)
            for hwnd, title, exe in _windows():
                if exe.lower() not in BROWSERS or before.get(hwnd) == title:
                    continue
                seen = (hwnd, title)
                if site in _norm(title).replace(" ", ""):
                    return {"ok": True, "verified": True, "opened": url, "window": title}
        if seen:
            return {"ok": True, "verified": False, "opened": url, "window": seen[1],
                    "note": "the browser moved but its title doesn't name the site yet"}
        return {"ok": False, "verified": False, "opened": url,
                "error": "no browser window changed within 10 seconds"}

    def do_close_app(self, name: str, **_):
        q = _norm(name)
        hits = [w for w in _windows()
                if q and (q in _norm(w[2]) or q in _norm(w[1]))]
        if not hits:
            return {"ok": False, "error": f"nothing open matching {name!r}"}
        for hwnd, _t, _e in hits:     # a polite close: apps can still ask to save
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        time.sleep(1.5)
        left = [t for h, t, _e in hits if _alive(h)]
        res = {"ok": True, "closed": sorted({t for h, t, _e in hits if not _alive(h)})[:5],
               "verified": not left}
        if left:
            res["still_open"] = left[:5]
            res["note"] = "still open — it may be asking to save; check with list_controls"
        return res

    # rung 1 — files
    def do_list_folder(self, where: str, **_):
        folder = resolve(where)
        if not folder.is_dir():
            raise ValueError(f"no folder at {folder}")
        items = sorted(folder.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        return {"ok": True, "folder": str(folder), "count": len(items),
                "newest_first": [p.name + ("/" if p.is_dir() else "") for p in items[:25]]}

    def do_make_folder(self, where: str, name: str, **_):
        if ".." in name or "/" in name or "\\" in name:
            raise ValueError("folder names can't contain paths — just the name")
        target = (resolve(where) / name).resolve()
        # re-check containment: the resolved path must still be under HOME
        if not str(target).startswith(str(HOME)):
            raise ValueError(f"that would land outside your profile: {target}")
        if target.exists():
            return {"ok": True, "note": "already exists", "path": str(target)}
        target.mkdir(parents=True)
        return {"ok": True, "path": str(target)}

    def do_rename(self, where: str, old: str, new: str, **_):
        folder = resolve(where)
        src = folder / old
        if not src.exists():
            found = _pick(folder, old)
            if len(found) != 1:
                raise ValueError(f"{'no' if not found else len(found)} matches for {old!r}")
            src = found[0]
        dst = folder / new
        if "/" in new or "\\" in new:
            raise ValueError("new name can't contain a path")
        if dst.exists():
            raise ValueError(f"{new!r} already exists — I never overwrite")
        src.rename(dst)
        return {"ok": True, "renamed": f"{src.name} -> {dst.name}"}

    def do_move_files(self, where: str, pattern: str, to: str,
                      confirmed=False, can_confirm=False, **_):
        src, dst = resolve(where), resolve(to)
        if src == HOME:
            raise ValueError("pick a folder, not the whole profile")
        found = [p for p in _pick(src, pattern) if p != dst]
        if not found:
            return {"ok": False, "error": f"nothing in {src.name} matches {pattern!r}"}
        if len(found) > BIG_MOVE and not confirmed:
            return self._gate(f"move {len(found)} items from {src.name} to {dst.name}",
                              can_confirm)
        dst.mkdir(parents=True, exist_ok=True)
        moved, skipped = [], []
        for p in found:
            if (dst / p.name).exists():
                skipped.append(p.name)   # never overwrite
                continue
            shutil.move(str(p), str(dst / p.name))
            moved.append(p)
        out = {"ok": True, "moved": len(moved), "to": str(dst)}
        if skipped:
            out["skipped_existing"] = skipped[:10]
        return out

    def do_delete(self, where: str, pattern: str,
                  confirmed=False, can_confirm=False, **_):
        folder = resolve(where)
        if folder == HOME:
            raise ValueError("pick a folder, not the whole profile")
        found = _pick(folder, pattern)
        if not found:
            return {"ok": False, "error": f"nothing in {folder.name} matches {pattern!r}"}
        if not confirmed:
            return self._gate(f"send {len(found)} item(s) from {folder.name} to the "
                              f"Recycle Bin: {_names(found)}", can_confirm)
        _recycle(found)
        return {"ok": True, "recycled": len(found), "note": "undo from the Recycle Bin"}


def _s(desc: str) -> dict:
    return {"type": "STRING", "description": desc}


WHERE = _s("folder: desktop, downloads, documents, pictures, music, videos, "
           "home, a subfolder like 'downloads/invoices', or a full path")
PATTERN = _s("a file name, part of one, or a glob like '*.pdf'")

TOOLS = [
    {"name": "media",
     "description": "Play/pause, next, previous or stop whatever is playing. "
                    "Returns what's playing afterwards (app, title, artist, status).",
     "parameters": {"type": "OBJECT", "properties": {"action": {
         "type": "STRING", "enum": list(MEDIA)}}, "required": ["action"]}},
    {"name": "volume",
     "description": "System volume. set takes level 0-100; up/down move by "
                    "level (default 10). Returns the new level.",
     "parameters": {"type": "OBJECT", "properties": {
         "action": {"type": "STRING", "enum": ["up", "down", "set", "mute", "unmute"]},
         "level": {"type": "INTEGER"}}, "required": ["action"]}},
    {"name": "status",
     "description": "Battery, volume, CPU, memory, free disk and the time.",
     "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "brightness", "description": "Screen brightness 0-100.",
     "parameters": {"type": "OBJECT", "properties": {"level": {"type": "INTEGER"}},
                    "required": ["level"]}},
    {"name": "window", "description": "Focus, minimize, maximize or snap an open window.",
     "parameters": {"type": "OBJECT", "properties": {
         "name": _s("app or window title"),
         "action": {"type": "STRING", "enum": ["focus", "minimize", "maximize",
                                               "snap_left", "snap_right"]}},
         "required": ["name", "action"]}},
    {"name": "press_keys",
     "description": "Press a key or shortcut in a named window, e.g. 'ctrl+s', "
                    "'enter', 'ctrl+t'. The window comes to the front first.",
     "parameters": {"type": "OBJECT", "properties": {
         "keys": _s("keys joined by +"), "into": _s("the open window to aim at: app name or part of its title, e.g. 'notepad', 'chrome', 'telegram'")},
         "required": ["keys", "into"]}},
    {"name": "type_text",
     "description": (
         "Type into a named open window — optionally into a named field in it "
         "(a web search box, a chat's message box). Open the app or site "
         "first. Returns verified=true only if the text reads back from the "
         "field. submit=true presses Enter after (to send or search)."),
     "parameters": {"type": "OBJECT", "properties": {
         "text": _s("exact text"), "into": _s("the open window to aim at: app name or part of its title, e.g. 'notepad', 'chrome', 'telegram'"),
         "field": _s("the field's name as shown, e.g. 'Search', 'Message'; omit for "
                     "whatever field is active"),
         "replace": {"type": "BOOLEAN", "description": "clear the field first"},
         "submit": {"type": "BOOLEAN", "description": "press Enter after typing"}},
         "required": ["text", "into"]}},
    {"name": "fix_text",
     "description": "Correct text already typed: replaces the last occurrence of "
                    "find with replace_with in the field, then reads it back.",
     "parameters": {"type": "OBJECT", "properties": {
         "into": _s("the open window to aim at: app name or part of its title, e.g. 'notepad', 'chrome', 'telegram'"), "find": _s("the wrong words, exactly as typed"),
         "replace_with": _s("what they should say (empty to delete)"),
         "field": _s("field name; omit for the active one")},
         "required": ["into", "find", "replace_with"]}},
    {"name": "read_text",
     "description": "Read what a window shows: a named field, the active field, "
                    "or the web page / document text.",
     "parameters": {"type": "OBJECT", "properties": {
         "into": _s("the open window to aim at: app name or part of its title, e.g. 'notepad', 'chrome', 'telegram'"), "field": _s("field name; optional")}, "required": ["into"]}},
    {"name": "list_controls",
     "description": "List the named buttons, links, tabs and fields in a window — "
                    "use before click or type_text when unsure of a name.",
     "parameters": {"type": "OBJECT", "properties": {"into": _s("the open window to aim at: app name or part of its title, e.g. 'notepad', 'chrome', 'telegram'")},
                    "required": ["into"]}},
    {"name": "click",
     "description": "Click a button, link, tab, menu item or checkbox by its name "
                    "in a window. Buying, paying, deleting and similar need the go-phrase.",
     "parameters": {"type": "OBJECT", "properties": {
         "into": _s("the open window to aim at: app name or part of its title, e.g. 'notepad', 'chrome', 'telegram'"), "target": _s("the control's name as shown")},
         "required": ["into", "target"]}},
    {"name": "clipboard", "description": "Read the clipboard's text, or put text on it.",
     "parameters": {"type": "OBJECT", "properties": {
         "action": {"type": "STRING", "enum": ["read", "write"]},
         "text": _s("text to write")}, "required": ["action"]}},
    {"name": "set_timer",
     "description": "A timer or reminder: chimes and shows the label when it's due.",
     "parameters": {"type": "OBJECT", "properties": {
         "minutes": {"type": "NUMBER"}, "label": _s("what it's for")},
         "required": ["minutes"]}},
    {"name": "find_files",
     "description": "Search the owner's folders by name (not contents), newest first.",
     "parameters": {"type": "OBJECT", "properties": {
         "name": PATTERN, "where": _s("folder to search under; default home")},
         "required": ["name"]}},
    {"name": "open_path", "description": "Open a file or folder with its default app.",
     "parameters": {"type": "OBJECT", "properties": {"path": WHERE},
                    "required": ["path"]}},
    {"name": "run_command",
     "description": (
         "Run a PowerShell command for anything the other tools can't do — "
         "settings, network info, installing software (winget install --id <id> "
         "-e --accept-package-agreements --accept-source-agreements; winget "
         "search first to find the id). Read-only commands run at once; "
         "anything that changes the system needs the go-phrase."),
     "parameters": {"type": "OBJECT", "properties": {
         "command": _s("one PowerShell command line"),
         "why": _s("a few words the owner will hear if it needs confirming")},
         "required": ["command"]}},
    {"name": "system", "description": "Lock the laptop, or show the desktop.",
     "parameters": {"type": "OBJECT", "properties": {"action": {
         "type": "STRING", "enum": ["lock", "show_desktop"]}}, "required": ["action"]}},
    {"name": "look",
     "description": (
         "Look at the screen or a specific window. Returns a text description "
         "of what's visible — use when you need to see something that "
         "buttons and fields can't tell you (a chart, an image, a layout, "
         "what colour something is). About 100 KB per look on cellular."),
     "parameters": {"type": "OBJECT", "properties": {
         "question": _s("what to look for, e.g. 'what is on the screen', "
                        "'read the chart', 'what colour is the button'"),
         "into": _s("a window name to look at; omit for the whole screen")}}},
    {"name": "open_app",
     "description": "Open an installed app by name; waits for its window and "
                    "brings it to the front. verified=true means the window appeared.",
     "parameters": {"type": "OBJECT", "properties": {"name": _s("app name")},
                    "required": ["name"]}},
    {"name": "open_website",
     "description": "Open a web address in the browser; verified=true when the "
                    "browser shows the site.",
     "parameters": {"type": "OBJECT", "properties": {"url": _s("e.g. youtube.com")},
                    "required": ["url"]}},
    {"name": "close_app",
     "description": "Close an open app's windows (it can still ask to save).",
     "parameters": {"type": "OBJECT", "properties": {"name": _s("app or window name")},
                    "required": ["name"]}},
    {"name": "list_folder", "description": "What's in a folder, newest first.",
     "parameters": {"type": "OBJECT", "properties": {"where": WHERE},
                    "required": ["where"]}},
    {"name": "make_folder", "description": "Create a folder.",
     "parameters": {"type": "OBJECT", "properties": {"where": WHERE, "name": _s("new folder name")},
                    "required": ["where", "name"]}},
    {"name": "rename", "description": "Rename one file or folder. Never overwrites.",
     "parameters": {"type": "OBJECT", "properties": {
         "where": WHERE, "old": PATTERN, "new": _s("new name, with extension")},
         "required": ["where", "old", "new"]}},
    {"name": "move_files",
     "description": "Move matching files into another folder. Never overwrites.",
     "parameters": {"type": "OBJECT", "properties": {
         "where": WHERE, "pattern": PATTERN, "to": WHERE},
         "required": ["where", "pattern", "to"]}},
    {"name": "delete",
     "description": "Send matching files to the Recycle Bin. Always needs the go-phrase.",
     "parameters": {"type": "OBJECT", "properties": {"where": WHERE, "pattern": PATTERN},
                    "required": ["where", "pattern"]}},
]
NAMES = {t["name"] for t in TOOLS}
