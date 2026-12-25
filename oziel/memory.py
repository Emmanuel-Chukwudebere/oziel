"""Persistent Memory — learns the user, their device, and past sessions.

Stored locally on the Windows laptop (`%APPDATA%\\Oziel\\memory.json` and
`profile.json`) and included in encrypted R2 backups so memory survives
restarts and laptop swaps.
"""
import json
import time

from oziel import config
from oziel.providers import models

MEMORY_PATH = config.CONFIG_DIR / "memory.json"
PROFILE_PATH = config.CONFIG_DIR / "profile.json"
MAX_SESSIONS = 30     # keep the last N session summaries
MAX_CHARS = 600       # each summary, compressed
MAX_FACTS = 25        # max learned facts per category


def _atomic_write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load() -> list[dict]:
    """[{ts, summary}, ...] most recent last."""
    if not MEMORY_PATH.exists():
        return []
    try:
        data = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save(sessions: list[dict]):
    _atomic_write(MEMORY_PATH, json.dumps(sessions[-MAX_SESSIONS:], indent=2))


def add(summary: str):
    """Append one session's summary."""
    sessions = load()
    sessions.append({"ts": time.strftime("%Y-%m-%d %H:%M"), "summary": summary[:MAX_CHARS]})
    save(sessions)


def load_profile() -> dict:
    """Structured long-term facts about the owner and their Windows PC."""
    default = {"user_facts": [], "device_facts": []}
    if not PROFILE_PATH.exists():
        return default
    try:
        data = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        return {
            "user_facts": [str(x) for x in data.get("user_facts", []) if x][:MAX_FACTS],
            "device_facts": [str(x) for x in data.get("device_facts", []) if x][:MAX_FACTS],
        }
    except (json.JSONDecodeError, OSError):
        return default


def save_profile(profile: dict) -> None:
    clean = {
        "user_facts": [str(x).strip() for x in profile.get("user_facts", []) if str(x).strip()][-MAX_FACTS:],
        "device_facts": [str(x).strip() for x in profile.get("device_facts", []) if str(x).strip()][-MAX_FACTS:],
    }
    _atomic_write(PROFILE_PATH, json.dumps(clean, indent=2))


def merge_facts(user_facts: list[str] | None = None, device_facts: list[str] | None = None) -> dict:
    """Merge new learned facts without case-insensitive duplicates."""
    prof = load_profile()
    for key, incoming in (("user_facts", user_facts or []), ("device_facts", device_facts or [])):
        seen = {x.lower().strip() for x in prof[key]}
        for raw in incoming:
            item = str(raw).strip()[:140]
            if item and item.lower() not in seen:
                prof[key].append(item)
                seen.add(item.lower())
    save_profile(prof)
    return prof


def summarise_transcript(transcript: str, api_key: str) -> str | None:
    """Ask Gemini to compress a conversation into a few lines."""
    if len(transcript.strip()) < 40:
        return None
    import requests
    api = "https://generativelanguage.googleapis.com/v1beta"
    body = {
        "contents": [{"parts": [{"text":
            "Summarise this voice-assistant conversation in 2-4 short bullet "
            "points. Focus on: what the owner asked, what was done, what they "
            "liked or disliked, and any preferences worth remembering. "
            "Be concrete ('opened Spotify, played lo-fi beats') not vague. "
            "Use plain text, no markdown.\n\n" + transcript[-6000:]
        }]}],
        "generationConfig": {"maxOutputTokens": 250},
    }
    headers = {"x-goog-api-key": api_key}
    try:
        r = requests.post(
            f"{api}/models/{models.MEMORY_MODEL}:generateContent",
            json=body, headers=headers, timeout=20,
        )
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts).strip()[:MAX_CHARS]
    except Exception:
        return None


def extract_facts(transcript: str, api_key: str) -> dict:
    """Extract durable user & device facts from a conversation."""
    if len(transcript.strip()) < 60:
        return {"user_facts": [], "device_facts": []}
    import requests
    api = "https://generativelanguage.googleapis.com/v1beta"
    prompt = (
        "Extract ONLY durable, reusable facts worth remembering across sessions "
        "as a single JSON object (no markdown):\n"
        '{"user_facts": ["..."], "device_facts": ["..."]}\n'
        "- user_facts: habits, preferences, frequent contacts, preferred style.\n"
        "- device_facts: apps used, project folders, browser, terminal, OS quirks.\n"
        "Never include secrets, passwords, API keys, or one-off noise. "
        "Return empty arrays if nothing durable was learned.\n\n" + transcript[-6000:]
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 250},
    }
    try:
        r = requests.post(
            f"{api}/models/{models.MEMORY_MODEL}:generateContent",
            json=body, headers={"x-goog-api-key": api_key}, timeout=20,
        )
        r.raise_for_status()
        text = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"]).strip()
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return {"user_facts": [], "device_facts": []}
        data = json.loads(text[start:end + 1])
        return {
            "user_facts": list(data.get("user_facts", [])) if isinstance(data.get("user_facts"), list) else [],
            "device_facts": list(data.get("device_facts", [])) if isinstance(data.get("device_facts"), list) else [],
        }
    except Exception:
        return {"user_facts": [], "device_facts": []}


def prompt_block() -> str:
    """The persistent memory section injected into every new session."""
    blocks = []
    prof = load_profile()
    if prof["user_facts"]:
        blocks.append("What you know about the owner:\n" + "\n".join(f"- {f}" for f in prof["user_facts"][-12:]))
    if prof["device_facts"]:
        blocks.append("What you know about this Windows PC:\n" + "\n".join(f"- {f}" for f in prof["device_facts"][-12:]))
    sessions = load()
    if sessions:
        recent = sessions[-6:]
        blocks.append("Recent conversations:\n" + "\n".join(f"[{s['ts']}] {s['summary']}" for s in recent))
    return ("\n\n".join(blocks) + "\n") if blocks else ""
