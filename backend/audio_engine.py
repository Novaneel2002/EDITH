import asyncio
from collections import deque
import os
from pathlib import Path
import queue
import re
import site
import sys
import threading
import time
from typing import Callable, Optional

import numpy as np
import sounddevice as sd

from config import (
    CHANNELS,
    CHUNK_SAMPLES,
    MAX_RECORD_SEC,
    MIN_SPEECH_SEC,
    SAMPLE_RATE,
    SILENCE_DURATION_SEC,
    SILENCE_RMS_THRESHOLD,
    WHISPER_CACHE_DIR,
    WHISPER_COMPUTE_TYPE,
    WHISPER_DEVICE,
    WHISPER_MODEL,
)
from voice_profile import VoiceProfile

# Common Whisper hallucinations emitted on fan hum, clicks, or faint background noise
_NOISE_HALLUCINATIONS = {
    "thank you", "thank you.", "thanks", "thanks.", "thanks for watching",
    "thanks for watching.", "thank you for watching", "thank you for watching.",
    "you", "you.", "bye", "bye.", "bye-bye", "bye-bye.", "okay", "ok",
    "hmm", "uh", "um", "ah", "oh", "subtitles by", "amara.org",
}


_CUDA_DLL_HANDLES: list = []


def _register_cuda_dlls() -> None:
    """Adds pip-installed nvidia-cublas-cu12 / nvidia-cudnn-cu12 bin dirs so ctranslate2 finds CUDA DLLs."""
    if os.name != "nt":
        return
    roots = [Path(p) for p in site.getsitepackages()]
    venv_sp = Path(sys.prefix) / "Lib" / "site-packages"
    if venv_sp not in roots:
        roots.append(venv_sp)
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    added = []
    for sp in roots:
        for sub in ("nvidia/cublas/bin", "nvidia/cudnn/bin"):
            bin_dir = sp / sub
            if bin_dir.is_dir():
                s = str(bin_dir)
                if hasattr(os, "add_dll_directory"):
                    try:
                        _CUDA_DLL_HANDLES.append(os.add_dll_directory(s))
                    except OSError:
                        pass
                if s not in path_entries:
                    added.append(s)
    if added:
        os.environ["PATH"] = os.pathsep.join(added) + os.pathsep + os.environ.get("PATH", "")


class AudioEngine:
    """
    100% local adaptive voice pipeline:
    - Keeps microphone stream CLOSED when muted (mic_enabled = False).
    - Uses faster-whisper with personalized initial_prompt + VoiceProfile
      (acoustic voiceprint templates + learned phonetic aliases + adaptive RMS).
    - Continuously learns from every transcript-confirmed 'Hey Edith' wake utterance.
    - Supports guided 3-sample voice training for instant calibration.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_state: Callable[[str, dict], None],
        on_level: Callable[[float], None],
        on_transcript: Callable[[str], None],
    ) -> None:
        self.loop = loop
        self.on_state = on_state
        self.on_level = on_level
        self.on_transcript = on_transcript
        self.profile = VoiceProfile()

        self._mic_enabled = True
        self._active_session = False  # True during 2-min active conversation (no wake word needed)
        self._busy_reasons: set[str] = set()
        self._busy_lock = threading.Lock()
        self._busy_cleared_at: float = 0.0
        self._manual_trigger = threading.Event()
        self._train_trigger = threading.Event()
        self._cancel_listen = threading.Event()
        self._stop_event = threading.Event()

        self._whisper_model = None
        self._on_cuda = False
        self._models_ready = False
        self._worker_thread: Optional[threading.Thread] = None
        self._wake_cooldown_until: float = 0.0

    @property
    def mic_enabled(self) -> bool:
        return self._mic_enabled

    @property
    def models_ready(self) -> bool:
        return self._models_ready

    def load_models(self) -> None:
        """Loads faster-whisper locally (prefers GPU with automatic CPU int8 fallback)."""
        self._emit_state("initializing", {"detail": f"Loading Whisper STT ({WHISPER_MODEL})..."})
        _register_cuda_dlls()
        from faster_whisper import WhisperModel

        device = WHISPER_DEVICE
        compute_type = WHISPER_COMPUTE_TYPE
        os.makedirs(WHISPER_CACHE_DIR, exist_ok=True)
        if device in ("auto", "cuda"):
            try:
                model = WhisperModel(WHISPER_MODEL, device="cuda", compute_type=compute_type, download_root=WHISPER_CACHE_DIR)
                # Verify CUDA runtime DLLs (cuBLAS/cuDNN) work with a tiny dummy pass
                list(model.transcribe(np.zeros(SAMPLE_RATE // 4, dtype=np.float32), language="en", beam_size=1)[0])
                self._whisper_model = model
                self._on_cuda = True
                self._models_ready = True
                print(f"[E.D.I.T.H.] Whisper STT ready: {WHISPER_MODEL} on CUDA ({compute_type}).", flush=True)
                return
            except Exception as exc:
                print(f"[E.D.I.T.H.] Whisper CUDA unavailable ({exc}), falling back to CPU int8.", flush=True)

        self._whisper_model = WhisperModel(
            WHISPER_MODEL,
            device="cpu",
            compute_type="int8",
            download_root=WHISPER_CACHE_DIR,
        )
        self._models_ready = True
        print(f"[E.D.I.T.H.] Whisper STT ready: {WHISPER_MODEL} on CPU (int8).", flush=True)

    def start(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._run_loop, name="edith-audio", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._cancel_listen.set()
        self.profile.flush()

    def set_active_session(self, active: bool) -> None:
        """Toggles continuous active listening (no wake word required during the 2-min session)."""
        self._active_session = bool(active)

    def set_mic_enabled(self, enabled: bool) -> None:
        self._mic_enabled = bool(enabled)
        if not self._mic_enabled:
            self._cancel_listen.set()
            self._manual_trigger.clear()
            self._train_trigger.clear()
            self._emit_state("muted", {"detail": "Microphone off"})
        else:
            if self._models_ready:
                self._emit_state("idle", {"detail": "Say 'Hey Edith'"})

    @property
    def _busy(self) -> bool:
        return bool(self._busy_reasons)

    def set_busy(self, busy: bool, reason: str = "command") -> None:
        """Tracks busy reasons separately so finishing a command doesn't re-open the mic
        while TTS is still speaking (which made E.D.I.T.H. hear / transcribe herself)."""
        with self._busy_lock:
            was_busy = bool(self._busy_reasons)
            if busy:
                self._busy_reasons.add(reason)
            else:
                self._busy_reasons.discard(reason)
            if was_busy and not self._busy_reasons:
                # Brief cooldown after TTS/command ends so speaker echo doesn't trigger wake
                self._busy_cleared_at = time.monotonic() + (0.35 if reason == "tts" else 0.1)

    def trigger_listen(self) -> None:
        """Manually triggers command listening (e.g. clicking the HUD orb)."""
        if not self._models_ready:
            return
        if not self._mic_enabled:
            self._mic_enabled = True
        self._cancel_listen.clear()
        self._manual_trigger.set()

    def start_training(self) -> None:
        """Starts guided 3-sample 'Hey Edith' voice training."""
        if not self._models_ready:
            return
        if not self._mic_enabled:
            self._mic_enabled = True
        self._cancel_listen.clear()
        self._train_trigger.set()

    def cancel_listen(self) -> None:
        self._cancel_listen.set()

    def _emit_state(self, state: str, extra: Optional[dict] = None) -> None:
        payload = extra or {}
        self.loop.call_soon_threadsafe(self.on_state, state, payload)

    def _emit_level(self, level: float) -> None:
        self.loop.call_soon_threadsafe(self.on_level, level)

    def _emit_transcript(self, text: str) -> None:
        # Mark busy synchronously before handing off to the asyncio loop so the audio
        # thread doesn't race ahead and capture the next chunks as a wake candidate.
        self.set_busy(True, "command")
        self.loop.call_soon_threadsafe(self.on_transcript, text)

    @staticmethod
    def _normalize_audio(audio_np: np.ndarray) -> np.ndarray:
        """Gently boosts quiet speech so Whisper hears soft/distant voices clearly without amplifying silence."""
        if audio_np.size == 0:
            return audio_np
        peak = float(np.max(np.abs(audio_np)))
        if 0.015 <= peak < 0.35:
            gain = min(5.0, 0.55 / peak)
            return np.clip(audio_np * gain, -1.0, 1.0).astype(np.float32)
        return audio_np

    @staticmethod
    def _clean_repetition(text: str) -> str:
        """Collapses Whisper hallucination loops like 'Open Instagram, Open Instagram' or 'Play Spotify., ...'"""
        # Strip trailing repeated punctuation like ',,,' first so echo matching sees clean phrases
        cleaned = re.sub(r"[,.\s]{2,}$", "", text.strip()).strip(" ,")
        # Collapse exact whole-utterance 2x+ echo (e.g. 'Open Instagram, Open Instagram', 'Stop,,, Stop')
        cleaned = re.sub(r"^\s*(.{3,50}?)(?:[,.\s]+\1)+\s*$", r"\1", cleaned, flags=re.IGNORECASE)
        # Collapse any phrase repeated 3+ times consecutively inside a longer transcript
        cleaned = re.sub(r"(\b.{3,40}?)(?:[,.\s]+\1){2,}", r"\1", cleaned, flags=re.IGNORECASE)
        return cleaned.strip(" ,")

    def _transcribe_audio(
        self,
        audio_np: np.ndarray,
        use_prompt: bool = True,
        beam_size: int = 1,
        strict_vad: bool = False,
        fast_wake: bool = False,
    ) -> str:
        norm = self._normalize_audio(audio_np)
        segments, _ = self._whisper_model.transcribe(
            norm,
            language="en",
            beam_size=1 if fast_wake else beam_size,
            best_of=1,
            # Greedy single-pass decode with without_timestamps=True is ~2-3x faster on GPU/CPU.
            temperature=0.0,
            compression_ratio_threshold=2.2,
            repetition_penalty=1.15,
            no_repeat_ngram_size=3,
            without_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 250},
            condition_on_previous_text=False,
            initial_prompt=(
                "Hey Edith." if fast_wake else (self.profile.build_whisper_prompt() if use_prompt else None)
            ),
            hotwords=self.profile.build_whisper_hotwords() if (use_prompt and not fast_wake) else None,
        )
        parts = []
        max_no_speech = 0.0
        for seg in segments:
            nsp = float(getattr(seg, "no_speech_prob", 0.0))
            alp = float(getattr(seg, "avg_logprob", 0.0))
            cr = float(getattr(seg, "compression_ratio", 0.0))
            # Drop segments Whisper itself thinks are silence/noise
            if nsp > 0.6 and alp < -0.8:
                continue
            if cr > 2.4:
                continue
            max_no_speech = max(max_no_speech, nsp)
            parts.append(seg.text.strip())
        text = self._clean_repetition(" ".join(parts).strip())
        low = text.lower().strip()
        if not low or low.startswith("voice commands for windows"):
            return ""  # prompt echo hallucination
        if low in _NOISE_HALLUCINATIONS and max_no_speech > 0.35:
            return ""
        return text

    # Wake detection buffers: allow up to ~6.8s for long one-breath commands before forcing a check,
    # with a small overlap so a wake phrase spoken mid-stream is never lost.
    _WAKE_MAX_FRAMES = 85        # ~6.8s at 80ms/chunk
    _WAKE_OVERLAP_FRAMES = 8     # ~0.64s overlap across continuous chunks
    _WAKE_QUICK_CHECK_SEC = 1.8  # long bursts: only transcribe the opening to look for the wake word

    def _process_wake_candidate(self, captured: list, audio_q: "queue.Queue[np.ndarray]") -> None:
        if len(captured) < 4:
            return
        audio_np = np.concatenate(captured).astype(np.float32) / 32768.0

        # Active session mode: user is already in a 2-minute conversation -> no wake word needed!
        if self._active_session:
            try:
                text = self._transcribe_audio(
                    audio_np,
                    beam_size=1,
                    strict_vad=True,
                )
            except Exception:
                return
            if not text or len(text.strip()) < 2:
                return
            # If the user still said "Hey Edith ..." out of habit, strip the wake prefix cleanly
            try:
                matched, remainder, _ = self.profile.match_wake_word(audio_np, text)
                if matched:
                    if len(remainder) >= 2:
                        self._emit_transcript(remainder)
                    else:
                        self._capture_and_transcribe(audio_q, flush=False)
                    return
            except Exception:
                pass
            print(f"[E.D.I.T.H.] Active session heard: '{text}'", flush=True)
            self._emit_transcript(text)
            return

        # Standby throttle: if continuous background video/TV just failed wake check, wait briefly
        if time.monotonic() < self._wake_cooldown_until:
            return

        long_burst = audio_np.size > int(SAMPLE_RATE * (self._WAKE_QUICK_CHECK_SEC + 0.6))

        # GPU/CPU saver: fast greedy 1-beam decode on just the opening 1.8s for wake detection
        probe = audio_np[: int(SAMPLE_RATE * self._WAKE_QUICK_CHECK_SEC)] if long_burst else audio_np
        try:
            text = self._transcribe_audio(probe, fast_wake=True)
        except Exception:
            text = ""

        try:
            matched, remainder, reason = self.profile.match_wake_word(probe, text)
        except Exception as exc:
            print(f"[E.D.I.T.H.] Wake match error: {exc}", flush=True)
            return
        if not matched:
            if long_burst:
                # Continuous background speech (e.g. YouTube/TV) — brief backoff to save GPU
                self._wake_cooldown_until = time.monotonic() + 0.8
            return

        if long_burst:
            # Wake word found at the start of a long utterance -> transcribe all of it with high accuracy
            try:
                full_text = self._transcribe_audio(audio_np, beam_size=2)
                _, full_remainder, _ = self.profile.match_wake_word(probe, full_text)
                if full_remainder:
                    text, remainder = full_text, full_remainder
            except Exception:
                pass

        print(f"[E.D.I.T.H.] Wake matched ({reason}): '{text}'", flush=True)
        # Learn only from transcript-confirmed wakes. Learning from voiceprint-only
        # matches would self-reinforce false positives.
        if not reason.startswith("voiceprint"):
            if not remainder or len(remainder) <= 2:
                self.profile.learn_wake_sample(audio_np, text)
            else:
                # Extract first ~1.2s for the wake-word portion
                self.profile.learn_wake_sample(audio_np[: int(SAMPLE_RATE * 1.2)], text)

        if len(remainder) >= 2:
            # User said "Hey Edith open Spotify" in one breath!
            self._emit_transcript(remainder)
        else:
            # User said "Hey Edith" -> listen for command. Don't flush the queue:
            # the user often starts speaking while Whisper runs.
            self._capture_and_transcribe(audio_q, flush=False)

    def _run_loop(self) -> None:
        try:
            self.load_models()
        except Exception as exc:
            self._emit_state("error", {"detail": f"Audio model load failed: {exc}"})
            return

        if self._mic_enabled:
            self._emit_state("idle", {"detail": "Say 'Hey Edith'"})
        else:
            self._emit_state("muted", {"detail": "Microphone off"})

        while not self._stop_event.is_set():
            # When muted, keep mic stream completely CLOSED
            if not self._mic_enabled:
                time.sleep(0.15)
                continue

            audio_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=50)

            def audio_callback(indata, frames, time_info, status):
                if not self._mic_enabled or self._stop_event.is_set():
                    return
                try:
                    audio_q.put_nowait(indata[:, 0].copy())
                except queue.Full:
                    pass

            try:
                with sd.InputStream(
                    samplerate=SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="int16",
                    blocksize=CHUNK_SAMPLES,
                    callback=audio_callback,
                ):
                    wake_frames: list[np.ndarray] = []
                    pre_roll: deque[np.ndarray] = deque(maxlen=3)  # ~240ms pre-roll so first syllable isn't clipped
                    wake_speaking = False
                    wake_speech_chunks = 0
                    wake_silence_chunks = 0
                    ambient_rms = self.profile.get_rms_threshold() * 0.6
                    was_busy = False

                    while self._mic_enabled and not self._stop_event.is_set():
                        # Guided 3-sample voice training
                        if self._train_trigger.is_set() and not self._busy:
                            self._train_trigger.clear()
                            wake_frames.clear()
                            wake_speaking = False
                            wake_speech_chunks = 0
                            self._run_voice_training(audio_q, total_samples=3)
                            continue

                        # Manual push-to-talk from HUD orb (always works, even if busy)
                        if self._manual_trigger.is_set():
                            self._manual_trigger.clear()
                            wake_frames.clear()
                            wake_speaking = False
                            wake_speech_chunks = 0
                            self._capture_and_transcribe(audio_q)
                            continue

                        try:
                            chunk = audio_q.get(timeout=0.15)
                        except queue.Empty:
                            continue

                        if self._busy or time.monotonic() < self._busy_cleared_at:
                            was_busy = True
                            wake_frames.clear()
                            pre_roll.clear()
                            wake_speaking = False
                            wake_speech_chunks = 0
                            wake_silence_chunks = 0
                            continue

                        if was_busy:
                            # Drain any stale chunks queued while E.D.I.T.H. was speaking
                            was_busy = False
                            while not audio_q.empty():
                                try:
                                    audio_q.get_nowait()
                                except queue.Empty:
                                    break
                            continue

                        f32 = chunk.astype(np.float32) / 32768.0
                        rms = float(np.sqrt(np.mean(f32 * f32)) + 1e-8)
                        base_thresh = self.profile.get_rms_threshold()
                        # Exact sensitivity from commit a8fe9cb: start threshold vs lower hysteresis
                        # "keep speaking" threshold so softer syllables mid-sentence never cut off.
                        start_thresh = max(base_thresh, min(0.05, ambient_rms * 1.75))
                        active_thresh = start_thresh * 0.65 if wake_speaking else start_thresh

                        if rms >= active_thresh:
                            if not wake_speaking and pre_roll:
                                wake_frames.extend(pre_roll)
                                pre_roll.clear()
                            wake_speaking = True
                            wake_speech_chunks += 1
                            wake_silence_chunks = 0
                            wake_frames.append(chunk)
                            if self._active_session:
                                self._emit_level(min(1.0, rms / 0.12))
                            max_frames = 160 if self._active_session else self._WAKE_MAX_FRAMES  # ~12.8s in active chat
                            if len(wake_frames) >= max_frames:
                                captured = list(wake_frames)
                                speech_cnt = wake_speech_chunks
                                wake_frames = wake_frames[-self._WAKE_OVERLAP_FRAMES :]
                                wake_speaking = False
                                wake_speech_chunks = 0
                                self._emit_level(0.0)
                                if speech_cnt >= 2:
                                    self._process_wake_candidate(captured, audio_q)
                        else:
                            if not wake_speaking:
                                # Only adapt room noise floor while NOT speaking (never climb during user's sentence!)
                                ambient_rms = 0.95 * ambient_rms + 0.05 * rms
                                pre_roll.append(chunk)
                            else:
                                wake_frames.append(chunk)
                                wake_silence_chunks += 1
                                # Snappy silence cutoff: ~0.88s in active chat (0.56s in standby)
                                needed_silence = 11 if self._active_session else 7
                                if wake_silence_chunks >= needed_silence:
                                    captured = list(wake_frames)
                                    speech_cnt = wake_speech_chunks
                                    wake_frames.clear()
                                    wake_speaking = False
                                    wake_speech_chunks = 0
                                    wake_silence_chunks = 0
                                    self._emit_level(0.0)
                                    # Require at least ~160ms (2 chunks) of real above-threshold audio
                                    # so single clicks/taps never hit Whisper.
                                    if speech_cnt >= 2:
                                        self._process_wake_candidate(captured, audio_q)
            except Exception as exc:
                self._emit_state("error", {"detail": f"Microphone error: {exc}"})
                time.sleep(2.0)

    def _run_voice_training(self, audio_q: "queue.Queue[np.ndarray]", total_samples: int = 3) -> None:
        """Guides the user through 3 natural 'Hey Edith' samples to calibrate their voiceprint."""
        learned = 0
        for idx in range(1, total_samples + 1):
            if not self._mic_enabled or self._stop_event.is_set() or self._cancel_listen.is_set():
                break

            self._emit_state(
                "listening",
                {
                    "action_label": f"Voice Calibration ({idx}/{total_samples})",
                    "detail": "Say 'Hey Edith' naturally...",
                },
            )

            audio_np = self._record_utterance(audio_q, max_sec=4.5, silence_sec=0.8)
            if audio_np is None or audio_np.size < int(SAMPLE_RATE * 0.25):
                self._emit_state(
                    "error",
                    {
                        "action_label": f"Sample {idx}/{total_samples} missed",
                        "detail": "Didn't hear speech — try again.",
                    },
                )
                time.sleep(1.2)
                continue

            try:
                transcript = self._transcribe_audio(audio_np)
            except Exception:
                transcript = ""

            if self.profile.learn_wake_sample(audio_np, transcript, from_explicit_training=True):
                learned += 1
                self._emit_state(
                    "done",
                    {
                        "action_label": f"Learned Sample {idx}/{total_samples}",
                        "detail": f"Heard: '{transcript or 'voiceprint'}' — saved!",
                    },
                )
                time.sleep(0.9)

        if learned > 0:
            self._emit_state(
                "done",
                {
                    "action_label": "Voice Profile Calibrated",
                    "detail": f"Learned {learned} new sample(s). Total: {self.profile.samples_learned}.",
                },
            )
            time.sleep(2.2)

        if self._mic_enabled:
            self._emit_state("idle", {"detail": "Say 'Hey Edith'"})

    def _record_utterance(
        self,
        audio_q: "queue.Queue[np.ndarray]",
        max_sec: float = MAX_RECORD_SEC,
        silence_sec: float = SILENCE_DURATION_SEC,
        flush: bool = True,
    ) -> Optional[np.ndarray]:
        while flush and not audio_q.empty():
            try:
                audio_q.get_nowait()
            except queue.Empty:
                break

        frames: list[np.ndarray] = []
        chunk_dur = CHUNK_SAMPLES / SAMPLE_RATE
        started_at = time.time()
        speech_detected = False
        speech_sec = 0.0
        cur_silence = 0.0
        noise_samples: list[float] = []
        last_level_ts = 0.0

        while self._mic_enabled and not self._stop_event.is_set() and not self._cancel_listen.is_set():
            elapsed = time.time() - started_at
            if elapsed >= max_sec:
                break

            try:
                chunk = audio_q.get(timeout=0.15)
            except queue.Empty:
                continue

            frames.append(chunk)
            f32 = chunk.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(f32 * f32)) + 1e-8)

            if len(noise_samples) < 4:
                noise_samples.append(rms)
            noise_floor = min(noise_samples) if noise_samples else 0.005
            base_thresh = min(SILENCE_RMS_THRESHOLD, self.profile.get_rms_threshold())
            # Once you've started talking, be slightly more forgiving of softer syllables mid-sentence
            mult = 1.75 if speech_detected else 2.1
            threshold = max(base_thresh * (0.85 if speech_detected else 1.0), noise_floor * mult)

            now = time.time()
            if now - last_level_ts >= 0.065:
                last_level_ts = now
                level = min(1.0, rms / 0.12)
                self._emit_level(level)

            if rms >= threshold:
                speech_detected = True
                speech_sec += chunk_dur
                cur_silence = 0.0
            else:
                cur_silence += chunk_dur
                if speech_detected and speech_sec >= MIN_SPEECH_SEC and cur_silence >= silence_sec:
                    break
                if not speech_detected and elapsed >= 3.4:
                    break

        self._emit_level(0.0)
        if not speech_detected or not frames or not self._mic_enabled or self._cancel_listen.is_set():
            return None
        return np.concatenate(frames).astype(np.float32) / 32768.0

    def _capture_and_transcribe(self, audio_q: "queue.Queue[np.ndarray]", flush: bool = True) -> None:
        self._cancel_listen.clear()
        self._emit_state("listening", {"detail": "Listening..."})

        audio_np = self._record_utterance(audio_q, flush=flush)
        if audio_np is None:
            if self._mic_enabled:
                self._emit_state("idle", {"detail": "Didn't catch that."})
            return

        self._emit_state("thinking", {"detail": "Transcribing..."})
        try:
            # beam_size=1 greedy decode for fastest response latency
            text = self._transcribe_audio(audio_np, beam_size=1)
        except Exception as exc:
            self._emit_state("error", {"detail": f"Transcription error: {exc}"})
            return

        if not text:
            self._emit_state("idle", {"detail": "Didn't catch that."})
            return

        self._emit_transcript(text)
