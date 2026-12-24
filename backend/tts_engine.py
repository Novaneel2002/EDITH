import queue
import threading
import urllib.request
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import sounddevice as sd

from config import TTS_VOICE_DIR, TTS_VOICE_NAME


def _voice_url_base(voice_name: str) -> str:
    """en_GB-alan-medium -> https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium"""
    locale, speaker, quality = voice_name.split("-", 2)
    family = locale.split("_", 1)[0]
    return f"https://huggingface.co/rhasspy/piper-voices/resolve/main/{family}/{locale}/{speaker}/{quality}"


class TTSEngine:
    """
    100% offline local neural TTS using Piper TTS (default: en_US-amy-medium, set EDITH_TTS_VOICE to change).
    Downloads the voice ONNX model once from HuggingFace, then runs completely offline on CPU.
    """

    def __init__(
        self,
        on_speaking: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.on_speaking = on_speaking
        self.enabled = True
        self._voice = None
        self._ready = False
        self._queue: queue.Queue[Optional[str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def ready(self) -> bool:
        return self._ready

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker, name="jarvis-tts", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(None)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        if not self.enabled:
            self.cancel()

    def cancel(self) -> None:
        """Drops queued speech and stops any currently playing audio."""
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        try:
            sd.stop()
        except Exception:
            pass

    def speak(self, text: str) -> None:
        if not self.enabled or not text:
            return
        cleaned = text.strip().replace("...", ".")
        if not cleaned:
            return
        # Keep only the latest spoken line if a queue builds up
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put(cleaned)

    def _ensure_voice_files(self) -> tuple[Path, Path]:
        voice_dir = Path(TTS_VOICE_DIR)
        voice_dir.mkdir(parents=True, exist_ok=True)
        onnx_path = voice_dir / f"{TTS_VOICE_NAME}.onnx"
        json_path = voice_dir / f"{TTS_VOICE_NAME}.onnx.json"

        for fname, dst in (
            (f"{TTS_VOICE_NAME}.onnx", onnx_path),
            (f"{TTS_VOICE_NAME}.onnx.json", json_path),
        ):
            if not dst.exists() or dst.stat().st_size < 100:
                url = f"{_voice_url_base(TTS_VOICE_NAME)}/{fname}"
                tmp = dst.with_suffix(dst.suffix + ".part")
                urllib.request.urlretrieve(url, tmp)
                tmp.replace(dst)
        return onnx_path, json_path

    def _load_voice(self) -> bool:
        try:
            try:
                from piper_tts import PiperVoice
            except ImportError:
                from piper import PiperVoice

            onnx_path, json_path = self._ensure_voice_files()
            self._voice = PiperVoice.load(str(onnx_path), config_path=str(json_path))
            self._ready = True
            print(f"[JARVIS] Offline Piper TTS ready ({TTS_VOICE_NAME}).", flush=True)
            return True
        except Exception as exc:
            print(f"[JARVIS] Piper TTS unavailable: {exc}", flush=True)
            self._ready = False
            return False

    def _synthesize_to_pcm(self, text: str) -> tuple[np.ndarray, int]:
        """Synthesizes text to float32 mono audio + sample rate (supports both Piper API versions)."""
        sample_rate = getattr(getattr(self._voice, "config", None), "sample_rate", 22050)

        # Piper >= 1.3 returns AudioChunk objects from .synthesize()
        chunks = []
        for item in self._voice.synthesize(text):
            if hasattr(item, "audio_int16_bytes"):
                arr = np.frombuffer(item.audio_int16_bytes, dtype=np.int16)
                sample_rate = getattr(item, "sample_rate", sample_rate)
            elif hasattr(item, "audio_float_array"):
                arr = (np.clip(item.audio_float_array, -1.0, 1.0) * 32767).astype(np.int16)
                sample_rate = getattr(item, "sample_rate", sample_rate)
            elif isinstance(item, (bytes, bytearray)):
                arr = np.frombuffer(item, dtype=np.int16)
            else:
                continue
            if arr.size:
                chunks.append(arr)

        if not chunks:
            return np.zeros(0, dtype=np.float32), sample_rate

        pcm = np.concatenate(chunks).astype(np.float32) / 32768.0
        return pcm, int(sample_rate)

    def _worker(self) -> None:
        self._load_voice()

        while not self._stop_event.is_set():
            try:
                text = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if text is None or self._stop_event.is_set():
                break
            if not self.enabled:
                continue
            if not self._ready and not self._load_voice():
                continue

            try:
                if self.on_speaking:
                    self.on_speaking(True)
                pcm, sr = self._synthesize_to_pcm(text)
                if pcm.size > 0:
                    sd.play(pcm, samplerate=sr, blocking=True)
            except Exception as exc:
                print(f"[JARVIS] TTS playback error: {exc}", flush=True)
            finally:
                if self.on_speaking:
                    self.on_speaking(False)
