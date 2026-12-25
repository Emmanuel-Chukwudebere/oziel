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
import concurrent.futures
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

from oziel import config, eyes, keys, secrets, touch

BIG_MOVE = 20  # moving more files than this needs the go-phrase
MAX_DELETE = 10  # refuse accidental bulk deletes without explicit allow_bulk=True
TRASH_DIR = config.CONFIG_DIR / "trash"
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

# Dangerous operators, subshells, static .NET calls, network/shell launchers,
# mutating verbs, and process-cmdline leaks.
_BLOCKED_CMD = re.compile(
    r"[>`$@&{}\[\]\n\r]|::|\|\||"
    r"\binvoke-|\biex\b|-encodedcommand|\b-enc\b|\bstart-process\b|"
    r"\bset-|\bremove-|\bnew-|\bstop-|\bcopy-|\bmove-|\brename-|\bclear-|"
    r"\badd-|\bout-file\b|\bexport-|\bwrite-|\bformat-volume\b|"
    r"\bget-credential\b|\bget-secret(?:info|vault)?\b|"
    r"\bwin32_process\b|\bcommandline\b|-includeusername\b|"
    r"\b(?:cmd|curl|wget|powershell|pwsh|certutil|bitsadmin|netsh|rundll32|mshta|wmic)(?:\.exe)?\b|"
    r"\b(?:iwr|irm)\b|"
    r"\b(?:env|variable|function|hklm|hkcu|cert)\s*:",
    re.I,
)

# Secret files & directories that must never be read without owner confirmation.
_SENSITIVE_PATH = re.compile(
    r"(?:appdata|"
    r"oziel[/\\](?:config|secrets|devices|audit|memory|guard_state)|"
    r"(?:^|[\s/\\])\.env(?:\b|\.|[\s]|$)|"
    r"(?:^|[\s/\\])\.(?:ssh|aws|gnupg|kube)(?:\b|[/\\]|$)|"
    r"(?:^|[\s/\\])\.(?:netrc|npmrc|pypirc|git-credentials)\b|"
    r"\b(?:id_rsa|id_ed25519|id_ecdsa|id_dsa|authorized_keys|known_hosts)\b|"
    r"\.(?:pem|key|pfx|p12|kdbx|dpapi)\b|"
    r"\bsecrets?\.(?:json|dpapi|ya?ml|toml|txt|env)\b|"
    r"\bcredentials?(?:\.json|\.xml)?\b|"
    r"\bconfig\.json\b|"
    r"system32[/\\]config\b|"
    r"\bntuser\.dat\b)",
    re.I,
)


def _read_only(command: str) -> bool:
    if not command or not command.strip():
        return False
    if _BLOCKED_CMD.search(command):
        return False
    # Strip quotes and normalize slashes so quoted or slash-swapped secret paths
    # cannot evade _SENSITIVE_PATH.
    norm_path = command.replace('"', " ").replace("'", " ").replace("\\", "/")
    if _SENSITIVE_PATH.search(norm_path):
        return False
    for seg in re.split(r"[|;]", command):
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


def _assert_inside_home(target: Path) -> Path:
    """Resolve target and enforce strict containment inside HOME, excluding
    AppData (prevents sibling-prefix bypasses like C:\\Users\\name2)."""
    p = target.resolve()
    home = HOME.resolve()
    if p != home and home not in p.parents:
        raise ValueError(f"{p} is outside your folders — I only touch those")
    appdata = home / "AppData"
    if p == appdata or appdata in p.parents:
        raise ValueError("app data is off limits")
    return p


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
    return _assert_inside_home(p)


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


_DANGEROUS_PATTERNS = {"*", "*.*", "?", "??", ".", "..", "**"}


def _pick_exact_or_safe(folder: Path, pattern: str, allow_glob: bool = False) -> tuple[list[Path], bool]:
    """Safe selector for destructive ops (delete).

    Returns (matches, ambiguous). Never expands a bare word into *word*
    silently for mass deletion, and rejects bare wildcard wipes.
    """
    raw = (pattern or "").strip()
    if not raw:
        return [], False
    if raw in _DANGEROUS_PATTERNS:
        raise ValueError(f"refusing bare wildcard delete pattern {raw!r} — name the exact file")

    has_glob = any(ch in raw for ch in "*?[")
    if has_glob and not allow_glob:
        # Check if user explicitly asked for a narrow extension glob like "*.tmp"
        if re.fullmatch(r"\*\.[A-Za-z0-9]{1,8}", raw):
            matches = sorted(p for p in folder.iterdir()
                             if fnmatch.fnmatch(p.name.lower(), raw.lower()))
            return matches, len(matches) > 1
        raise ValueError(f"refusing glob delete pattern {raw!r} without allow_glob=True")

    if not has_glob:
        # 1) Exact match (case-sensitive or case-insensitive)
        exact = folder / raw
        if exact.exists():
            return [exact], False
        ci = [p for p in folder.iterdir() if p.name.lower() == raw.lower()]
        if len(ci) == 1:
            return ci, False
        # 2) Substring match — ONLY auto-select if uniquely identifies 1 item
        sub = sorted(p for p in folder.iterdir() if raw.lower() in p.name.lower())
        if len(sub) <= 1:
            return sub, False
        return sub, True

    matches = sorted(p for p in folder.iterdir()
                     if fnmatch.fnmatch(p.name.lower(), raw.lower()))
    return matches, False


def _trash_root() -> Path:
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    return TRASH_DIR


def _move_to_trash(paths: list[Path]) -> tuple[str, list[dict]]:
    """Quarantine deleted items under %APPDATA%\\Oziel\\trash\\<batch_id> with
    a manifest so undo_delete can restore every item reliably (even OneDrive /
    long paths where SHFileOperation may fail or permanently unlink)."""
    batch_id = time.strftime("%Y%m%d_%H%M%S") + "_" + str(int(time.time() * 1000) % 10000)
    batch_dir = _trash_root() / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    items = []
    for idx, p in enumerate(paths):
        dst_name = f"{idx:03d}__{p.name}"
        dst = batch_dir / dst_name
        is_dir = p.is_dir()
        shutil.move(str(p), str(dst))
        items.append({
            "orig": str(p),
            "trashed": dst_name,
            "name": p.name,
            "is_dir": is_dir,
        })
    manifest = {
        "batch_id": batch_id,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(items),
        "items": items,
    }
    (batch_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return batch_id, items


def _recycle(paths: list[Path]):
    """To the Recycle Bin (undoable), properly double-null-terminated."""
    flags = (shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION
             | shellcon.FOF_SILENT | shellcon.FOF_NOERRORUI)
    pfrom = "\0".join(str(p.resolve()) for p in paths) + "\0\0"
    res, aborted = shell.SHFileOperation((0, shellcon.FO_DELETE, pfrom, None, flags))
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
_UI_EXCLUSIVE = frozenset({
    "type_text", "fix_text", "press_keys", "click", "click_at", "scroll",
    "window", "open_app", "open_website", "close_app", "read_text",
    "list_controls", "clipboard",
})


class Hands:
    def __init__(self, on_notice=None, on_screenshot=None, conductor=None):
        self.apps = _Apps()
        self.on_notice = on_notice          # callable(text): a timer rang
        self.on_screenshot = on_screenshot  # callable(meta: dict, data: bytes)
        self.conductor = conductor          # optional SessionConductor (M4)
        self._ui_lock = threading.Lock()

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
            got_clean = (got or "").strip() if isinstance(got, str) else ""
            is_terminal = bool(re.search(
                r"\b(terminal|powershell|cmd|command prompt|bash|wsl|wt|cascadia|pwsh|agy|claude)\b",
                f"{title} {into}",
                re.I,
            ))
            needs_vision = (not got_clean) or (is_terminal and len(got_clean) < 24)
            if needs_vision:
                # Auto-vision fallback when an app (e.g. Windows Terminal, canvas,
                # Electron) returns empty/minimal text over UI Automation.
                key = self._gemini_key()
                if key:
                    img, _rect = eyes.capture_image(hwnd=hwnd)
                    jpeg = eyes._compress(img, mode="sharp")
                    prompt = (
                        f"Read and transcribe the visible text in {title!r}"
                        + (f" focusing on the {field!r} field" if field else "")
                        + ". If this is a terminal or coding agent, summarize what it is "
                        "currently doing, any commands/output shown, errors, or prompts waiting for input."
                    )
                    desc = eyes.describe(jpeg, prompt, key)
                    return {
                        "ok": True,
                        "window": title,
                        "source": "vision",
                        "text": desc[:3000],
                    }
                if not got_clean:
                    return {"ok": False, "error": f"{title!r} doesn't share its text"}
            return {"ok": True, "window": title, "source": "uia",
                    "text": got[-3000:], "cut": len(got) > 3000}

    def do_list_controls(self, into: str, **_):
        """The named buttons, links and fields in a window — with automatic
        vision fallback when UIA finds too little to navigate."""
        hwnd, title = self._target(into)
        with _com():
            u = touch.uia()
            fields = [f"{n} ({k})" for _e, k, n in touch.controls(u, hwnd, touch.FIELDS) if n]
            clicks = [f"{n} ({k})" for _e, k, n in touch.controls(u, hwnd, touch.CLICKABLE) if n]
        res = {"ok": True, "window": title, "source": "uia",
               "fields": fields[:20], "clickable": clicks[:50], "more": len(clicks) > 50}
        if not fields and len(clicks) < 3:
            key = self._gemini_key()
            if key:
                img, _rect = eyes.capture_image(hwnd=hwnd)
                jpeg = eyes._compress(img, mode="sharp")
                desc = eyes.describe(
                    jpeg,
                    f"List the visible clickable buttons, tabs, and text fields in {title!r} "
                    "so an assistant knows where to click or type.",
                    key,
                )
                res["source"] = "vision"
                res["visual_summary"] = desc[:1500]
        return res

    def do_look(self, question: str = "What is on the screen?",
               into: str = "", mode: str = "sharp", monitor: str = "primary",
               mark_controls: bool = False, **_):
        """Take a screenshot and ask Gemini what it sees (supports sharp mode,
        multi-monitor, and optional Set-of-Mark control numbering)."""
        hwnd = None
        title = "the screen"
        if into:
            hwnd, title = self._target(into)
        mon = int(monitor) if str(monitor).isdigit() else monitor
        img, rect = eyes.capture_image(hwnd=hwnd, monitor=mon)
        send_img = img
        marked_count = 0
        if mark_controls and hwnd:
            try:
                with _com():
                    u = touch.uia()
                    boxes = touch.control_boxes(u, hwnd, touch.BROAD_CLICKABLE, limit=50)
                if boxes:
                    send_img = eyes.annotate_marks(img, rect, boxes)
                    marked_count = len(boxes)
            except Exception:
                pass
        jpeg = eyes._compress(send_img, mode=mode if mode in eyes.MODES else "sharp")
        kb = len(jpeg) / 1024
        key = self._gemini_key()
        if not key:
            return {"ok": False, "error": "no Gemini key for vision"}
        desc = eyes.describe(jpeg, question, key)
        res = {"ok": True, "window": title, "size_kb": round(kb),
               "mode": mode, "description": desc[:2000]}
        if marked_count:
            res["marked_controls"] = marked_count
        return res

    def do_take_screenshot(
        self,
        into: str = "",
        monitor: str = "primary",
        save: bool = True,
        copy: bool = True,
        send_to_phone: bool = False,
        mode: str = "sharp",
        **_
    ):
        """Capture a screenshot and save to Pictures/Oziel, copy to clipboard
        (CF_DIB for instant Ctrl+V), and/or push bytes to the connected phone."""
        hwnd = None
        title = "screen"
        if into:
            hwnd, title = self._target(into)
        mon = int(monitor) if str(monitor).isdigit() else monitor
        img, rect = eyes.capture_image(hwnd=hwnd, monitor=mon)
        out = {
            "ok": True,
            "window": title,
            "width": img.size[0],
            "height": img.size[1],
            "rect": list(rect),
        }
        if save:
            folder = _known("pictures") / "Oziel"
            path = eyes.save_png(img, folder)
            out["path"] = str(path)
        if copy:
            keys.copy_image_dib(img)
            out["copied"] = True
        if send_to_phone:
            jpeg = eyes._compress(img, mode=mode if mode in eyes.MODES else "sharp")
            meta = {
                "window": title,
                "width": img.size[0],
                "height": img.size[1],
                "size_kb": round(len(jpeg) / 1024),
                "mime": "image/jpeg",
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if self.on_screenshot:
                self.on_screenshot(meta, jpeg)
                out["sent_to_phone"] = True
                out["size_kb"] = meta["size_kb"]
            else:
                out["sent_to_phone"] = False
                out["note"] = "no phone connected right now; saved locally" if save else "no phone connected right now"
        return out

    def do_send_image(
        self,
        into: str,
        path: str = "",
        caption: str = "",
        submit: bool = True,
        **_
    ):
        """Paste an ACTUAL image (not a file path!) into a chat/app window.

        If path is empty, uses the latest screenshot in Pictures/Oziel (or
        captures a fresh sharp screenshot). Copies CF_DIB, focuses the window,
        presses Ctrl+V, optionally types a caption, and presses Enter.
        """
        from PIL import Image
        hwnd, title = self._target(into)
        if path:
            img_path = resolve(path)
            if not img_path.exists():
                return {"ok": False, "error": f"image not found at {img_path}"}
            img = Image.open(img_path).convert("RGB")
            source = str(img_path)
        else:
            img, _rect = eyes.capture_image(monitor="primary")
            source = "fresh_screenshot"

        keys.copy_image_dib(img)
        if not keys.focus(hwnd):
            return {"ok": False, "error": f"couldn't focus {title!r} to paste image"}
        time.sleep(0.25)
        if not touch.keys_into(hwnd, 0x11, 0x56):  # Ctrl+V
            return {"ok": False, "error": f"lost focus on {title!r} before pasting"}
        time.sleep(1.1)  # wait for WhatsApp/Telegram/Discord image preview overlay
        if caption:
            touch.type_into(hwnd, caption)
            time.sleep(0.25)
        sent = False
        if submit:
            sent = touch.keys_into(hwnd, 0x0D)  # Enter
            time.sleep(0.5)
        return {
            "ok": True,
            "window": title,
            "source": source,
            "pasted": True,
            "sent": bool(sent),
        }

    def do_record_clip(
        self,
        seconds: float = 6.0,
        into: str = "",
        fps: int = 10,
        monitor: str = "primary",
        **_
    ):
        """Record a short H.264 MP4 screen clip (1..30s) using ffmpeg and save
        it under Pictures/Oziel/Oziel_clip_<stamp>.mp4."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return {"ok": False, "error": "ffmpeg is not installed on this PC"}
        dur = max(1.0, min(30.0, float(seconds)))
        rate = max(4, min(20, int(fps)))
        hwnd = None
        title = "screen"
        if into:
            hwnd, title = self._target(into)
            rect = eyes.window_rect(hwnd)
            if rect:
                l, t, r, b = rect
                w, h = max(2, (r - l) // 2 * 2), max(2, (b - t) // 2 * 2)
                ox, oy = l, t
            else:
                _img, mon = eyes.capture_image(monitor=monitor)
                ox, oy = mon[0], mon[1]
                w, h = mon[2] // 2 * 2, mon[3] // 2 * 2
        else:
            _img, mon = eyes.capture_image(monitor=monitor)
            ox, oy = mon[0], mon[1]
            w, h = mon[2] // 2 * 2, mon[3] // 2 * 2

        folder = _known("pictures") / "Oziel"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_path = folder / f"Oziel_clip_{stamp}.mp4"
        cmd = [
            ffmpeg, "-y",
            "-f", "gdigrab",
            "-framerate", str(rate),
            "-offset_x", str(ox), "-offset_y", str(oy),
            "-video_size", f"{w}x{h}",
            "-t", str(dur),
            "-i", "desktop",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(out_path),
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=dur + 20,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "video recording timed out"}
        if proc.returncode != 0 or not out_path.exists():
            return {"ok": False, "error": (proc.stderr or "ffmpeg failed")[-300:]}
        return {
            "ok": True,
            "window": title,
            "seconds": dur,
            "fps": rate,
            "path": str(out_path),
            "size_kb": round(out_path.stat().st_size / 1024),
        }
    @staticmethod
    def _gemini_key():
        return secrets.get_gemini_key()

    def do_click(self, into: str, target: str, button: str = "left",
                 use_vision: bool = True, confirmed=False, can_confirm=False, **_):
        """Press a control by name: strict UIA -> broad UIA (Electron/canvas) ->
        DPI-aware Gemini Vision coordinate grounding fallback."""
        hwnd, title = self._target(into)
        if not confirmed and RISKY_CLICK.search(target or ""):
            return self._gate(f"click '{target}' in {title}", can_confirm)
        hit = None
        near = []
        with _com():
            u = touch.uia()
            hit = (touch.find(u, hwnd, target, touch.CLICKABLE)
                   or touch.find(u, hwnd, target, touch.FIELDS)
                   or touch.find(u, hwnd, target, touch.BROAD_CLICKABLE))
            if hit:
                el, kind, name = hit
                if not confirmed and RISKY_CLICK.search(name):
                    return self._gate(f"click '{name}' in {title}", can_confirm)
                how = touch.press(el, hwnd, button=button)
                time.sleep(0.7)
                now = win32gui.GetWindowText(hwnd) if _alive(hwnd) else None
                return {
                    "ok": True, "clicked": f"{name} ({kind})", "how": how,
                    "source": "uia", "window_now": now or "closed",
                    "changed": now != title,
                    "note": "to confirm the effect, read_text, list_controls, or look",
                }
            names = [n for _e, _k, n in touch.controls(u, hwnd, touch.BROAD_CLICKABLE) if n]
            near = difflib.get_close_matches(target, names, n=8, cutoff=0.3) or names[:15]

        # Visual grounding fallback for canvas / Electron / custom-drawn apps
        if use_vision:
            key = self._gemini_key()
            if key:
                keys.focus(hwnd)
                time.sleep(0.15)
                jpeg, _img, rect = eyes.screenshot_with_rect(hwnd=hwnd, mode="sharp")
                loc = eyes.locate_target(jpeg, target, rect, key)
                if loc.get("found"):
                    if not confirmed and RISKY_CLICK.search(loc.get("label", "")):
                        return self._gate(f"click '{loc['label']}' in {title}", can_confirm)
                    keys.click_at(loc["x"], loc["y"], button=button)
                    time.sleep(0.7)
                    now = win32gui.GetWindowText(hwnd) if _alive(hwnd) else None
                    return {
                        "ok": True,
                        "clicked": f"{loc['label']} (vision)",
                        "how": f"vision_click_{button}",
                        "source": "vision",
                        "coords": [loc["x"], loc["y"]],
                        "confidence": loc["confidence"],
                        "window_now": now or "closed",
                        "changed": now != title,
                    }
        return {"ok": False, "error": f"nothing called {target!r} in {title!r}",
                "there": near}

    def do_click_at(self, x: int | None = None, y: int | None = None,
                    target: str = "", into: str = "", button: str = "left",
                    confirmed=False, can_confirm=False, **_):
        """Click exact physical screen coordinates OR locate a visual target
        on screen/window with Gemini Vision and click its center."""
        if target and not confirmed and RISKY_CLICK.search(target):
            return self._gate(f"click '{target}'", can_confirm)
        hwnd = None
        title = "the screen"
        if into:
            hwnd, title = self._target(into)
            keys.focus(hwnd)
            time.sleep(0.15)
        if x is None or y is None:
            if not target:
                raise ValueError("give either (x, y) coordinates or a visual target")
            key = self._gemini_key()
            if not key:
                return {"ok": False, "error": "no Gemini key for visual click"}
            jpeg, _img, rect = eyes.screenshot_with_rect(hwnd=hwnd, mode="sharp")
            loc = eyes.locate_target(jpeg, target, rect, key)
            if not loc.get("found"):
                return {"ok": False, "error": f"couldn't see {target!r} in {title}",
                        "reason": loc.get("reason")}
            if not confirmed and RISKY_CLICK.search(loc.get("label", "")):
                return self._gate(f"click '{loc['label']}' in {title}", can_confirm)
            x, y = loc["x"], loc["y"]
            label = loc["label"]
            source = "vision"
        else:
            label = f"({int(x)}, {int(y)})"
            source = "coords"
        keys.click_at(int(x), int(y), button=button)
        return {"ok": True, "clicked": label, "source": source,
                "coords": [int(x), int(y)], "button": button, "window": title}

    def do_scroll(self, direction: str = "down", amount: int = 5,
                  into: str = "", **_):
        """Scroll inside a named window or at the center of the primary screen."""
        hwnd = None
        title = "the screen"
        if into:
            hwnd, title = self._target(into)
            keys.focus(hwnd)
            rect = eyes.window_rect(hwnd)
            if rect:
                cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
            else:
                cx, cy = 640, 360
        else:
            _img, mon = eyes.capture_image(monitor="primary")
            cx, cy = mon[0] + mon[2] // 2, mon[1] + mon[3] // 2
        keys.scroll_at(cx, cy, direction=direction, amount=amount)
        return {"ok": True, "window": title, "direction": direction, "amount": int(amount)}

    def do_run_chain(self, steps: list, confirmed=False, can_confirm=False, **_):
        """Execute a DAG of actions with parallel waves and dependency gating.

        Each step: {"id": "s1", "tool": "open_app", "args": {...},
                    "depends_on": ["s0"], "on_error": "stop" | "continue"}.
        Independent ready steps run simultaneously; UI-exclusive steps serialize
        automatically. Stops downstream branches on failure or needs_go_phrase.
        """
        if isinstance(steps, str):
            try:
                steps = json.loads(steps)
            except json.JSONDecodeError as e:
                raise ValueError(f"steps JSON is invalid: {e}")
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps must be a non-empty list")
        if len(steps) > 12:
            raise ValueError("chains are capped at 12 steps")

        norm_steps = []
        seen_ids = set()
        for idx, raw in enumerate(steps):
            if not isinstance(raw, dict):
                raise ValueError(f"step {idx} must be an object")
            sid = str(raw.get("id") or f"s{idx + 1}")
            if sid in seen_ids:
                raise ValueError(f"duplicate step id {sid!r}")
            seen_ids.add(sid)
            tool = str(raw.get("tool") or "").strip()
            if not tool or tool == "run_chain":
                raise ValueError(f"invalid step tool {tool!r}")
            args = raw.get("args")
            if isinstance(args, str):
                s = args.strip()
                if not s:
                    args = {}
                else:
                    try:
                        args = json.loads(s)
                    except json.JSONDecodeError as e:
                        raise ValueError(f"step {sid!r} args string is invalid JSON: {e}")
            if args is None and raw.get("args_json") is not None:
                aj = str(raw.get("args_json") or "").strip()
                if not aj:
                    args = {}
                else:
                    try:
                        args = json.loads(aj)
                    except json.JSONDecodeError as e:
                        raise ValueError(f"step {sid!r} args_json is invalid JSON: {e}")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ValueError(f"step {sid!r} args must be an object")
            raw_deps = raw.get("depends_on") or []
            if isinstance(raw_deps, str):
                deps = [raw_deps.strip()] if raw_deps.strip() else []
            else:
                deps = [str(d) for d in raw_deps if str(d).strip()]
            on_error = str(raw.get("on_error") or "stop").lower()
            norm_steps.append({
                "id": sid, "tool": tool, "args": args,
                "depends_on": deps, "on_error": on_error,
            })

        for st in norm_steps:
            missing = [d for d in st["depends_on"] if d not in seen_ids]
            if missing:
                raise ValueError(f"step {st['id']!r} depends on unknown step(s): {missing}")

        remaining = {st["id"]: st for st in norm_steps}
        results: dict[str, dict] = {}
        waves: list[list[str]] = []
        halted = False
        pending_gate = None

        def _exec_step(st: dict) -> dict:
            if st["tool"] in _UI_EXCLUSIVE:
                with self._ui_lock:
                    return self.call(st["tool"], st["args"],
                                     confirmed=confirmed, can_confirm=can_confirm)
            return self.call(st["tool"], st["args"],
                             confirmed=confirmed, can_confirm=can_confirm)

        while remaining and not halted:
            ready = [
                st for st in remaining.values()
                if all(d in results for d in st["depends_on"])
            ]
            if not ready:
                raise ValueError("circular dependency in chain steps")

            # Skip steps whose prerequisite failed
            runnable = []
            for st in ready:
                bad_deps = [d for d in st["depends_on"] if not results[d].get("ok")]
                if bad_deps:
                    results[st["id"]] = {
                        "ok": False, "skipped": True,
                        "error": f"skipped because prerequisite failed: {bad_deps}",
                    }
                    remaining.pop(st["id"], None)
                else:
                    runnable.append(st)

            if not runnable:
                continue

            waves.append([st["id"] for st in runnable])
            if len(runnable) == 1:
                st = runnable[0]
                results[st["id"]] = _exec_step(st)
                remaining.pop(st["id"], None)
            else:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(len(runnable), 6)
                ) as pool:
                    fut_map = {pool.submit(_exec_step, st): st for st in runnable}
                    for fut in concurrent.futures.as_completed(fut_map):
                        st = fut_map[fut]
                        try:
                            results[st["id"]] = fut.result()
                        except Exception as e:
                            results[st["id"]] = {"ok": False, "error": str(e)}
                        remaining.pop(st["id"], None)

            for st in runnable:
                res = results[st["id"]]
                if res.get("status") == "needs_go_phrase":
                    pending_gate = {"step": st["id"], "summary": res.get("summary")}
                    halted = True
                    break
                if not res.get("ok") and st["on_error"] == "stop":
                    halted = True
                    break

        if pending_gate:
            return {
                "ok": False,
                "status": "needs_go_phrase",
                "summary": pending_gate["summary"],
                "paused_at": pending_gate["step"],
                "waves": waves,
                "results": results,
            }

        all_ok = all(r.get("ok") for r in results.values()) and not remaining
        return {
            "ok": all_ok,
            "completed": len(results),
            "remaining": list(remaining.keys()),
            "waves": waves,
            "results": results,
        }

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
        if p.is_dir():
            # Reuse an existing Explorer window for this folder instead of spawning duplicates
            existing = next(
                (w for w in _windows()
                 if w[2].lower() == "explorer" and _norm(p.name) in _norm(w[1])),
                None,
            )
            if existing:
                front = keys.focus(existing[0])
                return {"ok": True, "opened": p.name, "already_open": True,
                        "window": existing[1], "in_front": front}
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
        out = secrets.redact((r.stdout or "").strip())
        err = secrets.redact((r.stderr or "").strip())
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
        # First check if a matching window is already open so we never spawn
        # duplicate File Explorer ("Documents") windows via explorer.exe fallback.
        existing = _find_window(name)
        if existing:
            front = keys.focus(existing[0])
            return {"ok": True, "verified": True, "already_open": True,
                    "opened": existing[1], "window": existing[1], "in_front": front}
        app = self.apps.find(name)
        if not app:
            return {"ok": False, "error": f"no app called {name!r} in the Start menu"}
        existing_app = _find_window(app["name"])
        if existing_app:
            front = keys.focus(existing_app[0])
            return {"ok": True, "verified": True, "already_open": True,
                    "opened": app["name"], "window": existing_app[1], "in_front": front}
        before = {w[0] for w in _windows()}
        try:
            os.startfile(f"shell:AppsFolder\\{app['id']}")
        except OSError:
            return {"ok": False, "verified": False,
                    "error": f"couldn't launch {app['name']}"}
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
        if not name or name.strip() in ("", ".", "..") or ".." in name or "/" in name or "\\" in name:
            raise ValueError("folder names can't contain paths — just the name")
        target = _assert_inside_home(resolve(where) / name)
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

    def do_delete(self, where: str, pattern: str, allow_glob: bool = False,
                  allow_bulk: bool = False, confirmed=False, can_confirm=False, **_):
        """Safely quarantine matching item(s) into Oziel's undoable trash.

        Refuses bare wildcards ('*', '*.*'), pauses when a partial name matches
        multiple files (so it never wipes a folder by accident), caps batch size
        unless allow_bulk=True, and always supports undo_delete.
        """
        folder = resolve(where)
        if folder == HOME:
            raise ValueError("pick a folder, not the whole profile")
        found, ambiguous = _pick_exact_or_safe(folder, pattern, allow_glob=allow_glob)
        if not found:
            return {"ok": False, "error": f"nothing in {folder.name} matches {pattern!r}"}
        if ambiguous:
            return {
                "ok": False,
                "status": "ambiguous",
                "count": len(found),
                "matches": [p.name + ("/" if p.is_dir() else "") for p in found[:20]],
                "error": (
                    f"{pattern!r} matched {len(found)} items in {folder.name} — "
                    "nothing was deleted. Ask the owner which exact name to delete."
                ),
            }
        if len(found) > MAX_DELETE and not allow_bulk:
            return {
                "ok": False,
                "status": "bulk_blocked",
                "count": len(found),
                "matches": [p.name for p in found[:15]],
                "error": (
                    f"refusing to delete {len(found)} items at once (cap is {MAX_DELETE}). "
                    "Narrow the pattern or pass allow_bulk=true after confirming the exact count."
                ),
            }
        if not confirmed:
            return self._gate(
                f"move {len(found)} item(s) from {folder.name} to Oziel Trash (undoable): "
                f"{_names(found, n=8)}",
                can_confirm,
            )
        batch_id, items = _move_to_trash(found)
        return {
            "ok": True,
            "deleted": len(items),
            "batch_id": batch_id,
            "items": [it["name"] for it in items[:10]],
            "note": "say 'undo delete' to restore these exact items",
        }

    def _need_conductor(self):
        if self.conductor is None:
            raise ValueError("coding session conductor is not attached")
        return self.conductor

    def do_session_start(self, command: str, cwd: str = "", confirmed=False, can_confirm=False, **_):
        """Start a managed terminal/coding session (safe read-only or confirmed)."""
        cmd = (command or "").strip()
        if not cmd:
            raise ValueError("empty command")
        if not confirmed and not _read_only(cmd):
            return self._gate(f"start session: {cmd}", can_confirm)
        return self._need_conductor().start_session(cmd, cwd=cwd or None)

    def do_session_list(self, tail: int = 8, **_):
        """List active/recent managed coding sessions and their latest output lines."""
        return {"ok": True, "sessions": self._need_conductor().list_sessions(tail=tail)}

    def do_session_read(self, session_id: str, tail: int = 30, **_):
        """Read the latest terminal output tail of a managed coding session."""
        return self._need_conductor().read_output(session_id, tail=tail)

    def do_session_input(self, session_id: str, text: str, **_):
        """Send a reply/line to a managed coding session (respects human-control lock)."""
        return self._need_conductor().send_input(session_id, text)

    def do_session_stop(self, session_id: str, **_):
        """Stop a running managed coding session."""
        return self._need_conductor().stop_session(session_id)

    def do_list_trash(self, limit: int = 10, **_):
        """List recent undoable delete batches stored locally on this laptop."""
        root = _trash_root()
        batches = []
        for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
            mp = entry / "manifest.json"
            if not entry.is_dir() or not mp.exists():
                continue
            try:
                data = json.loads(mp.read_text(encoding="utf-8"))
                batches.append({
                    "batch_id": data["batch_id"],
                    "ts": data.get("ts"),
                    "count": data.get("count", len(data.get("items", []))),
                    "items": [it["name"] for it in data.get("items", [])[:8]],
                })
            except (OSError, json.JSONDecodeError, KeyError):
                continue
            if len(batches) >= max(1, min(30, int(limit))):
                break
        return {"ok": True, "batches": batches}

    def do_undo_delete(self, batch_id: str = "", **_):
        """Restore a deleted batch (default: most recent) back to original paths."""
        root = _trash_root()
        target_dir = None
        if batch_id:
            if "/" in batch_id or "\\" in batch_id or ".." in batch_id:
                raise ValueError("invalid batch_id")
            cand = root / batch_id
            if not (cand / "manifest.json").exists():
                return {"ok": False, "error": f"no trash batch {batch_id!r}"}
            target_dir = cand
        else:
            for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
                if entry.is_dir() and (entry / "manifest.json").exists():
                    target_dir = entry
                    break
        if target_dir is None:
            return {"ok": False, "error": "Oziel trash is empty — nothing to undo"}

        manifest = json.loads((target_dir / "manifest.json").read_text(encoding="utf-8"))
        restored, skipped = [], []
        for it in manifest.get("items", []):
            src = target_dir / it["trashed"]
            orig = Path(it["orig"])
            if not src.exists():
                skipped.append(f"{it['name']} (missing in trash)")
                continue
            _assert_inside_home(orig)
            orig.parent.mkdir(parents=True, exist_ok=True)
            dst = orig
            if dst.exists():
                dst = orig.with_name(f"{orig.stem}_restored{orig.suffix}")
                idx = 2
                while dst.exists():
                    dst = orig.with_name(f"{orig.stem}_restored_{idx}{orig.suffix}")
                    idx += 1
            shutil.move(str(src), str(dst))
            restored.append(str(dst))
        shutil.rmtree(target_dir, ignore_errors=True)
        return {
            "ok": True,
            "batch_id": manifest.get("batch_id"),
            "restored": len(restored),
            "paths": restored[:10],
            "skipped": skipped,
        }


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
     "description": (
         "Click a button, link, tab, menu item, or visual control by name in a "
         "window. Uses UI Automation first, then automatically falls back to "
         "vision grounding for canvas/Electron/custom apps. Buying, paying, "
         "deleting and similar need the go-phrase."),
     "parameters": {"type": "OBJECT", "properties": {
         "into": _s("the open window to aim at: app name or part of its title"),
         "target": _s("the control's name or brief visual description"),
         "button": {"type": "STRING", "enum": ["left", "right", "double"]},
         "use_vision": {"type": "BOOLEAN", "description": "fallback to visual locating (default true)"}},
         "required": ["into", "target"]}},
    {"name": "click_at",
     "description": (
         "Click exact screen coordinates (x, y) OR visually find and click any "
         "on-screen target (icon, canvas button, image element) with Gemini Vision."),
     "parameters": {"type": "OBJECT", "properties": {
         "x": {"type": "INTEGER"}, "y": {"type": "INTEGER"},
         "target": _s("visual description of what to click if x,y omitted"),
         "into": _s("optional window name to focus & search within"),
         "button": {"type": "STRING", "enum": ["left", "right", "double"]}}}},
    {"name": "scroll",
     "description": "Scroll mouse wheel up/down/left/right inside a window or screen.",
     "parameters": {"type": "OBJECT", "properties": {
         "direction": {"type": "STRING", "enum": ["up", "down", "left", "right"]},
         "amount": {"type": "INTEGER", "description": "wheel ticks (default 5)"},
         "into": _s("optional window name")},
         "required": ["direction"]}},
    {"name": "take_screenshot",
     "description": (
         "Capture a screenshot of the screen, monitor, or window. Saves to "
         "Pictures/Oziel, copies image to clipboard by default for Ctrl+V, "
         "and can send directly to the owner's connected phone."),
     "parameters": {"type": "OBJECT", "properties": {
         "into": _s("optional window name; omit for monitor"),
         "monitor": _s("primary, all, or 1-based monitor index"),
         "save": {"type": "BOOLEAN", "description": "save PNG to Pictures/Oziel (default true)"},
         "copy": {"type": "BOOLEAN", "description": "copy image to clipboard for Ctrl+V (default true)"},
         "send_to_phone": {"type": "BOOLEAN", "description": "stream screenshot to connected phone (default false)"},
         "mode": {"type": "STRING", "enum": ["fast", "sharp"]}}}},
    {"name": "send_image",
     "description": (
         "Send an ACTUAL image (NOT a file path text!) into a chat app like "
         "WhatsApp, Telegram, Discord, or Slack using clipboard paste (Ctrl+V). "
         "If path is omitted, captures a fresh screenshot automatically."),
     "parameters": {"type": "OBJECT", "properties": {
         "into": _s("chat window name, e.g. 'WhatsApp', 'Chrome', 'Telegram'"),
         "path": _s("optional path to an image file; omit for fresh screenshot"),
         "caption": _s("optional caption text"),
         "submit": {"type": "BOOLEAN", "description": "press Enter to send (default true)"}},
         "required": ["into"]}},
    {"name": "record_clip",
     "description": (
         "Record a short MP4 video clip (1 to 30 seconds) of the screen or a "
         "specific window and save it to Pictures/Oziel."),
     "parameters": {"type": "OBJECT", "properties": {
         "seconds": {"type": "NUMBER", "description": "clip length 1-30s (default 6)"},
         "into": _s("optional window name; omit for full screen"),
         "fps": {"type": "INTEGER", "description": "frames per second (default 10)"},
         "monitor": _s("primary, all, or monitor index")}}},
    {"name": "run_chain",
     "description": (
         "Run multiple actions in order or in parallel. Independent steps run at "
         "the same time; steps with depends_on wait for prerequisites. Stops cleanly "
         "if a step fails or needs the go-phrase."),
     "parameters": {"type": "OBJECT", "properties": {
         "steps": {
             "type": "ARRAY",
             "description": "List of steps to execute",
             "items": {
                 "type": "OBJECT",
                 "properties": {
                     "id": _s("unique step id, e.g. s1"),
                     "tool": _s("tool name, e.g. click, type_text, read_text, look, status"),
                     "args_json": _s("JSON object string of tool arguments, e.g. '{\"into\":\"chrome\",\"target\":\"Oziel\"}'"),
                     "depends_on": {"type": "ARRAY", "items": {"type": "STRING"}},
                     "on_error": {"type": "STRING", "enum": ["stop", "continue"]},
                 },
                 "required": ["id", "tool", "args_json"],
             },
         }},
         "required": ["steps"]}},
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
         "of what's visible — use sharp mode for small text/errors, or "
         "mark_controls=true to number clickable buttons with Set-of-Mark."),
     "parameters": {"type": "OBJECT", "properties": {
         "question": _s("what to look for, e.g. 'what is on the screen', "
                        "'read the chart', 'what colour is the button'"),
         "into": _s("a window name to look at; omit for the whole screen"),
         "mode": {"type": "STRING", "enum": ["fast", "sharp"]},
         "monitor": _s("primary, all, or 1-based monitor index"),
         "mark_controls": {"type": "BOOLEAN"}}}},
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
     "description": (
         "Move matching item(s) to Oziel Trash (100% undoable with undo_delete). "
         "Always needs the go-phrase. Refuses bare wildcards ('*', '*.*') and "
         "stops if a partial name matches multiple items so nothing is deleted by mistake."),
     "parameters": {"type": "OBJECT", "properties": {
         "where": WHERE,
         "pattern": _s("exact filename (preferred) or narrow pattern"),
         "allow_glob": {"type": "BOOLEAN", "description": "allow glob wildcard (default false)"},
         "allow_bulk": {"type": "BOOLEAN", "description": "allow >10 items after confirming count (default false)"}},
         "required": ["where", "pattern"]}},
    {"name": "list_trash",
     "description": "List recent deleted batches stored in Oziel Trash that can be undone.",
     "parameters": {"type": "OBJECT", "properties": {"limit": {"type": "INTEGER"}}}},
    {"name": "undo_delete",
     "description": "Restore deleted files from Oziel Trash back to their original paths (default: most recent batch).",
     "parameters": {"type": "OBJECT", "properties": {"batch_id": _s("optional batch id from list_trash")}}},
    {"name": "session_start",
     "description": "Start a managed terminal or coding session whose output Oziel and the phone can monitor and control.",
     "parameters": {"type": "OBJECT", "properties": {
         "command": _s("command to run"),
         "cwd": _s("optional working directory")},
         "required": ["command"]}},
    {"name": "session_list",
     "description": "List managed terminal and coding sessions with their status and recent output lines.",
     "parameters": {"type": "OBJECT", "properties": {"tail": {"type": "INTEGER"}}}},
    {"name": "session_read",
     "description": "Read the latest output tail from a managed coding session by session_id.",
     "parameters": {"type": "OBJECT", "properties": {
         "session_id": _s("session id from session_list"),
         "tail": {"type": "INTEGER"}},
         "required": ["session_id"]}},
    {"name": "session_input",
     "description": "Send a line of text or confirmation reply to a managed coding session.",
     "parameters": {"type": "OBJECT", "properties": {
         "session_id": _s("session id from session_list"),
         "text": _s("line to send")},
         "required": ["session_id", "text"]}},
    {"name": "session_stop",
     "description": "Stop a running managed coding session.",
     "parameters": {"type": "OBJECT", "properties": {
         "session_id": _s("session id from session_list")},
         "required": ["session_id"]}},
]
NAMES = {t["name"] for t in TOOLS}
