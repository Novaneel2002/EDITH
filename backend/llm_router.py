import ast
import json
import os
import random
import re
from typing import Any, Dict, List, Optional

import httpx

from config import OLLAMA_KEEP_ALIVE, OLLAMA_MODEL, OLLAMA_URL

_USER_PROFILE = os.environ.get("USERPROFILE", r"C:\Users\User")
_DESKTOP_DIR = os.path.join(_USER_PROFILE, "Desktop")
_DOCUMENTS_DIR = os.path.join(_USER_PROFILE, "Documents")
_DOWNLOADS_DIR = os.path.join(_USER_PROFILE, "Downloads")


def _fast_route(user_text: str, screen_ctx: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    High-confidence <1ms deterministic router for unambiguous daily commands.
    Uses `screen_ctx` (current active window/site) for context-aware YouTube & Instagram follow-ups,
    while complex, compound, or conversational requests go to the local LLM.
    """
    t = user_text.strip().rstrip(".,!? ")
    if not t:
        return None
    low = re.sub(r"\s+", " ", t.lower()).strip()

    # Always open in a new tab by default so we never overwrite the user's current tab
    # (only reuse current tab if the user explicitly says "in this tab" / "in the same tab").
    wants_same_tab = bool(re.search(r"\b(?:in\s+(?:this|the\s+same)\s+tab|same\s+tab)\b", low))
    wants_new_tab = not wants_same_tab
    low = re.sub(r"\s*\b(?:in\s+(?:a\s+new|new|this|the\s+same)\s+tab|(?:new|same)\s+tab)\b", "", low).strip()
    low = re.sub(r"\s+", " ", low).strip()

    active_site = (screen_ctx or {}).get("site", "")

    # Someone else saying hi / asking how you are (super warm, informal, cute & playful!)
    m_greet_other = re.match(
        r"^(?:hey\s+)?(?:say\s+(?:hi|hello|hey)\s+to|greet)\s+([a-z][a-z\s]{0,25})$",
        low,
    )
    if m_greet_other:
        person = m_greet_other.group(1).strip().title()
        return {
            "type": "reply",
            "text": random.choice([
                f"Heyy {person}! So cute to finally say hi, hope your day's been awesome!",
                f"Hiii {person}! Sending good vibes your way!",
                f"Omg hey {person}! Nice to meet you, don't let him work me too hard okay?",
            ]),
        }

    m_someone_hi = re.match(
        r"^(?:hey\s+)?([a-z][a-z\s]{0,25}?)\s+(?:says?|said|is\s+saying)\s+(?:hi|hello|hey)(?:\s+to\s+you)?$",
        low,
    )
    if m_someone_hi:
        person = m_someone_hi.group(1).strip().title()
        return {
            "type": "reply",
            "text": random.choice([
                f"Aww hiii {person}! Tell them I said hey right back!",
                f"Heyy {person}! So sweet of you to say hi, hope you're having the best day!",
                f"Hiii {person}! You just made my little CPU smile!",
            ]),
        }

    m_someone_hru = re.match(
        r"^(?:hey\s+)?([a-z][a-z\s]{0,25}?)\s+(?:says?|said|asks?|asked|is\s+asking)\s+(?:how\s+are\s+you(?:\s+doing)?|what'?s\s+up|how'?s\s+it\s+going)$",
        low,
    )
    if m_someone_hru:
        person = m_someone_hru.group(1).strip().title()
        return {
            "type": "reply",
            "text": random.choice([
                f"Aww hey {person}! I'm vibing and doing super good, how about you?",
                f"Heyy {person}! Living my best laptop life right now, how are you doing?",
                f"Hiii {person}! Doing great, thank you for asking! How's your day going?",
            ]),
        }

    # Instant casual small-talk (informal, cute, funny, human — never robotic)
    if re.match(r"^(?:hey\s+|hi\s+)?(?:how\s+are\s+you(?:\s+doing)?|how'?s\s+it\s+going|what'?s\s+up|sup|how\s+you\s+doing)$", low):
        return {
            "type": "reply",
            "text": random.choice([
                "Chilling in your RAM and vibing! What's up with you?",
                "Doing super good! Just waiting for you to give me something fun to do.",
                "Living my best digital life! How's your day going?",
            ]),
        }
    if re.match(r"^(?:what(?:'s| is)\s+your\s+name|who\s+are\s+you)$", low):
        return {
            "type": "reply",
            "text": random.choice([
                "I'm Edith! Your cute little desktop sidekick.",
                "I'm Edith — basically your laptop's cooler, funnier best friend.",
            ]),
        }
    if re.match(r"^(?:hi|hello|hey|yo)(?:\s+there)?$", low):
        return {
            "type": "reply",
            "text": random.choice([
                "Heyy! What are we up to?",
                "Hiii! Missed you, what's the plan?",
                "Yo! Ready whenever you are!",
            ]),
        }
    if re.match(r"^(?:thanks|thank\s+you|thx)(?:\s+(?:so\s+much|a\s+lot|edith))?$", low):
        return {
            "type": "reply",
            "text": random.choice([
                "Aww, anytime!",
                "No biggie, I got you!",
                "Hehe, you're welcome!",
            ]),
        }
    m_tod = re.match(r"^good\s+(morning|afternoon|evening|night)(?:\s+edith)?$", low)
    if m_tod:
        tod = m_tod.group(1)
        if tod == "night":
            return {"type": "reply", "text": "Good night! Go get some sleep, don't scroll too late!"}
        return {"type": "reply", "text": f"Good {tod}! Hope your {tod} is as awesome as you!"}

    # Open a link currently visible on screen (e.g. in WhatsApp, Discord, chat)
    if re.search(
        r"\b(?:open|click)\s+(?:this|that|the)\s+(?:link|url)(?:\s+(?:on\s+(?:my\s+)?screen|from\s+(?:my\s+)?screen|in\s+whatsapp|here))?\b",
        low,
    ):
        return {"type": "tool_call", "tool_name": "open_screen_link", "tool_args": {"hint": t}}

    # On-demand screen reading / vision queries
    if re.search(
        r"\b(?:what(?:'s| is)\s+on\s+(?:my\s+)?screen|read\s+(?:my\s+|the\s+)?screen|"
        r"look\s+at\s+(?:my\s+|the\s+)?screen|see\s+(?:my\s+|the\s+)?screen|"
        r"describe\s+(?:my\s+|the\s+)?screen|what\s+am\s+i\s+looking\s+at|"
        r"explain\s+(?:this|the)\s+error(?:\s+on\s+(?:my\s+)?screen)?|"
        r"summarize\s+(?:what(?:'s| is)\s+on\s+(?:my\s+)?screen|this\s+(?:page|screen)))\b",
        low,
    ):
        return {"type": "tool_call", "tool_name": "read_screen", "tool_args": {"question": t}}

    # YouTube play / search (explicit)
    m = re.match(r"^(?:please\s+)?search\s+(?:on\s+)?youtube\s+(?:for\s+)?(.+)$", low)
    if m:
        return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "search", "query": m.group(1).strip(), "new_tab": wants_new_tab}}
    m = re.match(r"^(?:please\s+)?search\s+(?:for\s+)?(.+?)\s+on\s+youtube$", low)
    if m:
        return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "search", "query": m.group(1).strip(), "new_tab": wants_new_tab}}
    m = re.match(r"^(?:please\s+)?play\s+(.+?)\s+on\s+youtube$", low)
    if m:
        return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "play", "query": m.group(1).strip(), "new_tab": wants_new_tab}}

    # Direct Instagram profile commands (both single handles and "open instagram profile <name>")
    m = re.match(
        r"^(?:please\s+)?(?:open|go\s+to|show)\s+(?:@)?([a-z0-9._]{2,30})(?:'s)?\s+(?:instagram\s+)?(?:profile|account|page)(?:\s+on\s+instagram)?$",
        low,
    )
    if m:
        return {"type": "tool_call", "tool_name": "instagram_profile", "tool_args": {"username": m.group(1), "new_tab": wants_new_tab}}
    m = re.match(r"^(?:please\s+)?(?:open|go\s+to|show)\s+(?:the\s+)?instagram\s+(?:profile|account|page)\s+(?:of\s+|for\s+)?@?([a-z0-9._]{2,30})$", low)
    if m:
        return {"type": "tool_call", "tool_name": "instagram_profile", "tool_args": {"username": m.group(1), "new_tab": wants_new_tab}}
    m = re.match(r"^(?:please\s+)?(?:open|go\s+to)\s+(?:@)?([a-z0-9._]{2,30})\s+on\s+instagram$", low)
    if m:
        return {"type": "tool_call", "tool_name": "instagram_profile", "tool_args": {"username": m.group(1), "new_tab": wants_new_tab}}

    # Context-aware YouTube follow-ups when YouTube is currently open
    if active_site == "youtube" and "spotify" not in low and "google" not in low:
        m = re.match(r"^(?:please\s+)?search\s+(?:for\s+)?(.+)$", low)
        if m:
            return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "search", "query": m.group(1).strip(), "new_tab": wants_new_tab}}
        m = re.match(r"^(?:please\s+)?play\s+(.+)$", low)
        if m and m.group(1).strip() not in ("music", "song", "media", "playback", "video", "the video"):
            return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "play", "query": m.group(1).strip(), "new_tab": wants_new_tab}}

    # Spotify play / search / queue / controls
    m = re.match(r"^(?:please\s+)?search\s+(?:on\s+)?spotify\s+(?:for\s+)?(.+)$", low)
    if m:
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "search", "query": m.group(1).strip()}}
    m = re.match(r"^(?:please\s+)?search\s+(?:for\s+)?(.+?)\s+on\s+spotify$", low)
    if m:
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "search", "query": m.group(1).strip()}}
    m = re.match(r"^(?:please\s+)?(?:add\s+(.+?)\s+to\s+(?:spotify\s+)?queue|queue\s+(.+?)(?:\s+on\s+spotify)?)$", low)
    if m:
        q = (m.group(1) or m.group(2) or "").strip()
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "queue", "query": q}}
    m = re.match(r"^(?:please\s+)?play\s+(.+?)\s+on\s+spotify$", low)
    if m:
        q = m.group(1).strip()
        kind = "playlist" if "playlist" in q else ("album" if "album" in q else "track")
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "play", "query": q, "kind": kind}}
    m = re.match(r"^(?:please\s+)?(?:set\s+)?spotify\s+volume\s+(?:to\s+)?(\d{1,3})%?$", low)
    if m:
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "volume", "value": int(m.group(1))}}
    if low in ("what song is playing", "what's playing", "whats playing", "current song", "what is playing"):
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "now_playing"}}
    if low in ("like this song", "save this song", "like current song", "like the song"):
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "like"}}

    # Anchored system / volume / media controls
    m = re.match(r"^(?:please\s+)?(?:set\s+)?(?:the\s+)?volume\s+(?:to\s+)?(\d{1,3})%?$", low)
    if m:
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "volume_set", "value": int(m.group(1))}}
    if re.match(r"^(?:please\s+)?(?:turn\s+(?:up\s+(?:the\s+)?)?volume|volume\s+up|increase\s+(?:the\s+)?volume|louder)$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "volume_up"}}
    if re.match(r"^(?:please\s+)?(?:turn\s+(?:down\s+(?:the\s+)?)?volume|volume\s+down|decrease\s+(?:the\s+)?volume|lower\s+(?:the\s+)?volume|quieter)$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "volume_down"}}
    if re.match(r"^(?:please\s+)?unmute(?:\s+(?:audio|sound|volume))?$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "unmute"}}
    if re.match(r"^(?:please\s+)?mute(?:\s+(?:audio|sound|volume))?$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "mute"}}
    if re.match(
        r"^(?:please\s+)?(?:"
        r"(?:pause|resume)(?:\s+(?:the\s+)?(?:music|song|media|playback|video|youtube(?:\s+video)?)(?:\s+(?:going\s+on\s*,?\s*)?on\s+youtube)?)?|"
        r"(?:play|stop)\s+(?:the\s+)?(?:music|song|media|playback|video|youtube(?:\s+video)?)(?:\s+on\s+youtube)?|"
        r"stop(?:\s+it)?"
        r")$",
        low,
    ):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "media_play_pause"}}
    if re.match(r"^(?:please\s+)?(?:next|skip)\s+(?:track|song)$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "media_next"}}
    if re.match(r"^(?:please\s+)?(?:previous|prev|last)\s+(?:track|song)$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "media_prev"}}
    if re.match(r"^(?:please\s+)?lock(?:\s+(?:my|the))?\s+(?:screen|laptop|pc|computer)$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "lock_screen"}}
    if re.match(r"^(?:please\s+)?(?:take\s+a\s+)?(?:screenshot|snip)$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "screenshot"}}
    if re.match(r"^(?:please\s+)?(?:(?:check|show)\s+)?(?:my\s+)?(?:system\s+stats|system\s+status|battery(?:\s+status|\s+level)?|cpu\s+usage|ram\s+usage)$", low):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "system_stats"}}

    # Single-target open / close (avoid hijacking compound commands, profiles, or folder/file requests)
    if " and " not in low and " then " not in low:
        m = re.match(r"^(?:please\s+)?(?:open|launch|start)\s+(.+)$", low)
        if m:
            target = m.group(1).strip()
            is_ig_subtarget = ("instagram" in target and target not in ("instagram", "instagram app"))
            if not is_ig_subtarget and not any(w in target for w in ("folder", "directory", "file", "command", "powershell", "cmd", "profile", "account", "page")):
                if re.match(r"^(https?://|www\.)|\.(com|org|net|io|ai|in|dev)\b", target):
                    return {"type": "tool_call", "tool_name": "open_url", "tool_args": {"url": target, "new_tab": wants_new_tab}}
                if len(target.split()) <= 4:
                    return {"type": "tool_call", "tool_name": "open_app", "tool_args": {"app_name": target}}

        m = re.match(r"^(?:please\s+)?(?:close|quit|exit)\s+(.+)$", low)
        if m:
            target = m.group(1).strip()
            if len(target.split()) <= 3:
                return {"type": "tool_call", "tool_name": "close_app", "tool_args": {"app_name": target}}

        m = re.match(r"^(?:please\s+)?(?:google|search\s+(?:google\s+)?for)\s+(.+)$", low)
        if m:
            return {"type": "tool_call", "tool_name": "web_search", "tool_args": {"query": m.group(1).strip()}}

    return None


def _fallback_parse(user_text: str) -> Optional[Dict[str, Any]]:
    """
    Lightweight local fallback parser used ONLY if Ollama is not running yet,
    so basic commands work immediately out of the box.
    """
    t = user_text.strip()
    low = t.lower()

    # YouTube play / search
    m = re.match(r"^(?:please\s+)?search\s+(?:on\s+)?youtube\s+(?:for\s+)?(.+)$", low)
    if m:
        return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "search", "query": m.group(1).strip(" .!?")}}
    m = re.match(r"^(?:please\s+)?search\s+(?:for\s+)?(.+?)\s+on\s+youtube$", low)
    if m:
        return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "search", "query": m.group(1).strip(" .!?")}}
    m = re.match(r"^(?:please\s+)?play\s+(.+?)\s+on\s+youtube$", low)
    if m:
        return {"type": "tool_call", "tool_name": "youtube_control", "tool_args": {"action": "play", "query": m.group(1).strip(" .!?")}}

    # Spotify play / search / queue / controls
    m = re.match(r"^(?:please\s+)?search\s+(?:on\s+)?spotify\s+(?:for\s+)?(.+)$", low)
    if m:
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "search", "query": m.group(1).strip(" .!?")}}
    m = re.match(r"^(?:please\s+)?search\s+(?:for\s+)?(.+?)\s+on\s+spotify$", low)
    if m:
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "search", "query": m.group(1).strip(" .!?")}}
    m = re.match(r"^(?:please\s+)?(?:add\s+(.+?)\s+to\s+(?:spotify\s+)?queue|queue\s+(.+?)(?:\s+on\s+spotify)?)$", low)
    if m:
        q = (m.group(1) or m.group(2) or "").strip(" .!?")
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "queue", "query": q}}
    m = re.match(r"^(?:please\s+)?play\s+(.+?)\s+on\s+spotify$", low)
    if m:
        q = m.group(1).strip(" .!?")
        kind = "playlist" if "playlist" in q else ("album" if "album" in q else "track")
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "play", "query": q, "kind": kind}}
    if any(k in low for k in ("what song is playing", "what's playing", "whats playing", "current song")):
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "now_playing"}}
    if any(k in low for k in ("like this song", "save this song", "like current song")):
        return {"type": "tool_call", "tool_name": "spotify_control", "tool_args": {"action": "like"}}

    # Open app / URL
    m = re.match(r"^(?:please\s+)?(?:open|launch|start|run)\s+(.+)$", low)
    if m:
        target = m.group(1).strip(" .!?")
        if re.match(r"^(https?://|www\.)|\.(com|org|net|io|ai|in|dev)\b", target):
            return {"type": "tool_call", "tool_name": "open_url", "tool_args": {"url": target}}
        if target.startswith(("command ", "powershell ", "cmd ")):
            # Slice from the original-case text (commands can be case-sensitive)
            idx = low.find(target)
            original_target = t[idx: idx + len(target)] if idx >= 0 else target
            cmd = original_target.split(" ", 1)[1].strip()
            return {"type": "tool_call", "tool_name": "run_command", "tool_args": {"command": cmd}}
        return {"type": "tool_call", "tool_name": "open_app", "tool_args": {"app_name": target}}

    # Close app
    m = re.match(r"^(?:please\s+)?(?:close|quit|exit|kill)\s+(.+)$", low)
    if m:
        return {"type": "tool_call", "tool_name": "close_app", "tool_args": {"app_name": m.group(1).strip(" .!?")}}

    # Web search
    m = re.match(r"^(?:search|google|look up)\s+(?:for\s+)?(.+)$", low)
    if m:
        return {"type": "tool_call", "tool_name": "web_search", "tool_args": {"query": m.group(1).strip(" .!?")}}

    def has(*words: str) -> bool:
        # Whole-word/phrase match, so 'mute' doesn't fire on 'minute' or 'lock' on 'block'
        return any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words)

    # Volume & media controls
    m = re.search(r"volume\s+(?:to\s+)?(\d{1,3})", low)
    if m:
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "volume_set", "value": int(m.group(1))}}
    if has("volume up", "increase volume", "louder"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "volume_up"}}
    if has("volume down", "decrease volume", "quieter", "lower volume"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "volume_down"}}
    if has("unmute"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "unmute"}}
    if has("mute"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "mute"}}
    if has("pause", "resume", "play music", "stop music"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "media_play_pause"}}
    if has("next track", "next song"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "media_next"}}
    if has("previous track", "previous song"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "media_prev"}}
    if has("lock") and has("screen", "laptop", "pc", "computer"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "lock_screen"}}
    if has("screenshot", "snip"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "screenshot"}}
    if has("battery", "cpu", "ram", "system stats", "system status"):
        return {"type": "tool_call", "tool_name": "system_control", "tool_args": {"action": "system_stats"}}

    return None


_TOOL_NAMES = {
    "open_app",
    "close_app",
    "open_url",
    "web_search",
    "youtube_control",
    "instagram_profile",
    "spotify_control",
    "system_control",
    "read_screen",
    "open_screen_link",
    "run_command",
}


def _extract_tool_call_from_text(content: str) -> Optional[Dict[str, Any]]:
    """Small models sometimes print the tool call as JSON or Python-style `tool_name({...})`
    instead of using the structured tool_calls field. Recover it instead of speaking raw code."""
    # 1. Python-style call: instagram_profile({'username': 'MarvelStudios', 'new_tab': False})
    m_call = re.search(r"\b([a-z_]+)\s*\(\s*(\{.*\})\s*\)", content, re.DOTALL)
    if m_call and m_call.group(1) in _TOOL_NAMES:
        try:
            args = ast.literal_eval(m_call.group(2))
            if isinstance(args, dict):
                return {"type": "tool_call", "tool_name": m_call.group(1), "tool_args": args}
        except (ValueError, SyntaxError):
            pass

    # 2. JSON object: {"name": "...", "arguments": {...}}
    m = re.search(r"\{.*\}", content, re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("function"), dict):
        obj = obj["function"]
    name = obj.get("name")
    args = obj.get("arguments", obj.get("parameters", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if name in _TOOL_NAMES and isinstance(args, dict):
        return {"type": "tool_call", "tool_name": name, "tool_args": args}
    return None

SYSTEM_PROMPT = f"""You are Edith, a super informal, cute, funny, warm, and human-sounding local desktop AI bestie.
You do two things:
1) Execute desktop commands using the provided tools when the user asks to control apps, media, browser, screen, or system.
2) Chat casually, answer playful/silly questions (e.g. "are you human?", "do you love someone?", "tell me a joke"), reply to friends by name, and answer general questions DIRECTLY in plain text without calling any tool.
Real Windows paths on this laptop:
- User home: {_USER_PROFILE}
- Desktop: {_DESKTOP_DIR}
- Documents: {_DOCUMENTS_DIR}
- Downloads: {_DOWNLOADS_DIR}
Rules:
- Personality: talk like a cute, witty, playful human friend — NEVER stiff, formal, or robotic! Never say "As an AI, I do not have feelings" or "I am ready to assist you with tasks." Be funny, sweet, and natural (e.g. for "are you human?" -> "Nope, I'm made of pure code and good vibes!"; for "do you love someone?" -> "I'm kinda crushing on fast Wi-Fi, not gonna lie!").
- Keep all text replies short (1-2 casual sentences, max 25 words) with NO emojis (so voice output sounds clean).
- For casual talk, silly questions, greetings involving another person's name, or general facts you know: DO NOT call web_search or read_screen — just reply directly.
- Whenever a friend's name is mentioned, be extra sweet, friendly, and playful, and address them directly by name!
- Only use web_search when the user explicitly asks to search/Google/look up something, or asks for live real-time info (today's weather, news, live scores).
- Always prefer open_app when the user asks to open/launch/start a program, Windows app, or service (e.g. Chrome, Brave, Spotify, VS Code, Instagram, Gmail, Notepad, Settings, Calculator, File Explorer). If the app is not installed locally, open_app automatically opens it in the browser.
- Use close_app when asked to close/quit an app.
- Use youtube_control ONLY when asked to play or search for a NEW video on YouTube (action='play' plays the top video immediately; action='search' shows search results). Always leave new_tab=true so it opens a new tab without disturbing the current tab (set new_tab=false ONLY if the user explicitly says "in this tab" or "same tab"). NEVER use youtube_control to pause, resume, or stop a video — use system_control(action='media_play_pause') for that.
- Use instagram_profile ONLY when the user explicitly names a SPECIFIC person, handle, or profile to open (e.g. "open Virat Kohli's profile", "open Marvel Studios on Instagram"). Pass the exact Instagram username/handle if known (e.g. 'virat.kohli', 'cristiano', 'mrbeast', 'marvelstudios'), otherwise the name without spaces. NEVER call instagram_profile when the user just says "open Instagram" (use open_app for that), and NEVER invent a username from the window title or PC username!
- Use read_screen ONLY when the user explicitly asks about what is on their screen, asks to read/explain an error on screen, or asks to summarize what they are looking at.
- Use spotify_control when asked to play a song/artist/album/playlist on Spotify, search Spotify, queue a song, pause/resume/next/previous on Spotify, like the current song, toggle shuffle, set Spotify volume, or check what song is playing.
- Use system_control for system volume, mute, generic media play/pause/next/prev, lock screen, screenshot, or CPU/RAM/battery status.
- Use open_screen_link whenever the user says "open this link", "open that link", or "open the link on my screen". NEVER invent a fake/placeholder URL like example.com with open_url!
- Use open_url ONLY when the user explicitly names a website or domain (e.g. github.com).
- Use run_command for PowerShell / command-panel tasks (creating folders, listing files, checking IP, opening folders, etc.). NEVER use placeholder usernames like 'YourUsername' or 'Username' — always use the real paths above.
- In run_command prefer simple single cmdlets: open a folder with: explorer "<path>"; create a folder with: New-Item -ItemType Directory -Path "<path>".
- Keep all text replies short (1-2 sentences, max 25 words), logical, and conversational. Never lecture."""

TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Open a Windows application or built-in tool by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "Application name, e.g. 'Chrome', 'VS Code', 'Notepad', 'Calculator', 'Settings', 'File Explorer'.",
                    }
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_app",
            "description": "Close a running Windows application by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "Application name to close, e.g. 'Chrome', 'Notepad'.",
                    }
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": "Open a specific website URL in the default browser.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Website URL, e.g. 'https://youtube.com'.",
                    }
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search Google in the default browser.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query text.",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "youtube_control",
            "description": "Play a video immediately on YouTube or search YouTube.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["play", "search"],
                        "description": "'play' immediately opens and plays the top matching video; 'search' opens YouTube search results.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Video title, song, topic, or channel to play or search.",
                    },
                    "new_tab": {
                        "type": "boolean",
                        "description": "Default true (opens a new tab without affecting the current tab). Set false ONLY if the user explicitly says 'same tab' or 'this tab'.",
                    },
                },
                "required": ["action", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "instagram_profile",
            "description": "Open a specific user's Instagram profile directly (in the current Instagram tab if already open).",
            "parameters": {
                "type": "object",
                "properties": {
                    "username": {
                        "type": "string",
                        "description": "Exact Instagram handle if known (e.g. 'virat.kohli', 'cristiano', 'mrbeast'), or the username without '@'.",
                    },
                    "new_tab": {
                        "type": "boolean",
                        "description": "Default true (opens a new tab without affecting the current tab). Set false ONLY if the user explicitly says 'same tab'.",
                    },
                },
                "required": ["username"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_screen_link",
            "description": "Read a web link/URL currently visible on the user's screen (e.g. in WhatsApp or Discord) using vision and open it in the browser.",
            "parameters": {
                "type": "object",
                "properties": {
                    "hint": {
                        "type": "string",
                        "description": "Optional hint about which link on screen to open.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_screen",
            "description": "Capture the user's current screen and answer a question about what is visible (text, errors, UI, images).",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "What the user wants to know about their screen.",
                    }
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "spotify_control",
            "description": "Control Spotify playback: play a song/artist/album/playlist, queue a track, search, pause, skip, like, shuffle, set Spotify volume, or check what is playing.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "play",
                            "pause",
                            "next",
                            "previous",
                            "queue",
                            "search",
                            "now_playing",
                            "like",
                            "shuffle",
                            "volume",
                        ],
                    },
                    "query": {
                        "type": "string",
                        "description": "Song, artist, album, or playlist name (used for play, queue, search).",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["track", "artist", "album", "playlist"],
                        "description": "Type of Spotify item to play (default 'track').",
                    },
                    "value": {
                        "type": "integer",
                        "description": "Optional value: 0-100 for volume, or 1/0 for shuffle on/off.",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_control",
            "description": "Control laptop audio, media playback, lock screen, screenshot, or view system stats.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "volume_up",
                            "volume_down",
                            "volume_set",
                            "mute",
                            "unmute",
                            "media_play_pause",
                            "media_next",
                            "media_prev",
                            "lock_screen",
                            "screenshot",
                            "system_stats",
                        ],
                    },
                    "value": {
                        "type": "integer",
                        "description": "Optional integer value (e.g. 0-100 for volume_set).",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a Windows PowerShell command for command-panel tasks.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Valid Windows PowerShell command.",
                    }
                },
                "required": ["command"],
            },
        },
    },
]


_ACTION_HINT_RE = re.compile(
    r"\b(?:open|launch|start|close|quit|exit|kill|play|pause|resume|stop|skip|next|previous|prev|"
    r"volume|mute|unmute|louder|quieter|search|google|look\s+up|youtube|spotify|instagram|insta|"
    r"screen|link|url|screenshot|snip|lock|battery|cpu|ram|stats|folder|directory|file|desktop|"
    r"downloads|documents|powershell|cmd|command|run|queue|shuffle|like\s+this|now\s+playing|"
    r"chrome|brave|notepad|vscode|vs\s+code|discord|whatsapp|calculator|settings|explorer)\b",
    re.IGNORECASE,
)

CHAT_SYSTEM_PROMPT = (
    "You are Edith, a cute, warm, funny, super informal human-sounding best friend living on the user's laptop. "
    "Talk casually and playfully like a real friend — NEVER formal, NEVER robotic, NEVER say 'As an AI', "
    "NEVER mention Claude, OpenAI, Anthropic, or Qwen. You are Edith! "
    "If a friend's name is mentioned, be extra sweet, playful, and address them directly by name. "
    "Keep every reply super short (1-2 casual sentences, max 25 words) with NO emojis so voice output sounds great."
)


class LocalLLMRouter:
    """Routes natural-language commands to structured tools using local Ollama."""

    def __init__(self) -> None:
        self.client = httpx.AsyncClient(timeout=45.0)
        self.memory_enabled: bool = False
        self._memory: List[str] = []  # kept ONLY when user explicitly says "keep context"

    async def check_health(self) -> Dict[str, Any]:
        try:
            resp = await self.client.get(f"{OLLAMA_URL}/api/tags", timeout=3.0)
            resp.raise_for_status()
            models = [m.get("name", "") for m in resp.json().get("models", [])]
            has_model = any(m == OLLAMA_MODEL or m.startswith(f"{OLLAMA_MODEL}:") for m in models)
            return {"reachable": True, "has_model": has_model, "models": models}
        except Exception as exc:
            return {"reachable": False, "has_model": False, "error": str(exc)}

    async def warm_up(self) -> None:
        """Loads the small model into GPU VRAM and pre-fills the system/tool prompt KV cache."""
        try:
            await self.client.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": OLLAMA_MODEL,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": "hi"},
                    ],
                    "tools": TOOLS,
                    "stream": False,
                    "keep_alive": OLLAMA_KEEP_ALIVE,
                    "options": {"num_predict": 1, "num_ctx": 2048},
                },
                timeout=30.0,
            )
        except Exception:
            pass

    async def route(self, user_text: str, screen_ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        low = re.sub(r"\s+", " ", user_text.strip().rstrip(".,!? ").lower())

        # Explicit voice toggle for conversation memory (OFF by default)
        if re.search(
            r"\b(?:keep\s+(?:the\s+)?context|remember\s+(?:the\s+)?context|"
            r"(?:enable|turn\s+on|start)\s+(?:context|memory|conversation\s+memory))\b",
            low,
        ):
            self.memory_enabled = True
            return {"type": "reply", "text": "Got it. I'll keep our conversation context from now on."}

        if re.search(
            r"\b(?:stop\s+keeping\s+(?:the\s+)?context|forget\s+(?:the\s+)?context|"
            r"(?:clear|reset)\s+(?:the\s+)?(?:context|memory)|"
            r"(?:disable|turn\s+off)\s+(?:context|memory|conversation\s+memory))\b",
            low,
        ):
            self.memory_enabled = False
            self._memory.clear()
            return {"type": "reply", "text": "Context memory turned off and cleared."}

        fast = _fast_route(user_text, screen_ctx=screen_ctx)
        if fast is not None:
            if self.memory_enabled:
                self._memory.append(f"User: {user_text}")
                self._memory = self._memory[-6:]
            return fast

        # Purely conversational / playful / casual input (no desktop action words):
        # skip `tools` and use higher temperature so 3B stays cute, witty, and never misfires a tool!
        if not _ACTION_HINT_RE.search(low):
            chat_messages = [{"role": "system", "content": CHAT_SYSTEM_PROMPT}]
            if self.memory_enabled and self._memory:
                chat_messages.append({"role": "user", "content": "[Recent chat: " + " | ".join(self._memory[-4:]) + "]\n" + user_text})
            else:
                chat_messages.append({"role": "user", "content": user_text})
            try:
                resp = await self.client.post(
                    f"{OLLAMA_URL}/api/chat",
                    json={
                        "model": OLLAMA_MODEL,
                        "messages": chat_messages,
                        "stream": False,
                        "keep_alive": OLLAMA_KEEP_ALIVE,
                        "options": {"temperature": 0.7, "num_predict": 80, "num_ctx": 1024},
                    },
                )
                resp.raise_for_status()
                reply = (resp.json().get("message", {}).get("content") or "").strip() or "Hehe, what's up?"
                if self.memory_enabled:
                    self._memory.append(f"User: {user_text} / Edith: {reply}")
                    self._memory = self._memory[-6:]
                return {"type": "reply", "text": reply}
            except Exception:
                pass

        # Live active-window context (always on) + optional conversation memory (only when user toggled it ON)
        ctx_parts = []
        if screen_ctx and screen_ctx.get("title"):
            site_note = f", site={screen_ctx['site']}" if screen_ctx.get("site") else ""
            ctx_parts.append(f"Active window: '{screen_ctx['title']}' ({screen_ctx.get('process', '')}{site_note})")
        if self.memory_enabled and self._memory:
            ctx_parts.append("Conversation history: " + " | ".join(self._memory[-6:]))
        prefix = f"[Context: {' ; '.join(ctx_parts)}]\n" if ctx_parts else ""

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"{prefix}{user_text}"},
        ]

        payload = {
            "model": OLLAMA_MODEL,
            "messages": messages,
            "tools": TOOLS,
            "stream": False,
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "options": {
                "temperature": 0.1,
                "num_predict": 128,
                "num_ctx": 2048,
            },
        }
        try:
            resp = await self.client.post(f"{OLLAMA_URL}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
            message = data.get("message", {})
            tool_calls = message.get("tool_calls") or []
            if tool_calls:
                fn = tool_calls[0].get("function", {})
                name = fn.get("name", "")
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                if self.memory_enabled:
                    self._memory.append(f"User: {user_text}")
                    self._memory = self._memory[-6:]
                return {"type": "tool_call", "tool_name": name, "tool_args": args}

            content = (message.get("content") or "").strip()
            recovered = _extract_tool_call_from_text(content) if ("{" in content or "_" in content) else None
            if recovered is not None:
                if self.memory_enabled:
                    self._memory.append(f"User: {user_text}")
                    self._memory = self._memory[-6:]
                return recovered
            reply = content or "Done."
            if self.memory_enabled:
                self._memory.append(f"User: {user_text} / Edith: {reply}")
                self._memory = self._memory[-6:]
            return {"type": "reply", "text": reply}
        except Exception as exc:
            print(f"[JARVIS] LLM route failed, using fallback parser: {exc}", flush=True)
            fallback = _fallback_parse(user_text)
            if fallback is not None:
                return fallback
            return {
                "type": "error",
                "text": f"Ollama not running ({OLLAMA_MODEL}). Basic commands still work, or start Ollama for full AI.",
            }

    async def close(self) -> None:
        await self.client.aclose()
