"""Usage — track how much Gemini is costing.

Gemini Live charges per second of audio in and out. The free tier has limits;
beyond that it's the owner's money. This module tracks bytes, estimates tokens
and cost, and accumulates month-over-month.

Pricing (as of 2026-09): Gemini 2.0 Flash Live
- Audio input:  ~$0.70 per 1M tokens (1 token ≈ 1 second of audio)
- Audio output: ~$2.10 per 1M tokens
- Free tier: ~15 minutes/day of audio in + out
These are rough — Google's pricing page is the source of truth.
"""
import time

from oziel import config

# rough conversions: 16 kHz int16 mono → ~32 KB/s → 1 token/s
BYTES_PER_TOKEN_IN = 32_000       # owner's mic: 16 kHz × 2 bytes
BYTES_PER_TOKEN_OUT = 48_000      # Oziel's voice: 24 kHz × 2 bytes
COST_PER_TOKEN_IN = 0.70e-6       # $0.70 / 1M tokens
COST_PER_TOKEN_OUT = 2.10e-6      # $2.10 / 1M tokens


class Meter:
    """One per app run. Tracks this session's bytes and accumulates to config."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.session_up = 0      # bytes of mic audio uploaded this session
        self.session_down = 0    # bytes of Oziel audio received this session
        self._month = time.strftime("%Y-%m")

    def _roll_month(self):
        if self.cfg.get("usage_month") != self._month:
            self.cfg["usage_month"] = self._month
            self.cfg["usage_usd"] = 0.0

    def record_up(self, n_bytes: int):
        self.session_up += n_bytes

    def record_down(self, n_bytes: int):
        self.session_down += n_bytes

    @property
    def session_cost(self) -> float:
        tokens_in = self.session_up / BYTES_PER_TOKEN_IN
        tokens_out = self.session_down / BYTES_PER_TOKEN_OUT
        return tokens_in * COST_PER_TOKEN_IN + tokens_out * COST_PER_TOKEN_OUT

    @property
    def month_cost(self) -> float:
        self._roll_month()
        return self.cfg.get("usage_usd", 0.0) + self.session_cost

    def flush(self):
        """Save accumulated usage to config. Called on session close."""
        self._roll_month()
        self.cfg["usage_usd"] = self.cfg.get("usage_usd", 0.0) + self.session_cost
        self.session_up = self.session_down = 0
        config.save(self.cfg)

    def summary(self) -> dict:
        up_mb = round(self.session_up / 1e6, 2)
        down_mb = round(self.session_down / 1e6, 2)
        return {
            "session_up_mb": up_mb,
            "session_down_mb": down_mb,
            "session_total_mb": round(up_mb + down_mb, 2),
            "session_cost_usd": round(self.session_cost, 4),
            "month": self._month,
            "month_cost_usd": round(self.month_cost, 4),
            "session_minutes": round(
                (self.session_up / BYTES_PER_TOKEN_IN +
                 self.session_down / BYTES_PER_TOKEN_OUT) / 60, 1),
        }
