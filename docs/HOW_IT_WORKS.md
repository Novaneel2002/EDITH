# How E.D.I.T.H. Works — Beginner & Contributor Guide

Welcome! If you just cloned this repository, this guide explains **what E.D.I.T.H. is, what happens behind the scenes when you talk to it, and how to customize or extend it for yourself**.

---

## 1. What Is E.D.I.T.H.?

**E.D.I.T.H.** is a 100% free, local-first Windows desktop voice assistant with a floating futuristic Arc-Reactor HUD (inspired by Tony Stark's E.D.I.T.H. / J.A.R.V.I.S.).

Unlike cloud assistants, almost everything runs **directly on your own PC** with **zero paid APIs and zero subscription costs**:
- **Ears (Speech-to-Text):** `faster-whisper` (`small`, multilingual) running on your NVIDIA GPU (or CPU fallback).
- **Brain (Routing & Chat):** `qwen2.5:3b` running locally via Ollama, paired with a `<1ms` fast-path for instant daily commands.
- **Eyes (On-Demand Screen Vision):** `qwen2.5vl:3b` running locally via Ollama — captures a screenshot *only* when you ask about your screen or a visible link.
- **Voice (Text-to-Speech):** Offline Piper neural TTS (`en_US-lessac-high`) for English, plus free Edge Neural TTS (`hi-IN-SwaraNeural`) when replying in Hindi.
- **Face (Desktop HUD):** A 60 FPS transparent PySide6 floating orb & expandable chat panel.

---

## 2. What Happens When You Speak? (Step-by-Step)

Here is the exact lifecycle of a voice command from microphone to action:

1. **Standby Mode (`STANDBY`)**
   - The HUD sits quietly in your corner as a glowing circular Arc-Reactor orb.
   - `backend/audio_engine.py` monitors microphone volume (RMS) locally. Nothing is recorded to disk or sent to the internet.
   - When you mute the mic (**MIC OFF**), the microphone stream is completely closed.

2. **Wake Word (`"Hey Edith"`)**
   - When speech is detected, `faster-whisper` transcribes the short burst locally (~200ms on GPU).
   - `backend/voice_profile.py` checks three things in order: exact/learned wake aliases, fuzzy phonetic match, and your personal acoustic voiceprint (if you ran *Train My Voice*).
   - You can either pause (*"Hey Edith"* → wait → *"Open Chrome"*) or speak in one breath (*"Hey Edith, play Starboy on Spotify"*).

3. **Active Chat Session (`ACTIVE · 2:00`)**
   - Once awake, E.D.I.T.H. enters a **2-minute sliding Active Mode**:
     - The HUD expands to show a live **Active Chat** log and a `2:00` countdown.
     - You **don't need to say `"Hey Edith"` again** while the session is active.
     - Every new command resets the countdown back to `+2:00` from now (never piling up).
     - Session context is remembered while active, and **automatically deleted** when the 2 minutes expire — or immediately when you say **`"take 5"`** / `"bye"` or click **`SLEEP`**.

4. **Smart Routing (`backend/llm_router.py`)**
   Every command flows through three smart lanes:
   - **Lane 1 — Instant Fast-Path (`<1ms`):** Clear, unambiguous commands (English & Hinglish app open/close, volume, mute, media controls, Spotify, YouTube, *"open my Instagram/GitHub"*, *"open this link"*, factual web Q&A, small talk) execute immediately without waiting for the LLM.
   - **Lane 2 — Casual Chat Mode:** Purely conversational or playful questions (*"Are you human?"*, *"Alex says hi"*, *"What's my nickname?"*) go to `qwen2.5:3b` **without tools** so it replies warmly, informally, and never misfires a browser search.
   - **Lane 3 — Tool-Calling Mode:** Complex, multi-word, or PowerShell commands go to `qwen2.5:3b` with the tool definitions + live active-window title + current session context.

5. **Execution & Safety (`backend/executor.py`)**
   - **Apps & Websites:** Searches Start Menu, Desktop, Registry, and Microsoft Store / PWA apps first; falls back to opening known web apps in a **new browser tab** (so your current tab is never overwritten).
   - **PowerShell Safety:** Only read-only/harmless commands in `SAFE_COMMANDS` (`backend/config.py`) run automatically. Anything else pops up an **APPROVE / CANCEL** prompt on the HUD and auto-cancels after 30 seconds.
   - **Internet Q&A (`backend/web_answer.py`):** Factual/theoretical questions fetch free search snippets via `ddgs` and summarize them in **one spoken paragraph** using `qwen2.5:3b` with **zero tools** (protecting you from web prompt injection).

6. **Spoken & Visual Reply (`backend/tts_engine.py` + `hud/jarvis_hud.py`)**
   - The backend pushes state updates over `ws://127.0.0.1:8765` to the PySide6 HUD.
   - `TTSEngine` speaks the reply (using Piper for English and Edge Neural TTS for Hindi) while pausing mic wake detection so E.D.I.T.H. never hears herself.

---

## 3. Getting Started (For Anyone Cloning This Repo)

```powershell
# 1. Base setup (creates venv, installs packages, caches Whisper + Piper + Ollama LLM)
powershell -ExecutionPolicy Bypass -File .\setup-jarvis.ps1

# 2. Optional: Pull local vision model for "What's on my screen?" & "Open this link"
ollama pull qwen2.5vl:3b

# 3. Optional: Link Spotify Premium for full voice playback control
powershell -ExecutionPolicy Bypass -File .\setup-spotify.ps1

# 4. Launch E.D.I.T.H.
powershell -ExecutionPolicy Bypass -File .\start-jarvis.ps1
```
*(Or double-click `launch-edith-silent.vbs` to run without a console window.)*

---

## 4. How to Customize E.D.I.T.H. for Yourself

All personal files live inside `backend/models/` or `backend/.env` and are **gitignored**, so your personal info is never committed:

1. **Your Personal Profile (`backend/models/user_profile.json`):**
   - Copy `backend/user_profile.example.json` to `backend/models/user_profile.json` and fill in your name, nickname, email, social handles (`instagram`, `github`, `facebook`, `linkedin`, `twitter`, `youtube`), and `contacts`.
   - Unlocks *"Open my Instagram profile"*, *"Open my GitHub"*, *"What's my nickname?"*, and contact handle lookup.
2. **Custom Vocabulary (`backend/models/custom_vocab.txt`):**
   - Add one word/phrase per line (unusual names, playlist titles, jargon) so Whisper spells them accurately.
3. **Pinned Spotify Playlists (`backend/models/spotify_playlists.json`):**
   - Map `{"Playlist Name": "https://open.spotify.com/playlist/..."}` for private or Blend playlists hidden by Spotify's API.
4. **Voice & Personality:**
   - Startup greetings: edit `READY_GREETINGS` in `backend/server.py`.
   - Casual personality: edit `CHAT_SYSTEM_PROMPT` and small-talk replies in `backend/llm_router.py`.
   - Voice model: set `EDITH_TTS_VOICE` env var (default `en_US-lessac-high`; try `en_GB-cori-high` or `en_US-amy-medium`).
5. **Models & Storage Drive:**
   - Override models via env vars: `JARVIS_WHISPER_MODEL`, `JARVIS_LLM_MODEL`, `JARVIS_VISION_MODEL`.
   - Move Ollama models off `C:` by setting the Windows User env var `OLLAMA_MODELS=D:\OllamaModels`.

---

## 5. How to Add a New Tool / Feature

Adding a new capability takes 3 small steps:
1. **Implement the action** as a method on `CommandExecutor` in `backend/executor.py` (return `{"ok": True, "action_label": "...", "detail": "..."}`).
2. **Register the tool** in `execute_tool()` (`backend/executor.py`) and add its name + JSON schema to `_TOOL_NAMES` and `TOOLS` in `backend/llm_router.py`.
3. **(Optional) Add a fast-path regex** in `_fast_route()` (`backend/llm_router.py`) if you want `<1ms` instant triggering without waiting for Ollama.
