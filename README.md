# E.D.I.T.H. — 100% Local Windows Voice Assistant

A fast, free, offline-first voice assistant for Windows with a 60 FPS futuristic Arc-Reactor floating HUD, CUDA-accelerated Whisper STT, local Ollama LLM + screen vision, and a dedicated desktop Mic ON/OFF control.

## Stack (100% Free & Local)
- **Wake Word:** `"Hey Edith"` — detected from a local Whisper transcript plus learned phonetic aliases and a personal voiceprint (`backend/voice_profile.py`). Train it via right-click → *Train My Voice*.
- **Speech-to-Text:** `faster-whisper` (`large-v3-turbo`, CUDA GPU `int8_float16` via `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` with automatic CPU `int8` fallback; override with `EDITH_WHISPER_MODEL`).
- **Voice Output:** `Piper TTS` (`en_US-lessac-high`; override with `EDITH_TTS_VOICE`, e.g. `en_GB-cori-high`, `en_US-amy-medium`).
- **Local LLM:** `Ollama` running `qwen2.5:3b` for tool-calling and casual conversation (override with `EDITH_LLM_MODEL`), plus a sub-millisecond fast-path for common commands.
- **On-Demand Screen Vision:** `Ollama` running `qwen2.5vl:3b` (override with `EDITH_VISION_MODEL`) for reading your screen or opening links visible in chat apps.
- **Windows Executor:** Auto-indexed Start Menu / Store app launcher + system controls + PowerShell runner (with UI confirmation for risky commands).
- **HUD:** `PySide6` 60 FPS frameless transparent overlay with an animated audio-reactive Arc-Reactor orb, smooth panel transitions, **MIC ON / MIC OFF** toggle, quick text command input, and system tray menu.

## Controls & Commands
- **Say `"Hey Edith"`** → HUD expands, listens, transcribes locally, and responds:
  - **Apps & Smart Web Fallback:** *"Open Chrome"*, *"Open Instagram"* (checks installed desktop/Store/PWA apps first; falls back to browser in a new tab).
  - **Instagram Profiles:** *"Open Virat Kohli's profile"*, *"Open Marvel Studios on Instagram"* (opens the profile directly in a new tab).
  - **YouTube:** *"Play lo-fi beats on YouTube"*, *"Search YouTube for Iron Man trailer"*, *"Pause YouTube"*.
  - **Spotify (Premium):** *"Play Starboy on Spotify"*, *"Play my Liked Songs on Spotify"*, *"Add Blinding Lights to queue"*, *"Next track"*, *"Like this song"*, *"What song is playing?"*, *"Set Spotify volume to 50"*.
  - **Screen Vision:** *"What's on my screen?"*, *"Explain this error"*, *"Open this link"* (reads a visible URL in WhatsApp/Discord and opens it).
  - **Casual Chat & Memory Toggle:** Ask general or playful questions, greet friends by name (*"Alex says hi"*), or say *"Keep the context from now on"* / *"Stop keeping context"*.
  - **Google & System:** *"Search for weather in Tokyo"*, *"Set volume to 40"*, *"Mute"*, *"Pause music"*, *"Check system stats"*.
- **Click the Arc-Reactor Orb** → Starts listening immediately (push-to-talk; turns the mic on if muted). Click again while listening to cancel.
- **MIC ON / MIC OFF button** → Completely closes/opens the microphone stream.
- **Click `CMD`** → Type a command silently.
- **Right-click the HUD / tray icon** → Listen now, train voice, mute voice replies, change dock corner, quit.

## Setup & Running
```powershell
powershell -ExecutionPolicy Bypass -File .\setup-edith.ps1    # one-time base setup
ollama pull qwen2.5vl:3b                                       # optional: screen vision
powershell -ExecutionPolicy Bypass -File .\setup-spotify.ps1   # optional: Spotify Premium voice control
powershell -ExecutionPolicy Bypass -File .\start-edith.ps1    # launch E.D.I.T.H.
```
Or double-click `launch-edith-silent.vbs` to start without a console window. Backend logs go to `logs\backend.log` / `logs\backend.err.log`.

Once models are cached (Whisper, Piper voice, Ollama models), E.D.I.T.H. works **100% offline**. If Ollama isn't running, a built-in rule-based parser still handles basic commands.

## Security notes
- The backend WebSocket (`ws://127.0.0.1:8765`) rejects connections from web pages (browser `Origin` header), so websites can't send it commands.
- `run_command` uses an allowlist (`SAFE_COMMANDS` in `backend/config.py`): only known read-only/harmless commands run automatically. Everything else requires **APPROVE** in the HUD, and unanswered prompts auto-cancel after 30 seconds.
- Secrets (`backend/.env`, `backend/models/.spotify_cache`) and personal voiceprints (`backend/models/edith_voice_profile.json`) are excluded via `.gitignore`.
