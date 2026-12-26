import asyncio
import json
import random
import re
import signal
import time
from typing import Any, Dict, Optional, Set

import websockets
from websockets.asyncio.server import ServerConnection

from audio_engine import AudioEngine
from config import ACTIVE_SESSION_TIMEOUT_SEC, CONFIRM_TIMEOUT_SEC, OLLAMA_MODEL, WS_HOST, WS_PORT
from executor import CommandExecutor
from llm_router import LocalLLMRouter
from screen_context import get_active_window_context
from tts_engine import TTSEngine


READY_GREETINGS = [
    "Heyy! I'm awake and ready to vibe, what's the plan?",
    "Hi! All warmed up and ready to hang out!",
    "Yo, Edith is online! What are we doing today?",
    "Hey there! Coffee's imaginary, but I'm wide awake and ready!",
    "I'm up and I'm ready — hit me with it!",
]


_APPROVE_RE = re.compile(
    r"^(?:(?:ok|okay|yes|yeah)\s+)?(?:approve|approved|confirm|confirmed|yes|yeah|yep|yup|proceed|go\s+ahead|do\s+it|allow|sure)(?:\s+(?:it|please|that))?$",
    re.IGNORECASE,
)
_DECLINE_RE = re.compile(
    r"^(?:(?:no|nope|nah|ok|okay)\s+)?(?:decline|declined|cancel|no|nope|nah|deny|denied|reject|stop|abort|never\s*mind|don'?t(?:\s+do\s+it)?)(?:\s+(?:it|please|that|thanks))?$",
    re.IGNORECASE,
)


class EdithServer:
    def __init__(self) -> None:
        self.clients: Set[ServerConnection] = set()
        self.executor = CommandExecutor()
        self.llm = LocalLLMRouter()
        self.audio: Optional[AudioEngine] = None
        self.tts: Optional[TTSEngine] = None

        self.state = "initializing"
        self.detail = "E.D.I.T.H. loading..."
        self.last_transcript = ""
        self.pending_confirmation: Optional[Dict[str, Any]] = None
        self._auto_idle_task: Optional[asyncio.Task] = None
        self._standby_task: Optional[asyncio.Task] = None
        self._command_lock: Optional[asyncio.Lock] = None
        self._confirm_seq = 0
        self._audio_ready = False
        self._llm_ready = False
        self._greeted = False
        self.active_session = False
        self.standby_at: float = 0.0  # epoch timestamp when current 2-min sliding window expires
        self.chat_messages: list[Dict[str, str]] = []

    def _state_payload(self) -> Dict[str, Any]:
        return {
            "type": "state",
            "state": self.state,
            "detail": self.detail,
            "transcript": self.last_transcript,
            "mic_enabled": self.audio.mic_enabled if self.audio else True,
            "voice_enabled": self.tts.enabled if self.tts else True,
            "samples_learned": self.audio.profile.samples_learned if self.audio else 0,
            "model": OLLAMA_MODEL,
            "active_session": self.active_session,
            "standby_at": self.standby_at,
            "chat": list(self.chat_messages),
        }

    async def broadcast(self, message: Dict[str, Any]) -> None:
        if not self.clients:
            return
        raw = json.dumps(message)
        stale = []
        for ws in list(self.clients):
            try:
                await ws.send(raw)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.clients.discard(ws)

    def _schedule_broadcast(self, message: Dict[str, Any]) -> None:
        asyncio.create_task(self.broadcast(message))

    async def set_state(
        self,
        state: str,
        detail: str = "",
        transcript: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.state = state
        self.detail = detail
        if transcript is not None:
            self.last_transcript = transcript

        payload = self._state_payload()
        if extra:
            payload.update(extra)
        await self.broadcast(payload)

    def _on_audio_state(self, state: str, extra: dict) -> None:
        detail = extra.get("detail", "")
        fwd = {k: v for k, v in extra.items() if k != "detail"}
        if state == "idle" and not self._audio_ready:
            self._audio_ready = True
            asyncio.create_task(self._maybe_announce_ready())
            return
        if state == "initializing":
            asyncio.create_task(self.set_state("initializing", "E.D.I.T.H. loading...", extra={"action_label": "E.D.I.T.H. Loading"}))
            return
        if state == "listening":
            self._cancel_auto_idle()
            asyncio.create_task(self.set_state("listening", detail, transcript="", extra=fwd))
        else:
            asyncio.create_task(self.set_state(state, detail, extra=fwd))

    async def _maybe_announce_ready(self) -> None:
        """Speaks a randomized greeting once Whisper STT, LLM warm-up, and Piper TTS are ready."""
        if self._greeted or not (self._audio_ready and self._llm_ready):
            return
        self._greeted = True

        # Wait briefly for Piper TTS voice to finish loading so the greeting is spoken aloud
        if self.tts:
            for _ in range(25):
                if self.tts.ready:
                    break
                await asyncio.sleep(0.15)

        greeting = random.choice(READY_GREETINGS)
        print(f"[E.D.I.T.H.] Ready: {greeting}", flush=True)
        await self.set_state("done", greeting, extra={"action_label": "E.D.I.T.H. Online"})
        if self.tts:
            self.tts.speak(greeting)
        self._schedule_return_to_idle(3.8)

    def _on_audio_level(self, level: float) -> None:
        self._schedule_broadcast({"type": "level", "level": round(level, 3)})

    def _on_transcript(self, text: str) -> None:
        asyncio.create_task(self.handle_user_command(text))

    def _cancel_auto_idle(self) -> None:
        if self._auto_idle_task and not self._auto_idle_task.done():
            self._auto_idle_task.cancel()

    def _cancel_standby_timer(self) -> None:
        if self._standby_task and not self._standby_task.done():
            self._standby_task.cancel()

    def _enter_active_session(self) -> None:
        """Starts or refreshes the 2-minute Active chat session (keeps context & chat window open)."""
        self.active_session = True
        self.standby_at = 0.0  # paused while actively processing/speaking; resets to now + 120s when done
        self.llm.start_session()
        if self.audio:
            self.audio.set_active_session(True)
        self._cancel_standby_timer()

    async def _end_session_to_standby(self) -> None:
        """Closes the active chat session, wipes all chat messages & LLM context, and enters Standby."""
        self._cancel_auto_idle()
        self._cancel_standby_timer()
        self.active_session = False
        self.standby_at = 0.0
        self.chat_messages.clear()
        self.last_transcript = ""
        self.llm.clear_session()
        if self.audio:
            self.audio.set_active_session(False)
        if self.audio and not self.audio.mic_enabled:
            await self.set_state("muted", "Microphone off", transcript="")
        else:
            await self.set_state("idle", "Say 'Hey Edith'", transcript="")

    def _schedule_active_listening(self, settle_delay: float = 2.6) -> None:
        """Cancels any previous timer and starts a fresh 2-minute sliding countdown from NOW
        (never piles up). When 2 minutes of inactivity elapse, closes & deletes the chat."""
        self._cancel_auto_idle()
        self._cancel_standby_timer()
        self.standby_at = time.time() + ACTIVE_SESSION_TIMEOUT_SEC

        async def _to_active():
            await asyncio.sleep(settle_delay)
            if self.pending_confirmation is not None or not self.active_session:
                return
            if self.audio and not self.audio.mic_enabled:
                await self.set_state("muted", "Microphone off")
            else:
                await self.set_state(
                    "active",
                    "Listening — no wake word needed (say 'standby' to close)",
                    extra={"action_label": "Active Chat"},
                )

        async def _to_standby():
            await asyncio.sleep(ACTIVE_SESSION_TIMEOUT_SEC)
            if self.pending_confirmation is not None:
                return
            await self._end_session_to_standby()

        self._auto_idle_task = asyncio.create_task(_to_active())
        self._standby_task = asyncio.create_task(_to_standby())

    def _cancel_standby_timer(self) -> None:
        if self._standby_task and not self._standby_task.done():
            self._standby_task.cancel()

    def _enter_active_session(self) -> None:
        """Starts or refreshes the 2-minute Active chat session (keeps context & chat window open)."""
        self.active_session = True
        self.llm.start_session()
        if self.audio:
            self.audio.set_active_session(True)
        self._cancel_standby_timer()

    async def _end_session_to_standby(self) -> None:
        """Closes the active chat session, wipes all chat messages & LLM context, and enters Standby."""
        self._cancel_auto_idle()
        self._cancel_standby_timer()
        self.active_session = False
        self.chat_messages.clear()
        self.last_transcript = ""
        self.llm.clear_session()
        if self.audio:
            self.audio.set_active_session(False)
        if self.audio and not self.audio.mic_enabled:
            await self.set_state("muted", "Microphone off", transcript="")
        else:
            await self.set_state("idle", "Say 'Hey Edith'", transcript="")

    def _schedule_active_listening(self, settle_delay: float = 2.6) -> None:
        """Cancels any previous timer and starts a fresh 2-minute sliding countdown from NOW
        (never piles up). When 2 minutes of inactivity elapse, closes & deletes the chat."""
        self._cancel_auto_idle()
        self._cancel_standby_timer()
        self.standby_at = time.time() + ACTIVE_SESSION_TIMEOUT_SEC

        async def _to_active():
            await asyncio.sleep(settle_delay)
            if self.pending_confirmation is not None or not self.active_session:
                return
            if self.audio and not self.audio.mic_enabled:
                await self.set_state("muted", "Microphone off")
            else:
                await self.set_state(
                    "active",
                    "Listening — no wake word needed (say 'standby' to close)",
                    extra={"action_label": "Active Chat"},
                )

        async def _to_standby():
            await asyncio.sleep(ACTIVE_SESSION_TIMEOUT_SEC)
            if self.pending_confirmation is not None:
                return
            await self._end_session_to_standby()

        self._auto_idle_task = asyncio.create_task(_to_active())
        self._standby_task = asyncio.create_task(_to_standby())

    def _schedule_return_to_idle(self, delay: float = 3.2) -> None:
        self._cancel_auto_idle()

        async def _reset():
            await asyncio.sleep(delay)
            if self.pending_confirmation is not None:
                return
            if self.active_session:
                await self.set_state(
                    "active",
                    "Listening — no wake word needed (say 'standby' to close)",
                    extra={"action_label": "Active Chat"},
                )
            elif self.audio and not self.audio.mic_enabled:
                await self.set_state("muted", "Microphone off")
            else:
                await self.set_state("idle", "Say 'Hey Edith'")

        self._auto_idle_task = asyncio.create_task(_reset())

    def _append_chat(self, role: str, text: str) -> None:
        t = (text or "").strip()
        if not t:
            return
        self.chat_messages.append({"role": role, "text": t})
        self.chat_messages = self.chat_messages[-16:]

    async def handle_user_command(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            self._schedule_return_to_idle(1.0)
            return
        if self._command_lock is None:
            self._command_lock = asyncio.Lock()
        # Serialize commands so a typed + spoken command can't interleave / clobber busy state
        async with self._command_lock:
            try:
                await self._handle_user_command_locked(cleaned)
            except Exception as exc:
                await self.set_state("error", f"Internal error: {exc}", transcript=cleaned)
                if self.active_session:
                    self._schedule_active_listening(4.0)
                else:
                    self._schedule_return_to_idle(4.5)

    async def _handle_user_command_locked(self, cleaned: str) -> None:
        if self.audio:
            self.audio.set_busy(True, "command")

        self._cancel_auto_idle()
        self._cancel_standby_timer()
        self._enter_active_session()

        try:
            if self.pending_confirmation is not None:
                low = re.sub(r"\s+", " ", cleaned.lower()).strip(" .!?,")
                if _APPROVE_RE.match(low):
                    self._append_chat("user", cleaned)
                    await self.handle_confirmation(True)
                    return
                if _DECLINE_RE.match(low):
                    self._append_chat("user", cleaned)
                    await self.handle_confirmation(False)
                    return

            self.pending_confirmation = None
            screen_ctx = get_active_window_context()
            self._append_chat("user", cleaned)
            await self.set_state("thinking", "Processing command...", transcript=cleaned)

            decision = await self.llm.route(cleaned, screen_ctx=screen_ctx)
            kind = decision.get("type")

            if kind == "standby":
                bye_text = decision.get("text", "Going to standby!")
                await self.set_state("done", bye_text, transcript=cleaned, extra={"action_label": "Standby"})
                if self.tts:
                    self.tts.speak(bye_text)
                async def _delayed_standby():
                    await asyncio.sleep(2.0)
                    await self._end_session_to_standby()
                self._standby_task = asyncio.create_task(_delayed_standby())
                return

            if kind == "tool_call":
                tool_name = decision["tool_name"]
                tool_args = decision.get("tool_args", {})
                await self.set_state("executing", f"Running {tool_name}...", transcript=cleaned)
                result = await asyncio.to_thread(self.executor.execute_tool, tool_name, tool_args, False)

                if result.get("confirm_required"):
                    self._confirm_seq += 1
                    seq = self._confirm_seq
                    self.pending_confirmation = {
                        "tool_name": result["tool_name"],
                        "tool_args": result["tool_args"],
                        "transcript": cleaned,
                        "seq": seq,
                    }
                    confirm_label = result.get("action_label", "Confirm")
                    await self.set_state(
                        "confirm",
                        f"{result.get('detail', 'Confirm action?')} (Say 'approve' or 'decline')",
                        transcript=cleaned,
                        extra={"action_label": confirm_label},
                    )
                    if self.tts:
                        self.tts.speak(f"{confirm_label}. Say approve or decline.")
                    asyncio.create_task(self._expire_confirmation(seq))
                    return

                label = result.get("action_label", "Done")
                detail = result.get("detail", "")
                final_state = "done" if result.get("ok") else "error"
                spoken = detail if (tool_name in ("system_control", "spotify_control", "read_screen", "answer_from_web") and detail) else label
                self._append_chat("assistant", spoken)
                self.llm.record_turn(cleaned, spoken)
                self.llm.record_tool_outcome(cleaned, tool_name, tool_args, ok=bool(result.get("ok")))
                await self.set_state(final_state, detail or label, transcript=cleaned, extra={"action_label": label})
                if self.tts:
                    self.tts.speak(spoken)
                self._schedule_active_listening(2.8)

            elif kind == "reply":
                reply_text = decision.get("text", "Done.")
                self._append_chat("assistant", reply_text)
                self.llm.record_turn(cleaned, reply_text)
                await self.set_state("done", reply_text, transcript=cleaned, extra={"action_label": "E.D.I.T.H."})
                if self.tts:
                    self.tts.speak(reply_text)
                self._schedule_active_listening(3.2)

            else:
                err_text = decision.get("text", "LLM error")
                self._append_chat("assistant", err_text)
                await self.set_state("error", err_text, transcript=cleaned)
                self._schedule_active_listening(3.5)
        finally:
            if self.audio:
                self.audio.set_busy(False, "command")

    async def _expire_confirmation(self, seq: int) -> None:
        """Auto-cancels an unanswered APPROVE/CANCEL prompt so a risky command can't be
        approved by an accidental click minutes later."""
        await asyncio.sleep(CONFIRM_TIMEOUT_SEC)
        pending = self.pending_confirmation
        if pending is None or pending.get("seq") != seq:
            return
        self.pending_confirmation = None
        await self.set_state(
            "done",
            "Confirmation timed out - command was NOT run.",
            transcript=pending["transcript"],
            extra={"action_label": "Cancelled"},
        )
        self._schedule_return_to_idle(2.5)

    async def handle_confirmation(self, approved: bool) -> None:
        pending = self.pending_confirmation
        self.pending_confirmation = None
        if not pending:
            self._schedule_return_to_idle(0.5)
            return

        if not approved:
            self._append_chat("assistant", "Command declined.")
            await self.set_state("done", "Command declined.", transcript=pending["transcript"], extra={"action_label": "Declined"})
            if self.tts:
                self.tts.speak("Declined.")
            self._schedule_return_to_idle(2.2)
            return

        await self.set_state("executing", "Executing confirmed command...", transcript=pending["transcript"])
        result = await asyncio.to_thread(
            self.executor.execute_tool,
            pending["tool_name"],
            pending["tool_args"],
            True,
        )
        label = result.get("action_label", "Done")
        detail = result.get("detail", "")
        final_state = "done" if result.get("ok") else "error"
        self._append_chat("assistant", detail or label)
        await self.set_state(final_state, detail or label, transcript=pending["transcript"], extra={"action_label": label})
        if self.tts:
            self.tts.speak(label)
        self._schedule_return_to_idle(3.5)

    async def ws_handler(self, ws: ServerConnection) -> None:
        self.clients.add(ws)
        try:
            # Immediately sync current state to newly connected HUD
            await ws.send(json.dumps(self._state_payload()))

            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                mtype = msg.get("type")
                if mtype == "set_mic" and self.audio:
                    self.audio.set_mic_enabled(bool(msg.get("enabled", True)))
                elif mtype == "set_voice" and self.tts:
                    self.tts.set_enabled(bool(msg.get("enabled", True)))
                    await self.set_state(self.state, self.detail)
                elif mtype == "trigger_listen" and self.audio:
                    if self.tts:
                        self.tts.cancel()
                    self.audio.trigger_listen()
                elif mtype == "train_voice" and self.audio:
                    self.audio.start_training()
                elif mtype == "standby":
                    if self.tts:
                        self.tts.cancel()
                    asyncio.create_task(self._end_session_to_standby())
                elif mtype == "cancel":
                    self.pending_confirmation = None
                    if self.audio:
                        self.audio.cancel_listen()
                    if self.tts:
                        self.tts.cancel()
                    self._schedule_return_to_idle(0.1)
                elif mtype == "text_command":
                    text = str(msg.get("text", "")).strip()
                    if text:
                        asyncio.create_task(self.handle_user_command(text))
                elif mtype == "confirm_action":
                    asyncio.create_task(self.handle_confirmation(bool(msg.get("approved", False))))
        except websockets.ConnectionClosed:
            pass
        finally:
            self.clients.discard(ws)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        self.audio = AudioEngine(
            loop=loop,
            on_state=self._on_audio_state,
            on_level=self._on_audio_level,
            on_transcript=self._on_transcript,
        )
        self.tts = TTSEngine(
            on_speaking=lambda speaking: self.audio.set_busy(speaking, "tts") if self.audio else None
        )

        print(f"[E.D.I.T.H.] WebSocket server listening on ws://{WS_HOST}:{WS_PORT}", flush=True)
        # SECURITY: origins=[None] rejects any connection that carries a browser Origin header.
        # Without this, any website you visit could open ws://127.0.0.1:8765 and send
        # text_command / confirm_action messages -> arbitrary PowerShell execution.
        async with websockets.serve(self.ws_handler, WS_HOST, WS_PORT, origins=[None]):
            # Start audio engine (loads Whisper STT) and offline British Piper TTS
            self.audio.start()
            self.tts.start()

            # One-shot background sync of Spotify artists & local YouTube channels into auto_vocab.json (~0% ongoing CPU)
            async def _sync_media_vocab():
                try:
                    sp_n = await asyncio.to_thread(self.executor.spotify.sync_favorite_artists)
                    yt_n = await asyncio.to_thread(self.executor.youtube.sync_browser_channels)
                    if sp_n or yt_n:
                        print(f"[E.D.I.T.H.] Auto-learned vocab: +{sp_n} Spotify artists, +{yt_n} YouTube creators.", flush=True)
                except Exception:
                    pass

            asyncio.create_task(_sync_media_vocab())

            # Check Ollama & warm up model in background
            async def _init_llm():
                health = {}
                # Ollama may still be starting (start-edith launches it just before us)
                for _ in range(10):
                    health = await self.llm.check_health()
                    if health.get("reachable"):
                        break
                    await asyncio.sleep(1.5)
                if not health.get("reachable"):
                    print("[E.D.I.T.H.] WARNING: Ollama is not reachable on 127.0.0.1:11434", flush=True)
                elif not health.get("has_model"):
                    print(f"[E.D.I.T.H.] WARNING: Model '{OLLAMA_MODEL}' not found in Ollama.", flush=True)
                else:
                    print(f"[E.D.I.T.H.] Warming up {OLLAMA_MODEL} on GPU...", flush=True)
                    await self.llm.warm_up()
                    print(f"[E.D.I.T.H.] {OLLAMA_MODEL} ready.", flush=True)
                self._llm_ready = True
                await self._maybe_announce_ready()

            asyncio.create_task(_init_llm())

            stop_future = loop.create_future()

            def _stop():
                if not stop_future.done():
                    stop_future.set_result(None)

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, _stop)
                except NotImplementedError:
                    pass

            try:
                await stop_future
            except asyncio.CancelledError:
                pass
            finally:
                self.audio.stop()
                if self.tts:
                    self.tts.stop()
                await self.llm.close()


if __name__ == "__main__":
    try:
        asyncio.run(EdithServer().run())
    except KeyboardInterrupt:
        pass
