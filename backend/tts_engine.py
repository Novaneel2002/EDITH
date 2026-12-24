import asyncio
import io
import queue
import re
import threading
import urllib.request
from pathlib import Path
from typing import Callable, Optional, Tuple

import numpy as np
import sounddevice as sd

from config import (
    TTS_EDGE_ENABLED,
    TTS_EDGE_VOICE_EN,
    TTS_EDGE_VOICE_HI,
    TTS_VOICE_DIR,
    TTS_VOICE_NAME,
)

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


def _voice_url_base(voice_name: str) -> str:
    """en_GB-alan-medium -> https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium"""
    locale, speaker, quality = voice_name.split("-", 2)
    family = locale.split("_", 1)[0]
    return f"https://huggingface.co/rhasspy/piper-voices/resolve/main/{family}/{locale}/{speaker}/{quality}"


def _decode_mp3_bytes(mp3_bytes: bytes) -> Tuple[np.ndarray, int]:
    """Decodes in-memory MP3 bytes to float32 mono PCM using PyAV (installed with faster-whisper)."""
    import av

    container = av.open(io.BytesIO(mp3_bytes), format="mp3")
    chunks = []
    sample_rate = 24000
    for frame in container.decode(audio=0):
        sample_rate = frame.sample_rate or sample_rate
        arr = frame.to_ndarray()
        if arr.ndim == 2:
            arr = arr.mean(axis=0) if arr.shape[0] <= 2 else arr.mean(axis=1)
        if np.issubdtype(arr.dtype, np.integer):
            info = np.iinfo(arr.dtype)
            arr = arr.astype(np.float32) / float(max(abs(info.min), info.max))
        else:
            arr = arr.astype(np.float32)
        chunks.append(arr)
    container.close()
    if not chunks:
        return np.zeros(0, dtype=np.float32), sample_rate
    return np.concatenate(chunks).astype(np.float32), int(sample_rate)


class TTSEngine:
    """
    Bilingual Indian English + Hindi Neural TTS:
    - Primary (when online): Edge Neural TTS (`en-IN-NeerjaExpressiveNeural` for Indian English,
      `hi-IN-SwaraNeural` automatically when Hindi Devanagari is detected).
    - Fallback (100% offline): Local Piper TTS (`en_US-lessac-high`), cached in `backend/models/voices`.
    """

    def __init__(
        self,
        on_speaking: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.on_speaking = on_speaking
        self.enabled = True
        self._voice = None
        self._ready = False
        self._edge_ok = False
        self._cancel_flag = threading.Event()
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
        self._cancel_flag.set()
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
        # Cancel any stale speech and queue only the latest line
        self._cancel_flag.clear()
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put(cleaned)

    def _ensure_voice_files(self) -> Tuple[Path, Path]:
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
        if TTS_EDGE_ENABLED:
            try:
                import edge_tts  # noqa: F401
                import av  # noqa: F401
                self._edge_ok = True
                print(
                    f"[JARVIS] Neural TTS ready: {TTS_EDGE_VOICE_EN} (EN-IN) + {TTS_EDGE_VOICE_HI} (HI-IN).",
                    flush=True,
                )
            except Exception as exc:
                self._edge_ok = False
                print(f"[JARVIS] Edge TTS unavailable ({exc}), using offline Piper only.", flush=True)

        # Always load local Piper voice as 100% offline fallback
        try:
            try:
                from piper_tts import PiperVoice
            except ImportError:
                from piper import PiperVoice

            onnx_path, json_path = self._ensure_voice_files()
            self._voice = PiperVoice.load(str(onnx_path), config_path=str(json_path))
            print(f"[JARVIS] Offline Piper TTS fallback ready ({TTS_VOICE_NAME}).", flush=True)
        except Exception as exc:
            print(f"[JARVIS] Piper TTS fallback unavailable: {exc}", flush=True)
            self._voice = None

        self._ready = bool(self._edge_ok or self._voice is not None)
        return self._ready

    def _synthesize_edge_pcm(self, text: str) -> Optional[Tuple[np.ndarray, int]]:
        if not self._edge_ok:
            return None
        voice = TTS_EDGE_VOICE_HI if _DEVANAGARI_RE.search(text) else TTS_EDGE_VOICE_EN

        async def _fetch() -> bytes:
            import edge_tts

            comm = edge_tts.Communicate(text, voice=voice, rate="+5%")
            buf = bytearray()
            async for chunk in comm.stream():
                if chunk.get("type") == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        try:
            mp3_bytes = asyncio.run(asyncio.wait_for(_fetch(), timeout=6.0))
            if not mp3_bytes:
                return None
            return _decode_mp3_bytes(mp3_bytes)
        except Exception as exc:
            print(f"[JARVIS] Edge TTS fallback to Piper ({exc})", flush=True)
            return None

    def _synthesize_piper_pcm(self, text: str) -> Tuple[np.ndarray, int]:
        """Synthesizes text via offline Piper TTS (supports both Piper API versions)."""
        sample_rate = getattr(getattr(self._voice, "config", None), "sample_rate", 22050)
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

    def _synthesize_to_pcm(self, text: str) -> Tuple[np.ndarray, int]:
        # Keep local Piper (en_US-lessac-high) for English; use hi-IN-SwaraNeural for Hindi Devanagari
        if _DEVANAGARI_RE.search(text):
            edge_res = self._synthesize_edge_pcm(text)
            if edge_res is not None and edge_res[0].size > 0:
                return edge_res
        if self._voice is not None:
            return self._synthesize_piper_pcm(text)
        edge_res = self._synthesize_edge_pcm(text)
        if edge_res is not None and edge_res[0].size > 0:
            return edge_res
        return np.zeros(0, dtype=np.float32), 22050

    @staticmethod
    def _split_sentences(text: str) -> list[str]:
        """Splits multi-sentence replies so the first sentence starts speaking immediately."""
        parts = [p.strip() for p in re.split(r"(?<=[.!?।])\s+", text) if p.strip()]
        return parts or [text]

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

            speaking_started = False
            try:
                self._cancel_flag.clear()
                sentences = self._split_sentences(text)
                for sent in sentences:
                    if self._cancel_flag.is_set() or self._stop_event.is_set() or not self.enabled:
                        break
                    # Synthesize BEFORE muting the mic so the mic is never blocked during synthesis
                    pcm, sr = self._synthesize_to_pcm(sent)
                    if self._cancel_flag.is_set() or self._stop_event.is_set() or not self.enabled:
                        break
                    if pcm.size > 0:
                        if not speaking_started and self.on_speaking:
                            self.on_speaking(True)
                            speaking_started = True
                        sd.play(pcm, samplerate=sr, blocking=True)
            except Exception as exc:
                print(f"[JARVIS] TTS playback error: {exc}", flush=True)
            finally:
                if speaking_started and self.on_speaking:
                    self.on_speaking(False)
