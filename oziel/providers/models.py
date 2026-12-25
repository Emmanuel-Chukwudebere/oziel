"""Centralized model identifiers & pricing constants for Oziel.

Single source of truth so live voice, batch chat/STT, vision grounding,
memory summaries, and usage estimation never drift out of sync.
"""

# Gemini Live (realtime full-duplex audio WebSocket)
LIVE_MODEL = "gemini-3.1-flash-live-preview"

# Batch models (primary + fallback for transient 5xx/404s)
CHAT_MODEL = "gemini-3.1-flash-lite"
VISION_MODEL = "gemini-3.1-flash-lite"
VISION_FALLBACK_MODELS = ("gemini-2.5-flash",)
MEMORY_MODEL = "gemini-3.1-flash-lite"
TTS_MODEL = "gemini-3.1-flash-tts-preview"

# Approximate audio pricing (USD per 1M tokens; ~1 token/s raw audio).
# Adjust here if provider pricing changes.
MODEL_PRICING = {
    LIVE_MODEL: {
        "in_per_m": 0.70,
        "out_per_m": 2.10,
    },
    "default": {
        "in_per_m": 0.70,
        "out_per_m": 2.10,
    },
}


def live_pricing(model: str = LIVE_MODEL) -> tuple[float, float]:
    """Return (cost_per_token_in, cost_per_token_out) in USD."""
    p = MODEL_PRICING.get(model, MODEL_PRICING["default"])
    return p["in_per_m"] * 1e-6, p["out_per_m"] * 1e-6
