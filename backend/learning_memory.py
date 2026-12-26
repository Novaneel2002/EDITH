import difflib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MEMORY_PATH = Path(__file__).resolve().parent / "models" / "edith_learning_memory.json"

# Only safe, deterministic tools are eligible for automatic <1ms shortcut promotion
SAFE_SHORTCUT_TOOLS = {
    "open_app",
    "close_app",
    "open_url",
    "web_search",
    "youtube_control",
    "spotify_control",
    "system_control",
    "instagram_profile",
    "open_my_profile",
}

MAX_SHORTCUTS = 120
MAX_PREFERENCES = 40
SAVE_DEBOUNCE_SEC = 5.0
PROMOTE_MIN_COUNT = 3        # Must succeed 3+ times identically before becoming an auto-shortcut
STALE_CANDIDATE_SEC = 7 * 86400  # Auto-prune unpromoted 1-2x candidates after 7 days

_FILLER_OR_NOISE = {
    "hi", "hey", "hello", "yo", "ok", "okay", "yes", "yeah", "yep", "no", "nope",
    "uh", "um", "hmm", "hm", "ah", "oh", "eh", "huh", "wow", "lol", "haha",
    "thanks", "thank you", "thanks for watching", "thank you for watching",
    "bye", "goodbye", "hey edith", "edith", "done", "stop", "cancel",
}

_BLOCKED_SHORTCUT_PREFIXES = (
    "no ", "actually ", "not that", "i meant ", "remember ", "forget ", "note that ",
)


def _norm_phrase(text: str) -> str:
    s = re.sub(r"[^a-z0-9\s%]", " ", (text or "").lower())
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _is_clean_phrase(text: str, *, for_shortcut: bool = True) -> bool:
    """Rejects Whisper gibberish, repetition loops, filler words, and long background rambling."""
    key = _norm_phrase(text)
    if len(key) < 4 or len(key) > (85 if for_shortcut else 140):
        return False
    if key in _FILLER_OR_NOISE:
        return False

    words = key.split()
    if len(words) < (1 if for_shortcut else 2) or len(words) > (12 if for_shortcut else 24):
        return False

    if for_shortcut and key.startswith(_BLOCKED_SHORTCUT_PREFIXES):
        return False

    # Reject Whisper repetition loops: same word 3x in a row OR >50% duplicate words in >=4-word phrases
    for i in range(len(words) - 2):
        if words[i] == words[i + 1] == words[i + 2]:
            return False
    if len(words) >= 4 and len(set(words)) / len(words) < 0.5:
        return False

    # Reject consonant-mash / garbled tokens (real English words almost always have vowels)
    alpha_words = [re.sub(r"[^a-z]", "", w) for w in words]
    alpha_words = [w for w in alpha_words if len(w) >= 3]
    if not alpha_words:
        return False
    bad_words = sum(1 for w in alpha_words if not re.search(r"[aeiouy]", w) or re.search(r"(.)\1{3,}", w))
    if bad_words / len(alpha_words) > 0.34:
        return False

    return True


class LearningMemory:
    """
    Zero-GPU, <1ms local feedback & habit learning memory:
    1. Shortcut learning: phrases that succeed 2+ times (or via explicit correction)
       are promoted to instant <1ms routes, skipping the LLM.
    2. Correction learning: "No, I meant <X>" links the previous misunderstood phrase
       to the corrected tool call so it works on the first try next time.
    3. Preference memory: remembers explicit user preferences ("remember that...",
       "always use Spotify...") and soft usage habits (favorite media app, typical volume)
       and injects the top relevant memories into the LLM prompt.
    """

    def __init__(self, path: Path = MEMORY_PATH) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._save_timer: Optional[threading.Timer] = None
        self._dirty = False

        # phrase -> {"tool_name": str, "tool_args": dict, "count": int, "corrected": bool, "ts": float}
        self.shortcuts: Dict[str, Dict[str, Any]] = {}
        # list of concise preference strings
        self.preferences: List[str] = []
        # soft usage stats (e.g. {"spotify_uses": 12, "youtube_uses": 5, "recent_volumes": [25, 30]})
        self.stats: Dict[str, Any] = {}

        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                sc = data.get("shortcuts", {})
                if isinstance(sc, dict):
                    self.shortcuts = {
                        str(k): v
                        for k, v in sc.items()
                        if isinstance(v, dict) and v.get("tool_name") in SAFE_SHORTCUT_TOOLS
                    }
                prefs = data.get("preferences", [])
                if isinstance(prefs, list):
                    self.preferences = [str(p).strip() for p in prefs if str(p).strip()][:MAX_PREFERENCES]
                st = data.get("stats", {})
                if isinstance(st, dict):
                    self.stats = st
        except Exception:
            pass

    def save(self) -> None:
        now = time.time()
        with self._lock:
            self._dirty = False
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
            # Auto-prune stale unpromoted candidates (prevents one-off mishearings from piling up)
            self.shortcuts = {
                k: v
                for k, v in self.shortcuts.items()
                if v.get("corrected")
                or int(v.get("count", 0)) >= PROMOTE_MIN_COUNT
                or (now - float(v.get("ts", now))) < STALE_CANDIDATE_SEC
            }
            # Keep most recently used / highest-count shortcuts
            if len(self.shortcuts) > MAX_SHORTCUTS:
                ranked = sorted(
                    self.shortcuts.items(),
                    key=lambda kv: (bool(kv[1].get("corrected")), int(kv[1].get("count", 0)), float(kv[1].get("ts", 0.0))),
                    reverse=True,
                )
                self.shortcuts = dict(ranked[:MAX_SHORTCUTS])
            payload = {
                "shortcuts": self.shortcuts,
                "preferences": self.preferences[:MAX_PREFERENCES],
                "stats": self.stats,
            }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:
            print(f"[E.D.I.T.H.] Could not save learning memory: {exc}", flush=True)

    def _schedule_save(self) -> None:
        with self._lock:
            self._dirty = True
            if self._save_timer is None:
                self._save_timer = threading.Timer(SAVE_DEBOUNCE_SEC, self.save)
                self._save_timer.daemon = True
                self._save_timer.start()

    def flush(self) -> None:
        if self._dirty:
            self.save()

    # ── 1. Shortcut & Correction Lookup (<1ms) ─────────────────────────────

    def lookup_shortcut(self, user_text: str) -> Optional[Dict[str, Any]]:
        """Returns a learned tool_call if this phrase was previously corrected or
        succeeded PROMOTE_MIN_COUNT+ times. Exact match first, then high-confidence fuzzy match."""
        key = _norm_phrase(user_text)
        if len(key) < 4:
            return None

        with self._lock:
            entry = self.shortcuts.get(key)
            if entry and (entry.get("corrected") or int(entry.get("count", 0)) >= PROMOTE_MIN_COUNT):
                entry["ts"] = time.time()
                return {
                    "type": "tool_call",
                    "tool_name": entry["tool_name"],
                    "tool_args": dict(entry.get("tool_args", {})),
                    "_learned": True,
                }

            # High-confidence fuzzy match against promoted shortcuts (only for phrases >= 8 chars)
            if len(key) >= 8 and self.shortcuts:
                best_ratio = 0.0
                best_entry = None
                for k, v in self.shortcuts.items():
                    if not (v.get("corrected") or int(v.get("count", 0)) >= PROMOTE_MIN_COUNT):
                        continue
                    if abs(len(k) - len(key)) > max(4, int(len(key) * 0.2)):
                        continue
                    r = difflib.SequenceMatcher(None, key, k).ratio()
                    if r > best_ratio:
                        best_ratio = r
                        best_entry = v
                if best_entry is not None and best_ratio >= 0.88:
                    best_entry["ts"] = time.time()
                    return {
                        "type": "tool_call",
                        "tool_name": best_entry["tool_name"],
                        "tool_args": dict(best_entry.get("tool_args", {})),
                        "_learned": True,
                    }
        return None

    # ── 2. Record Outcomes & Corrections ───────────────────────────────────

    def record_success(
        self,
        phrase: str,
        tool_name: str,
        tool_args: Dict[str, Any],
        from_correction: bool = False,
    ) -> None:
        """Records a successful tool execution; promotes to shortcut after PROMOTE_MIN_COUNT uses
        or immediately if learned from an explicit user correction (gibberish is rejected)."""
        if tool_name not in SAFE_SHORTCUT_TOOLS:
            return
        if not _is_clean_phrase(phrase, for_shortcut=True):
            return
        key = _norm_phrase(phrase)

        with self._lock:
            existing = self.shortcuts.get(key)
            if existing and existing.get("tool_name") == tool_name and existing.get("tool_args") == tool_args:
                existing["count"] = int(existing.get("count", 1)) + 1
                existing["ts"] = time.time()
                if from_correction:
                    existing["corrected"] = True
            else:
                self.shortcuts[key] = {
                    "tool_name": tool_name,
                    "tool_args": dict(tool_args),
                    "count": PROMOTE_MIN_COUNT if from_correction else 1,
                    "corrected": bool(from_correction),
                    "ts": time.time(),
                }

            # Track lightweight usage habits
            if tool_name == "spotify_control":
                self.stats["spotify_uses"] = int(self.stats.get("spotify_uses", 0)) + 1
            elif tool_name == "youtube_control":
                self.stats["youtube_uses"] = int(self.stats.get("youtube_uses", 0)) + 1
            elif tool_name == "system_control" and tool_args.get("action") == "volume_set":
                val = tool_args.get("value")
                if isinstance(val, int) and 0 <= val <= 100:
                    vols = list(self.stats.get("recent_volumes", []))[-9:]
                    vols.append(val)
                    self.stats["recent_volumes"] = vols

        if from_correction:
            self.save()
        else:
            self._schedule_save()

    # ── 3. Explicit Preference Memory ──────────────────────────────────────

    def add_preference(self, pref: str) -> Tuple[bool, str]:
        cleaned = re.sub(r"\s+", " ", (pref or "").strip(" .!?"))
        if not _is_clean_phrase(cleaned, for_shortcut=False):
            return False, "Didn't catch that clearly enough to save — try saying it again."
        low = cleaned.lower()
        with self._lock:
            for existing in self.preferences:
                if existing.lower() == low:
                    return True, f"Already got that saved: {cleaned}."
            self.preferences.insert(0, cleaned)
            self.preferences = self.preferences[:MAX_PREFERENCES]
        self.save()
        return True, f"Got it, I'll remember: {cleaned}."

    def forget_preference(self, target: str) -> Tuple[bool, str]:
        low = _norm_phrase(target)
        if low in ("everything", "all", "everything you learned", "all memories", "all preferences", "my preferences"):
            with self._lock:
                self.preferences.clear()
                self.shortcuts.clear()
                self.stats.clear()
            self.save()
            return True, "Cleared all my learned shortcuts and preferences!"

        if not low:
            return False, "What should I forget?"

        with self._lock:
            before_p = len(self.preferences)
            self.preferences = [p for p in self.preferences if low not in _norm_phrase(p)]
            removed_p = before_p - len(self.preferences)

            before_s = len(self.shortcuts)
            self.shortcuts = {k: v for k, v in self.shortcuts.items() if low not in k}
            removed_s = before_s - len(self.shortcuts)

        if removed_p or removed_s:
            self.save()
            return True, f"Forgot {removed_p + removed_s} saved item(s) matching '{target}'."
        return False, f"I didn't have anything saved matching '{target}'."

    def list_summary(self) -> str:
        with self._lock:
            prefs = list(self.preferences[:5])
            sc_count = sum(1 for v in self.shortcuts.values() if v.get("corrected") or int(v.get("count", 0)) >= PROMOTE_MIN_COUNT)
        parts = []
        if prefs:
            parts.append("Preferences: " + "; ".join(prefs))
        if sc_count:
            parts.append(f"{sc_count} learned voice shortcut(s)")
        if not parts:
            return "I haven't saved any personal preferences or shortcuts yet — just say 'remember that...' anytime!"
        return "Here's what I remember: " + ". ".join(parts) + "."

    # ── 4. Compact LLM Prompt Context ──────────────────────────────────────

    def format_for_llm(self, user_text: str) -> str:
        """Returns a compact 1-line summary of preferences, usage habits, and top
        relevant past examples for injection into qwen2.5:3b's context."""
        chunks: List[str] = []
        with self._lock:
            if self.preferences:
                chunks.append("User preferences: " + "; ".join(self.preferences[:6]))

            # Soft habit summary
            sp = int(self.stats.get("spotify_uses", 0))
            yt = int(self.stats.get("youtube_uses", 0))
            if sp >= 3 and sp > yt * 1.5:
                chunks.append("Habit: prefers Spotify for music")
            elif yt >= 3 and yt > sp * 1.5:
                chunks.append("Habit: prefers YouTube for media")
            vols = self.stats.get("recent_volumes", [])
            if len(vols) >= 3:
                avg_v = int(round(sum(vols) / len(vols)))
                chunks.append(f"Typical volume: ~{avg_v}%")

            # Top 2 similar past corrections/shortcuts as few-shot hints
            key = _norm_phrase(user_text)
            if len(key) >= 4 and self.shortcuts:
                scored: List[Tuple[float, str, Dict[str, Any]]] = []
                key_words = set(key.split())
                for k, v in self.shortcuts.items():
                    if not (v.get("corrected") or int(v.get("count", 0)) >= PROMOTE_MIN_COUNT):
                        continue
                    overlap = len(key_words & set(k.split()))
                    if overlap == 0:
                        continue
                    score = overlap / max(1, len(key_words)) + (0.2 if v.get("corrected") else 0.0)
                    scored.append((score, k, v))
                scored.sort(key=lambda x: x[0], reverse=True)
                if scored:
                    ex = [
                        f"'{k}'->{v['tool_name']}({json.dumps(v.get('tool_args', {}), separators=(',', ':'))})"
                        for _, k, v in scored[:2]
                    ]
                    chunks.append("Learned examples: " + ", ".join(ex))

        return " | ".join(chunks)
