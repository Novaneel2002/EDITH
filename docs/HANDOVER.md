# E.D.I.T.H. — Technical Handover Document

This document summarizes the architecture, configuration, key design decisions, and operational details of **E.D.I.T.H.**, a 100% local-first Windows voice assistant with a 60 FPS PySide6 HUD.

---

## 1. High-Level Architecture

```
Microphone ──► AudioEngine (faster-whisper `small` on CUDA / CPU fallback)
                    │
                    ▼ transcript
              EdithServer (WebSocket ws://127.0.0.1:8765) ◄──► PySide6 HUD (`hud/edith_hud.py`)
                    │
                    ├──► LocalLLMRouter (`qwen2.5:3b` via Ollama + <1ms deterministic fast-path)
                    │        ├──► CommandExecutor (`executor.py`)
                    │        │       ├──► AppIndex (`app_index.py`) — Start Menu / Store / Registry / PWAs
                    │        │       ├──► MediaController (`media_controller.py`) — Spotify API + YouTube `yt-dlp`
                    │        │       ├──► ScreenContext (`screen_context.py`) — Active window + `qwen2.5vl:3b` Vision
                    │        │       ├──► WebAnswer (`web_answer.py`) — Free `ddgs` search + isolated summarizer
                    │        │       └──► UserProfile (`user_profile.py`) — Local personal details & handles
                    │        └──► Casual Chat Mode (tools disabled, higher creativity)
                    │
                    └──► TTSEngine (`tts_engine.py`) — Piper (`en_US-lessac-high`) + Edge (`hi-IN-SwaraNeural` for Hindi)
```

---

## 2. File & Module Map

| File | Purpose |
|---|---|
| `setup-edith.ps1` | One-time setup: validates Python 3.10+ (with `py -3` fallback), creates `backend/.venv`, installs requirements, caches Whisper `small` + Piper voice + Ollama `qwen2.5:3b`, checks mic. |
| `setup-spotify.ps1` | One-time interactive OAuth setup for Spotify Premium Web API (writes `backend/.env` and `backend/models/.spotify_cache`). |
| `start-edith.ps1` | Kills duplicate instances, loads `OLLAMA_MODELS`, starts `ollama serve` hidden if needed, launches `backend/server.py` (logging to `logs/`), and runs `hud/edith_hud.py`. |
| `launch-edith-silent.vbs` | Double-click launcher for `start-edith.ps1` without a console window. |
| `backend/config.py` | Central configuration & env-var overrides (`EDITH_WHISPER_MODEL`, `EDITH_LLM_MODEL`, `EDITH_VISION_MODEL`, `EDITH_TTS_VOICE`, `ACTIVE_SESSION_TIMEOUT_SEC`, `SAFE_COMMANDS`). |
| `backend/server.py` | Async WebSocket server (`origins=[None]` blocks browser CSRF), startup ready-greeting orchestration, and 2-minute sliding **Active ↔ Standby** session manager. |
| `backend/audio_engine.py` | Mic capture (`sounddevice`), adaptive RMS endpointing, CUDA DLL registration (`nvidia-cublas-cu12` / `nvidia-cudnn-cu12`), multilingual Whisper STT (`small`), wake-word detection, and continuous active-session listening. |
| `backend/voice_profile.py` | Local acoustic wake-word voiceprint (`templates`), phonetic wake aliases, adaptive RMS threshold, and clean static Whisper `initial_prompt` (+ optional local `custom_vocab.txt`). |
| `backend/llm_router.py` | Sub-millisecond `_fast_route()` for English & Hinglish commands, personal profile/contact routing, casual small-talk & friend greetings, isolated casual chat mode (`tools=[]`), and Ollama tool-calling router. |
| `backend/executor.py` | Executes tools: `open_app`, `close_app`, `open_url`, `web_search`, `answer_from_web`, `youtube_control`, `spotify_control`, `instagram_profile`, `open_my_profile`, `read_screen`, `open_screen_link`, `system_control`, and allowlist-gated `run_command`. |
| `backend/media_controller.py` | `YouTubeController` (`yt-dlp` instant play + search, new tab by default) and `SpotifyController` (`spotipy` playback, normalized/fuzzy own-playlist matching, plus optional `spotify_playlists.json` for Blends). |
| `backend/screen_context.py` | `<5ms` foreground window inspection (64-bit Win32 `ctypes`), optional same-tab navigation, on-demand screenshot capture (`mss` + `Pillow`), `analyze_screen()`, and `extract_and_open_screen_link()` via `qwen2.5vl:3b`. |
| `backend/web_answer.py` | Free internet Q&A via `ddgs` (Bing/Google/Brave snippets) summarized into 1 spoken paragraph by `qwen2.5:3b` with **zero tools** (prompt-injection safe) and offline fallback. |
| `backend/tts_engine.py` | Offline Piper TTS (`en_US-lessac-high`) for English and free Edge Neural TTS (`hi-IN-SwaraNeural`) automatically for Devanagari Hindi, decoded in-memory via PyAV. |
| `backend/user_profile.py` | Loads gitignored `backend/models/user_profile.json` for `open_my_profile`, friend contact lookup, and personalized LLM context. |
| `backend/app_index.py` | Indexes Start Menu shortcuts, Desktop shortcuts, Registry App Paths, and Microsoft Store / UWP apps via `Get-StartApps`. |
| `hud/edith_hud.py` | 60 FPS frameless transparent PySide6 Arc-Reactor HUD with smooth color morphing, audio-reactive sonar ripples, radar sweep, fade-in panel, live Active Chat log + `2:00` countdown, `SLEEP`, `CMD`, and `MIC ON/OFF`. |

---

## 3. Key Behavioral & Design Decisions

1. **Active ↔ Standby 2-Minute Sliding Session**
   - In **Standby** (`idle`), the HUD collapses to the Arc-Reactor orb and holds zero chat memory.
   - Saying `"Hey Edith"` opens an **Active** chat session (`ACTIVE_SESSION_TIMEOUT_SEC = 120.0`). While active, no wake word is required, the HUD chat log stays open, and session context is passed to the LLM.
   - Every new utterance cancels the old timer and starts a fresh `+2:00` countdown (never piling up).
   - After 2 minutes of inactivity — or immediately on saying **`"take 5"`** / `"bye"` or clicking **`SLEEP`** — the chat closes and all session memory is wiped.

2. **Whisper Prompt Hygiene**
   - Past command sentences are **never** fed back into Whisper's `initial_prompt` (doing so caused Whisper to echo/hallucinate old commands).
   - Acoustic voiceprint learning (`learn_wake_sample`) remains active for wake-word accuracy, while custom vocabulary hints live in the gitignored `backend/models/custom_vocab.txt`.

3. **Security & Isolation**
   - **WebSocket origin lock:** `websockets.serve(..., origins=[None])` rejects connections from browser web pages.
   - **PowerShell allowlist:** `run_command` only auto-executes commands in `SAFE_COMMANDS` (`backend/config.py`); everything else requires explicit **APPROVE** in the HUD (30s auto-cancel).
   - **Web prompt-injection isolation:** `web_answer.py` calls Ollama with **no tools (`tools=[]`)** so untrusted web snippets can never trigger local commands.
   - **Browser tab safety:** All browser actions default to opening a **new tab** (`webbrowser.open_new_tab`) unless the user explicitly says *"in this tab"* / *"in the same tab"*.

4. **GPU Acceleration & Disk Placement**
   - `faster-whisper` uses `nvidia-cublas-cu12` and `nvidia-cudnn-cu12` registered via `os.add_dll_directory()` — no full CUDA Toolkit install needed (~200ms inference on RTX 3050).
   - Whisper models cache to `backend/models/whisper/` (inside the repo folder, gitignored).
   - Ollama models can be placed on any drive via the `OLLAMA_MODELS` User environment variable (loaded automatically by `start-edith.ps1`).

---

## 4. Local-Only (Gitignored) Files

None of these are tracked in git (excluded by `.gitignore`):

| Path | Purpose |
|---|---|
| `backend/.env` | Spotify API credentials & optional model overrides (template: `backend/.env.example`). |
| `backend/models/user_profile.json` | Personal name, nickname, email, social handles, and contacts (template: `backend/user_profile.example.json`). |
| `backend/models/custom_vocab.txt` | Optional one-per-line proper nouns / playlist names for Whisper `initial_prompt`. |
| `backend/models/spotify_playlists.json` | Optional `{"Playlist Name": "https://open.spotify.com/playlist/..."}` map for private/Blend playlists hidden by Spotify's API. |
| `backend/models/.spotify_cache` | Cached Spotify OAuth token. |
| `backend/models/edith_voice_profile.json` | Trained `"Hey Edith"` voiceprint embeddings & wake aliases. |
| `backend/models/whisper/` & `backend/models/voices/` | Cached Whisper & Piper model binaries. |
| `logs/backend.log` & `logs/backend.err.log` | Runtime stdout/stderr logs. |

---

## 5. Quick Operations & Troubleshooting

- **Start E.D.I.T.H.:** `powershell -ExecutionPolicy Bypass -File .\start-edith.ps1` (or double-click `launch-edith-silent.vbs`).
- **Check logs:** Inspect `logs/backend.log` and `logs/backend.err.log`.
- **Whisper falling back to CPU?** Confirm `nvidia-cublas-cu12` and `nvidia-cudnn-cu12` are installed in `backend/.venv` and check `backend.log` for `[E.D.I.T.H.] Whisper STT ready: large-v3-turbo on CUDA (int8_float16).`
- **Screen vision not responding?** Ensure `ollama pull qwen2.5vl:3b` has been run and `ollama list` shows both `qwen2.5:3b` and `qwen2.5vl:3b`.
- **Spotify Blend playlist not found?** Copy its share link from Spotify and add it to `backend/models/spotify_playlists.json`.
