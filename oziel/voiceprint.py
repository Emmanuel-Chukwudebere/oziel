"""Voiceprint — is this the owner speaking? Fully local.

The wake word (wake.py) hears the word "Oziel"; this hears whose voice said
it. WeSpeaker's ResNet34-LM (Apache-2.0, 26 MB in oziel/models/, trained
on VoxCeleb for speaker verification) turns speech into a 256-d voiceprint;
the owner's print is the mean of their enrollment takes, and it keeps
adapting from audio the owner speaks once awake, so it learns their room
and their mic, not just the chime-prompted takes.

Features are Kaldi-style 80-band log-mel filterbanks (25 ms / 10 ms,
povey window), computed here in numpy so nothing else needs installing.
"""
import numpy as np
import onnxruntime as ort

from oziel import config
from oziel.wake import MODELS

PRINT = config.CONFIG_DIR / "voiceprint.npy"
RATE = 16_000
FRAME, SHIFT, NFFT, BINS = 400, 160, 512, 80
MIN_SECONDS = 0.4        # for enrolling and learning: a solid sample
SCORE_SECONDS = 0.2      # for checking a wake: "Oziel" said quickly is short
SEEDED = 4               # weight once learned from speech (enrollment gives <= 3)


def _mel_banks() -> np.ndarray:
    mel = lambda f: 1127.0 * np.log(1.0 + f / 700.0)
    lo, hi = mel(20.0), mel(RATE / 2)
    edges = np.linspace(lo, hi, BINS + 2)
    fft_mel = mel(np.arange(NFFT // 2 + 1) * RATE / NFFT)
    banks = np.zeros((BINS, NFFT // 2 + 1), np.float32)
    for b in range(BINS):
        left, centre, right = edges[b:b + 3]
        up = (fft_mel - left) / (centre - left)
        down = (right - fft_mel) / (right - centre)
        banks[b] = np.clip(np.minimum(up, down), 0, None)
    return banks


_BANKS = _mel_banks()
_WINDOW = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(FRAME) / (FRAME - 1))) ** 0.85


def fbank(pcm: np.ndarray) -> np.ndarray:
    """int16 16 kHz -> (frames, 80) log-mel, mean-normalised over time."""
    x = pcm.astype(np.float32)          # the model wants int16-scale samples
    n = 1 + (len(x) - FRAME) // SHIFT
    if n < 1:
        return np.zeros((0, BINS), np.float32)
    idx = np.arange(FRAME)[None] + SHIFT * np.arange(n)[:, None]
    f = x[idx]
    f = f - f.mean(axis=1, keepdims=True)
    f = np.concatenate([f[:, :1] * 0.03, f[:, 1:] - 0.97 * f[:, :-1]], axis=1)
    spec = np.abs(np.fft.rfft(f * _WINDOW, NFFT)) ** 2
    feats = np.log(np.maximum(spec @ _BANKS.T, 1.1920929e-07))
    return (feats - feats.mean(axis=0)).astype(np.float32)


class _Model:
    _inst = None

    def __init__(self):
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.s = ort.InferenceSession(str(MODELS / "speaker.onnx"), opts,
                                      providers=["CPUExecutionProvider"])

    @classmethod
    def get(cls):
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst


def _voiced(pcm: np.ndarray) -> np.ndarray:
    """Drop the silent 10 ms stretches so the print is all voice."""
    frames = pcm[: len(pcm) // SHIFT * SHIFT].reshape(-1, SHIFT).astype(np.float32)
    rms = np.sqrt((frames ** 2).mean(axis=1))
    keep = rms > max(0.25 * rms.max(), 200) if len(rms) else rms
    return frames[keep].astype(np.int16).ravel() if keep.any() else pcm


def embed(pcm: np.ndarray, min_seconds: float = MIN_SECONDS) -> np.ndarray | None:
    pcm = _voiced(pcm)
    if len(pcm) < min_seconds * RATE:
        return None
    feats = fbank(pcm)
    e = _Model.get().s.run(None, {"feats": feats[None]})[0][0]
    return e / np.linalg.norm(e)


def similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


class Voiceprint:
    """The owner's print: enrolled from takes, refined by later speech."""

    def __init__(self, vec: np.ndarray, weight: float):
        self.vec, self.weight = vec, weight

    @classmethod
    def load(cls) -> "Voiceprint | None":
        if not PRINT.exists():
            return None
        d = np.load(PRINT)
        return cls(d[:-1], float(d[-1]))

    def save(self):
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        np.save(PRINT, np.append(self.vec, self.weight))

    def score(self, pcm: np.ndarray) -> float | None:
        e = embed(pcm, SCORE_SECONDS)
        return None if e is None else similarity(e, self.vec)

    def reseed(self, pcm: np.ndarray) -> bool:
        """Start the print over from real conversation. Three short takes of
        "Oziel" are little to go on; seconds of the owner talking, on their
        own mic in their own room, are far more."""
        e = embed(pcm)
        if e is None:
            return False
        self.vec, self.weight = e, float(SEEDED)
        self.save()
        return True

    def adapt(self, pcm: np.ndarray, floor: float) -> float | None:
        """Fold in speech that already sounds like the owner (above floor),
        so the print drifts toward the owner's real conditions and never
        toward a guest's voice."""
        e = embed(pcm)
        if e is None:
            return None
        s = similarity(e, self.vec)
        if s >= floor:
            w = min(self.weight, 30.0)   # recent speech keeps some pull
            v = self.vec * w + e
            self.vec = v / np.linalg.norm(v)
            self.weight = w + 1
            self.save()
        return s


def enroll(takes: list[np.ndarray]) -> Voiceprint | None:
    es = [e for e in (embed(t) for t in takes) if e is not None]
    if not es:
        return None
    v = np.mean(es, axis=0)
    vp = Voiceprint(v / np.linalg.norm(v), float(len(es)))
    vp.save()
    return vp
