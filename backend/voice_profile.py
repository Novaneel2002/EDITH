import difflib
import json
import re
import threading
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

from config import SAMPLE_RATE

PROFILE_PATH = Path(__file__).resolve().parent / "models" / "edith_voice_profile.json"
CUSTOM_VOCAB_PATH = Path(__file__).resolve().parent / "models" / "custom_vocab.txt"
AUTO_VOCAB_PATH = Path(__file__).resolve().parent / "models" / "auto_vocab.json"

_VOCAB_LOCK = threading.Lock()
_VOCAB_CACHE: Tuple[float, float, List[str]] = (0.0, 0.0, [])


def _clean_vocab_name(name: str) -> str:
    s = re.sub(r"\s+", " ", (name or "").strip())
    s = re.sub(r"^\(\d+\)\s*", "", s)  # Strip YouTube unread count prefix like "(67) Madhur Virli"
    s = re.sub(r"\s*-\s*(?:Topic|Official|VEVO|YouTube)$", "", s, flags=re.IGNORECASE).strip()
    if len(s) < 2 or len(s) > 40:
        return ""
    if s.lower() in {"youtube", "spotify", "home", "subscriptions", "shorts", "music", "unknown", "various artists"}:
        return ""
    return s


def add_auto_vocab(category: str, names: List[str], max_per_category: int = 50) -> int:
    """Persists auto-learned artist/creator names into backend/models/auto_vocab.json."""
    cleaned = []
    for raw in names:
        c = _clean_vocab_name(str(raw))
        if c:
            cleaned.append(c)
    if not cleaned:
        return 0

    with _VOCAB_LOCK:
        data: dict = {}
        if AUTO_VOCAB_PATH.exists():
            try:
                loaded = json.loads(AUTO_VOCAB_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        existing = [str(x) for x in data.get(category, []) if x]
        seen = {x.lower() for x in existing}
        added = 0
        # Prepend newly heard/played names so recent favorites stay at the front
        fresh: List[str] = []
        for c in cleaned:
            low = c.lower()
            if low not in seen:
                seen.add(low)
                fresh.append(c)
                added += 1
        merged = (fresh + existing)[:max_per_category]
        if added == 0 and len(merged) == len(existing):
            return 0
        data[category] = merged
        try:
            AUTO_VOCAB_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = AUTO_VOCAB_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(AUTO_VOCAB_PATH)
        except Exception:
            return 0
        return added


def load_vocab_names(limit: int = 80) -> List[str]:
    """Returns combined custom_vocab.txt + auto_vocab.json names (mtime-cached)."""
    global _VOCAB_CACHE
    c_mtime = CUSTOM_VOCAB_PATH.stat().st_mtime if CUSTOM_VOCAB_PATH.exists() else 0.0
    a_mtime = AUTO_VOCAB_PATH.stat().st_mtime if AUTO_VOCAB_PATH.exists() else 0.0
    if _VOCAB_CACHE[0] == c_mtime and _VOCAB_CACHE[1] == a_mtime and _VOCAB_CACHE[2]:
        return _VOCAB_CACHE[2][:limit]

    names: List[str] = []
    seen: set[str] = set()

    if CUSTOM_VOCAB_PATH.exists():
        try:
            for line in CUSTOM_VOCAB_PATH.read_text(encoding="utf-8").splitlines():
                w = _clean_vocab_name(line)
                if w and not w.startswith("#") and w.lower() not in seen:
                    seen.add(w.lower())
                    names.append(w)
        except Exception:
            pass

    if AUTO_VOCAB_PATH.exists():
        try:
            data = json.loads(AUTO_VOCAB_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in ("spotify_artists", "youtube_channels"):
                    for item in data.get(key, []):
                        w = _clean_vocab_name(str(item))
                        if w and w.lower() not in seen:
                            seen.add(w.lower())
                            names.append(w)
        except Exception:
            pass

    _VOCAB_CACHE = (c_mtime, a_mtime, names)
    return names[:limit]


def correct_known_names(query: str) -> str:
    """Fast (<1ms) phonetic/fuzzy repair of known artist/creator names inside a media query."""
    q = (query or "").strip()
    if len(q) < 4:
        return q
    known = load_vocab_names(limit=80)
    if not known:
        return q

    tokens = q.split()
    low_tokens = [re.sub(r"[^a-z0-9]", "", t.lower()) for t in tokens]
    if not tokens:
        return q

    # Check multi-word names first (longest match wins), then single-word names (>= 5 chars)
    candidates = sorted(known, key=lambda s: (-len(s.split()), -len(s)))
    for name in candidates:
        n_words = name.split()
        k = len(n_words)
        norm_name = " ".join(re.sub(r"[^a-z0-9]", "", w.lower()) for w in n_words).strip()
        if len(norm_name) < 5 or k > len(tokens):
            continue
        for i in range(len(tokens) - k + 1):
            span = " ".join(low_tokens[i : i + k]).strip()
            if not span or span == norm_name:
                continue
            ratio = difflib.SequenceMatcher(None, span, norm_name).ratio()
            threshold = 0.70 if (k >= 2 and len(norm_name) >= 8) else (0.78 if k >= 2 else 0.84)
            if ratio >= threshold:
                tokens[i : i + k] = [name]
                return " ".join(tokens)
    return q

DEFAULT_WAKE_ALIASES = [
    "hey edith",
    "edith",
    "hi edith",
    "ok edith",
    "hey edit",
    "hey edie",
    "hey edis",
    "hey eden",
    "hey eda",
    "hey eedeth",
    "hey edithh",
    "a edith",
    "ey edith",
    "he edith",
]

# Real English words that fuzzy-match "edith" and would cause false wakes ("edit this file")
FUZZY_WAKE_BLOCKLIST = {"edit", "edits", "edited", "editor", "eddie", "either", "eat", "eating", "it", "is"}
# Wake phrase must start within the first N words (allows fillers like "um", "okay")
WAKE_MAX_LEADING_WORDS = 2
# Debounce disk writes for frequent updates (commands)
SAVE_DEBOUNCE_SEC = 10.0


def _alias_resembles_wake(alias: str) -> bool:
    """A learned alias must contain a word that sounds like 'edith' (rejects junk like 'we need it')."""
    return any(
        w not in FUZZY_WAKE_BLOCKLIST and difflib.SequenceMatcher(None, w, "edith").ratio() >= 0.6
        for w in alias.split()
    )


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(n_fft: int, n_mels: int, sr: int) -> np.ndarray:
    n_freqs = n_fft // 2 + 1
    mel_min = _hz_to_mel(np.array([80.0]))[0]
    mel_max = _hz_to_mel(np.array([min(7600.0, sr / 2.0)]))[0]
    mel_points = np.linspace(mel_min, mel_max, n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    bins = np.floor((n_fft + 1) * hz_points / sr).astype(int)

    fb = np.zeros((n_mels, n_freqs), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center <= left:
            center = left + 1
        if right <= center:
            right = center + 1
        for k in range(left, min(center, n_freqs)):
            fb[m - 1, k] = (k - left) / float(center - left)
        for k in range(center, min(right, n_freqs)):
            fb[m - 1, k] = (right - k) / float(right - center)
    return fb


_MEL_FB = _build_mel_filterbank(n_fft=512, n_mels=24, sr=SAMPLE_RATE)


def extract_voice_embedding(audio_f32: np.ndarray, target_frames: int = 16) -> Optional[np.ndarray]:
    """
    Pure-NumPy acoustic fingerprint for a short wake-word utterance.
    Trims leading/trailing silence, computes 24-band log-mel spectrogram,
    time-resamples to fixed length (speed-invariant), and L2-normalizes.
    """
    if audio_f32.size < int(SAMPLE_RATE * 0.20):
        return None

    # Trim leading/trailing silence based on energy
    abs_a = np.abs(audio_f32)
    peak = float(np.max(abs_a))
    if peak < 1e-4:
        return None
    active = np.where(abs_a > peak * 0.12)[0]
    if active.size < int(SAMPLE_RATE * 0.15):
        return None
    trimmed = audio_f32[active[0] : active[-1] + 1]

    # Limit to first 1.5s (wake phrase window)
    max_len = int(SAMPLE_RATE * 1.5)
    if trimmed.size > max_len:
        trimmed = trimmed[:max_len]

    # Pre-emphasis filter to highlight consonants
    trimmed = np.append(trimmed[0], trimmed[1:] - 0.97 * trimmed[:-1])

    n_fft = 512
    hop = 160  # 10ms
    if trimmed.size < n_fft:
        trimmed = np.pad(trimmed, (0, n_fft - trimmed.size))

    num_frames = 1 + (trimmed.size - n_fft) // hop
    if num_frames < 4:
        return None

    window = np.hanning(n_fft).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(trimmed, n_fft)[::hop] * window
    mag = np.abs(np.fft.rfft(frames, n=n_fft)) ** 2
    mel = np.log1p(mag @ _MEL_FB.T)  # (num_frames, 24)

    # Resample time axis to fixed `target_frames` so fast/slow "Hey Edith" align
    src_idx = np.linspace(0, mel.shape[0] - 1, target_frames)
    resampled = np.empty((target_frames, mel.shape[1]), dtype=np.float32)
    x_orig = np.arange(mel.shape[0])
    for b in range(mel.shape[1]):
        resampled[:, b] = np.interp(src_idx, x_orig, mel[:, b])

    vec = resampled.reshape(-1)
    # Zero-mean & unit-norm (speaker/mic gain invariant)
    vec = vec - np.mean(vec)
    norm = float(np.linalg.norm(vec))
    if norm < 1e-6:
        return None
    return (vec / norm).astype(np.float32)


class VoiceProfile:
    """
    Continuously learns from the user's voice & commands (100% locally):
    1. Acoustic templates of how the user says 'Hey Edith' (improves wake detection).
    2. Personalized phonetic aliases for how Whisper transcribes the user's 'Hey Edith'.
    3. Adaptive speaking volume (RMS) so you don't have to shout or over-enunciate.
    4. Vocabulary bias prompt for Whisper (apps & phrases you actually use).
    """

    def __init__(self, path: Path = PROFILE_PATH) -> None:
        self.path = path
        self.templates: List[List[float]] = []
        self.wake_aliases: List[str] = list(DEFAULT_WAKE_ALIASES)
        self.recent_words: List[str] = [
            "Hey Edith", "Edith", "Spotify", "YouTube", "Brave", "Chrome",
            "Notepad", "WhatsApp", "Discord", "Settings", "VS Code",
        ]
        self.typical_rms: float = 0.025
        self.samples_learned: int = 0
        self._lock = threading.RLock()
        self._save_timer: Optional[threading.Timer] = None
        self._dirty = False
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            # Drop templates whose dimension doesn't match the current embedding size
            # (e.g. after changing target_frames / n_mels), otherwise matmul crashes the mic loop.
            expected_dim = 16 * _MEL_FB.shape[0]
            self.templates = [t for t in data.get("templates", []) if isinstance(t, list) and len(t) == expected_dim][-40:]
            saved_aliases = [a.lower().strip() for a in data.get("wake_aliases", []) if a]
            learned = [a for a in saved_aliases if a not in DEFAULT_WAKE_ALIASES and _alias_resembles_wake(a)]
            merged = list(dict.fromkeys(DEFAULT_WAKE_ALIASES + learned))
            self.wake_aliases = merged
            saved_words = data.get("recent_words", [])
            if saved_words:
                self.recent_words = saved_words[:40]
            self.typical_rms = float(data.get("typical_rms", 0.025))
            self.samples_learned = int(data.get("samples_learned", len(self.templates)))
        except Exception:
            pass

    def save(self) -> None:
        with self._lock:
            self._dirty = False
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
            payload = {
                "templates": self.templates[-40:],
                "wake_aliases": list(self.wake_aliases),
                "recent_words": self.recent_words[:40],
                "typical_rms": round(self.typical_rms, 5),
                "samples_learned": self.samples_learned,
            }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:
            print(f"[E.D.I.T.H.] Could not save voice profile: {exc}", flush=True)

    def _schedule_save(self) -> None:
        """Coalesces many small updates into one disk write."""
        with self._lock:
            self._dirty = True
            if self._save_timer is None:
                self._save_timer = threading.Timer(SAVE_DEBOUNCE_SEC, self.save)
                self._save_timer.daemon = True
                self._save_timer.start()

    def flush(self) -> None:
        """Writes pending changes immediately (call on shutdown)."""
        if self._dirty:
            self.save()

    def get_rms_threshold(self) -> float:
        """Adaptive speech detection threshold tuned to the user's normal speaking volume."""
        return max(0.008, min(0.020, self.typical_rms * 0.42))

    def build_whisper_prompt(self) -> str:
        """Short, clean vocabulary bias for Whisper (core wake word & app names only).
        Never stuff dozens of Spotify/YouTube artist names here — Whisper hallucinates
        them on background noise and trailing silence; artist names are instead repaired
        post-transcription via correct_known_names()."""
        words = [
            "Hey Edith", "Edith", "Spotify", "YouTube", "Instagram", "Google",
            "Chrome", "Brave", "VS Code", "Discord", "WhatsApp", "Notepad", "Settings",
        ]
        return "Hey Edith. " + ", ".join(words) + "."

    def build_whisper_hotwords(self) -> Optional[str]:
        """Disabled by default: passing dozens of artist names as hotwords causes Whisper
        to hallucinate them during ambient noise / trailing silence."""
        return None

    def acoustic_similarity(self, audio_f32: np.ndarray) -> float:
        with self._lock:
            templates = list(self.templates)
        if not templates:
            return 0.0
        emb = extract_voice_embedding(audio_f32)
        if emb is None:
            return 0.0
        mat = np.asarray(templates, dtype=np.float32)
        sims = mat @ emb
        # Average of top-3 closest templates for robustness
        top_k = np.sort(sims)[-min(3, sims.size) :]
        return float(np.mean(top_k))

    def match_wake_word(self, audio_f32: np.ndarray, transcript: str) -> Tuple[bool, str, str]:
        """
        Returns (matched, remainder_command, match_reason).
        Checks:
        1. Exact or alias match in transcript (e.g. 'hey edith', 'hey edit', etc.)
        2. Fuzzy phonetic match on the first 1-3 words (catches casual/fast pronunciation)
        3. Personal acoustic voiceprint match (if trained with >= 2 samples)
        """
        raw = transcript.strip()
        low = re.sub(r"[^a-z0-9\s]", " ", raw.lower())
        low = re.sub(r"\s+", " ", low).strip()
        words = low.split()

        # Character offset where word #WAKE_MAX_LEADING_WORDS starts: the wake phrase must begin
        # at or before it, so "I was telling edith about..." mid-sentence doesn't wake.
        max_start = len(" ".join(words[:WAKE_MAX_LEADING_WORDS])) + 1 if len(words) > WAKE_MAX_LEADING_WORDS else len(low)

        # 1. Alias match (longest first so 'hey edith' beats 'edith')
        with self._lock:
            aliases = sorted(self.wake_aliases, key=len, reverse=True)
        for alias in aliases:
            pattern = r"\b" + re.escape(alias) + r"\b"
            m = re.search(pattern, low)
            if m and m.start() <= max_start:
                remainder = low[m.end() :].strip()
                return True, remainder, f"alias:{alias}"

        # 2. Fuzzy phonetic match on opening phrase ("hey edith" / "edith")
        if words:
            if len(words) >= 2 and words[1] not in FUZZY_WAKE_BLOCKLIST:
                first_two = f"{words[0]} {words[1]}"
                ratio_two = difflib.SequenceMatcher(None, first_two, "hey edith").ratio()
                if ratio_two >= 0.78:
                    return True, " ".join(words[2:]).strip(), f"fuzzy:{first_two}({ratio_two:.2f})"
            first_one = words[0]
            if first_one not in FUZZY_WAKE_BLOCKLIST:
                ratio_one = difflib.SequenceMatcher(None, first_one, "edith").ratio()
                if ratio_one >= 0.80:
                    return True, " ".join(words[1:]).strip(), f"fuzzy:{first_one}({ratio_one:.2f})"

        # 3. Personal acoustic voiceprint match - only as a rescue for short utterances where
        #    Whisper heard little/nothing (a clear transcript of other words means it's NOT the wake word)
        if (
            len(self.templates) >= 3
            and len(words) <= 2
            and audio_f32.size <= int(SAMPLE_RATE * 2.4)
        ):
            sim = self.acoustic_similarity(audio_f32)
            thresh = 0.84 if len(self.templates) >= 8 else 0.88
            if sim >= thresh:
                return True, "", f"voiceprint:{sim:.2f}"

        return False, "", ""

    def learn_wake_sample(
        self,
        audio_f32: np.ndarray,
        transcript: str = "",
        from_explicit_training: bool = False,
    ) -> bool:
        """
        Learns from a confirmed 'Hey Edith' utterance:
        - Adds its acoustic embedding to the personal template bank
        - Updates speaking RMS level
        - If from explicit training, learns how Whisper transcribed the user's pronunciation
        """
        emb = extract_voice_embedding(audio_f32)
        if emb is None:
            return False

        with self._lock:
            # Avoid storing near-identical duplicates (keeps template bank diverse)
            if self.templates:
                mat = np.asarray(self.templates, dtype=np.float32)
                max_sim = float(np.max(mat @ emb))
                if max_sim < 0.985 or from_explicit_training:
                    self.templates.append([round(float(x), 5) for x in emb])
            else:
                self.templates.append([round(float(x), 5) for x in emb])

            self.templates = self.templates[-40:]

            # Update adaptive speaking RMS
            rms = float(np.sqrt(np.mean(audio_f32 * audio_f32)) + 1e-8)
            self.typical_rms = 0.8 * self.typical_rms + 0.2 * rms

            # During explicit training, also learn the exact phonetic string Whisper heard
            if from_explicit_training and transcript:
                cleaned = re.sub(r"[^a-z\s]", "", transcript.lower()).strip()
                cleaned = re.sub(r"\s+", " ", cleaned)
                # Never learn a common word as a wake alias (would wake on everyday speech)
                if (
                    4 <= len(cleaned) <= 22
                    and len(cleaned.split()) <= 3
                    and cleaned not in FUZZY_WAKE_BLOCKLIST
                    and _alias_resembles_wake(cleaned)
                    and cleaned not in self.wake_aliases
                ):
                    self.wake_aliases.append(cleaned)

            self.samples_learned += 1
        self.save()  # wake samples are rare & valuable -> save immediately
        return True

    def learn_command(self, command_text: str) -> None:
        """Remembers frequently used command phrases/app names for Whisper's initial_prompt."""
        cleaned = command_text.strip()
        if not cleaned or len(cleaned) > 60:
            return
        with self._lock:
            if cleaned in self.recent_words:
                self.recent_words.remove(cleaned)
            self.recent_words.insert(0, cleaned)
            self.recent_words = self.recent_words[:35]
        self._schedule_save()
