import ctypes
from ctypes import wintypes
import os
import re
import subprocess
import threading
import urllib.parse
import webbrowser
from typing import Any, Dict, Optional, Tuple

import psutil

from app_index import AppIndex
from config import DANGEROUS_COMMAND_PATTERNS, SAFE_COMMANDS
from media_controller import SpotifyController, YouTubeController
from screen_context import analyze_screen, extract_and_open_screen_link, navigate_in_tab
from user_profile import get_my_profile_url, resolve_contact_handle
from web_answer import answer_from_web

# Windows virtual key codes for media & volume fallback
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3


def _send_vk(vk_code: int, repeat: int = 1) -> None:
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for _ in range(max(1, repeat)):
        user32.keybd_event(vk_code, 0, 0, 0)
        user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)


def _get_endpoint_volume():
    """Returns IAudioEndpointVolume for the default speakers (supports old + new pycaw APIs)."""
    from ctypes import POINTER, cast
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    devices = AudioUtilities.GetSpeakers()
    # pycaw >= 2024.x returns an AudioDevice wrapper exposing .EndpointVolume
    endpoint = getattr(devices, "EndpointVolume", None)
    if endpoint is not None:
        return endpoint
    interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(interface, POINTER(IAudioEndpointVolume))


def _set_volume_percent(percent: int) -> bool:
    """Sets master speaker volume (0-100) using pycaw if available."""
    try:
        from comtypes import CoInitialize, CoUninitialize

        CoInitialize()
        try:
            volume = _get_endpoint_volume()
            clamped = max(0, min(100, int(percent)))
            volume.SetMasterVolumeLevelScalar(clamped / 100.0, None)
            return True
        finally:
            CoUninitialize()
    except Exception:
        return False


def _set_mute(mute: bool) -> bool:
    try:
        from comtypes import CoInitialize, CoUninitialize

        CoInitialize()
        try:
            volume = _get_endpoint_volume()
            volume.SetMute(1 if mute else 0, None)
            return True
        finally:
            CoUninitialize()
    except Exception:
        return False


def is_dangerous_command(command: str) -> bool:
    return any(p.search(command) for p in DANGEROUS_COMMAND_PATTERNS)


# Statement / pipeline / sub-expression / script-block boundaries
_SEGMENT_SPLIT = re.compile(r"\|\||&&|[|;(){}\r\n]")
# Syntax that can hide or dynamically build code: backtick escapes, .NET static calls,
# method invocations (.Kill(), .Delete()), call operator &, [scriptblock], dot-sourcing
_ADVANCED_SYNTAX = re.compile(
    r"`|::|\.\s*\w+\s*\(|(?<![&\w])&(?!&)|\[scriptblock\]",
    re.IGNORECASE,
)


def needs_confirmation(command: str) -> Tuple[bool, str]:
    """Allowlist check: returns (needs_confirmation, reason).
    A command runs unattended only if every command name in it is in SAFE_COMMANDS."""
    if is_dangerous_command(command):
        return True, "risky command"
    if _ADVANCED_SYNTAX.search(command):
        return True, "advanced PowerShell syntax"

    for seg in _SEGMENT_SPLIT.split(command):
        s = seg.strip()
        if not s:
            continue
        # Variable assignment: `$x = Get-Date` -> check the right-hand side
        m = re.match(r"^\$[\w:]+\s*=\s*(.*)$", s)
        if m:
            s = m.group(1).strip()
            if not s:
                continue
        # Dot-sourcing / running a relative script in command position: `. x.ps1`, `.\x.ps1`
        if re.match(r"^\.(\s|[\\/])", s):
            return True, "runs a script"
        # Segments that start with a value/operator/property access aren't commands
        if s[0] in "$\"'-0123456789.,=+*/!<" or s.startswith("@"):
            continue
        name = s.split()[0].lower().rstrip(",")
        bare = name[:-4] if name.endswith(".exe") else name
        if name not in SAFE_COMMANDS and bare not in SAFE_COMMANDS:
            return True, f"'{name}' is not on the safe list"
        if bare in ("new-item", "ni") and not re.search(r"-(itemtype|type|it)\s+['\"]?directory", s, re.IGNORECASE):
            return True, "New-Item that isn't a folder"
    return False, ""

# Processes that must never be killed by close_app (would crash Windows or E.D.I.T.H. itself)
PROTECTED_PROCESSES = {
    "csrss", "wininit", "winlogon", "lsass", "services", "smss", "svchost",
    "dwm", "system", "registry", "fontdrvhost", "explorer",
    "python", "pythonw", "powershell", "pwsh", "conhost", "ollama",
}


# Known web apps used as automatic browser fallback when an app isn't installed locally
WEB_APP_URLS: Dict[str, Tuple[str, str]] = {
    "instagram": ("Instagram", "https://www.instagram.com"),
    "insta": ("Instagram", "https://www.instagram.com"),
    "youtube": ("YouTube", "https://www.youtube.com"),
    "yt": ("YouTube", "https://www.youtube.com"),
    "youtube music": ("YouTube Music", "https://music.youtube.com"),
    "spotify": ("Spotify Web", "https://open.spotify.com"),
    "gmail": ("Gmail", "https://mail.google.com"),
    "google mail": ("Gmail", "https://mail.google.com"),
    "google": ("Google", "https://www.google.com"),
    "google drive": ("Google Drive", "https://drive.google.com"),
    "drive": ("Google Drive", "https://drive.google.com"),
    "google docs": ("Google Docs", "https://docs.google.com"),
    "google sheets": ("Google Sheets", "https://sheets.google.com"),
    "google maps": ("Google Maps", "https://maps.google.com"),
    "maps": ("Google Maps", "https://maps.google.com"),
    "google calendar": ("Google Calendar", "https://calendar.google.com"),
    "chatgpt": ("ChatGPT", "https://chatgpt.com"),
    "gemini": ("Google Gemini", "https://gemini.google.com"),
    "claude": ("Claude", "https://claude.ai"),
    "twitter": ("X (Twitter)", "https://x.com"),
    "x": ("X", "https://x.com"),
    "facebook": ("Facebook", "https://www.facebook.com"),
    "reddit": ("Reddit", "https://www.reddit.com"),
    "linkedin": ("LinkedIn", "https://www.linkedin.com"),
    "github": ("GitHub", "https://github.com"),
    "netflix": ("Netflix", "https://www.netflix.com"),
    "prime video": ("Prime Video", "https://www.primevideo.com"),
    "amazon prime": ("Prime Video", "https://www.primevideo.com"),
    "hotstar": ("JioHotstar", "https://www.hotstar.com"),
    "disney": ("Disney+", "https://www.disneyplus.com"),
    "twitch": ("Twitch", "https://www.twitch.tv"),
    "whatsapp": ("WhatsApp Web", "https://web.whatsapp.com"),
    "discord": ("Discord Web", "https://discord.com/app"),
    "telegram": ("Telegram Web", "https://web.telegram.org"),
    "notion": ("Notion", "https://www.notion.so"),
    "canva": ("Canva", "https://www.canva.com"),
    "figma": ("Figma", "https://www.figma.com"),
    "amazon": ("Amazon", "https://www.amazon.com"),
    "flipkart": ("Flipkart", "https://www.flipkart.com"),
    "wikipedia": ("Wikipedia", "https://www.wikipedia.org"),
    "pinterest": ("Pinterest", "https://www.pinterest.com"),
    "snapchat": ("Snapchat", "https://web.snapchat.com"),
    "outlook": ("Outlook", "https://outlook.live.com"),
    "soundcloud": ("SoundCloud", "https://soundcloud.com"),
}


class CommandExecutor:
    def __init__(self) -> None:
        self.app_index = AppIndex()
        self.youtube = YouTubeController()
        self.spotify = SpotifyController(
            launch_spotify=lambda: self.open_app("spotify"),
            send_media_key=self._send_media_shortcut,
        )

    def _send_media_shortcut(self, key: str) -> None:
        mapping = {
            "play_pause": VK_MEDIA_PLAY_PAUSE,
            "next": VK_MEDIA_NEXT_TRACK,
            "prev": VK_MEDIA_PREV_TRACK,
        }
        vk = mapping.get(key)
        if vk is not None:
            _send_vk(vk)

    def execute_tool(self, tool_name: str, args: Dict[str, Any], confirmed: bool = False) -> Dict[str, Any]:
        try:
            if tool_name == "open_app":
                return self.open_app(str(args.get("app_name", "")))
            if tool_name == "close_app":
                return self.close_app(str(args.get("app_name", "")))
            if tool_name == "open_url":
                return self.open_url(str(args.get("url", "")), new_tab=bool(args.get("new_tab", True)))
            if tool_name == "web_search":
                return self.web_search(str(args.get("query", "")))
            if tool_name == "youtube_control":
                return self.youtube_control(
                    str(args.get("action", "play")),
                    str(args.get("query", "")),
                    new_tab=bool(args.get("new_tab", True)),
                )
            if tool_name == "instagram_profile":
                return self.instagram_profile(
                    str(args.get("username", "")),
                    new_tab=bool(args.get("new_tab", True)),
                )
            if tool_name == "open_my_profile":
                return self.open_my_profile(
                    str(args.get("platform", "instagram")),
                    new_tab=bool(args.get("new_tab", True)),
                )
            if tool_name == "read_screen":
                return self.read_screen(str(args.get("question", "")))
            if tool_name == "open_screen_link":
                return self.open_screen_link(str(args.get("hint", "")))
            if tool_name == "answer_from_web":
                return self.answer_from_web(str(args.get("question", "")))
            if tool_name == "spotify_control":
                return self.spotify.control(
                    action=str(args.get("action", "play")),
                    query=str(args.get("query", "")),
                    kind=str(args.get("kind", "track")),
                    value=args.get("value"),
                )
            if tool_name == "system_control":
                return self.system_control(
                    str(args.get("action", "")),
                    args.get("value"),
                    confirmed=confirmed,
                )
            if tool_name == "run_command":
                return self.run_command(str(args.get("command", "")), confirmed=confirmed)
            return {
                "ok": False,
                "action_label": "Unknown tool",
                "detail": f"Unsupported action: {tool_name}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "action_label": "Execution error",
                "detail": str(exc),
            }

    def youtube_control(self, action: str, query: str = "", new_tab: bool = True) -> Dict[str, Any]:
        act = (action or "play").strip().lower()
        if act == "search":
            return self.youtube.search(query, new_tab=new_tab)
        return self.youtube.play(query, new_tab=new_tab)

    def open_my_profile(self, platform: str = "instagram", new_tab: bool = True) -> Dict[str, Any]:
        p = (platform or "instagram").strip().lower()
        url = get_my_profile_url(p)
        if not url:
            return {
                "ok": False,
                "action_label": f"No {p.title()} handle saved",
                "detail": f"Add your {p} handle in backend/models/user_profile.json first.",
            }
        if new_tab or not navigate_in_tab(url, target_site=p, new_tab=False):
            webbrowser.open_new_tab(url)
        return {
            "ok": True,
            "action_label": f"Opening your {p.title()} profile",
            "detail": url,
        }

    def instagram_profile(self, username: str, new_tab: bool = True) -> Dict[str, Any]:
        raw = (username or "").strip()
        cleaned = re.sub(r"\b(?:instagram|insta|profile|account|page)\b", "", raw, flags=re.IGNORECASE)
        cleaned = re.sub(r"'s\b", "", cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.strip().lstrip("@").strip(" /.")
        # Check saved contacts in user_profile.json first for exact handle resolution
        saved = resolve_contact_handle(cleaned, "instagram")
        handle = saved if saved else re.sub(r"\s+", "", cleaned).lower()
        if not handle:
            url = "https://www.instagram.com/"
            if new_tab or not navigate_in_tab(url, target_site="instagram", new_tab=False):
                webbrowser.open_new_tab(url)
            return {"ok": True, "action_label": "Opening Instagram...", "detail": url}

        url = f"https://www.instagram.com/{urllib.parse.quote(handle)}/"
        if new_tab or not navigate_in_tab(url, target_site="instagram", new_tab=False):
            webbrowser.open_new_tab(url)
        return {
            "ok": True,
            "action_label": f"Opening @{handle} on Instagram",
            "detail": url,
        }

    def read_screen(self, question: str = "") -> Dict[str, Any]:
        return analyze_screen(question)

    def open_screen_link(self, hint: str = "") -> Dict[str, Any]:
        return extract_and_open_screen_link(hint)

    def answer_from_web(self, question: str = "") -> Dict[str, Any]:
        return answer_from_web(question)

    def open_app(self, app_name: str) -> Dict[str, Any]:
        cleaned = app_name.strip()
        if not cleaned:
            return {"ok": False, "action_label": "No app specified", "detail": ""}

        # 1. Try installed desktop / Start Menu / Microsoft Store apps first
        match = self.app_index.find(cleaned)
        if not match:
            # Refresh index once in case an app was just installed
            self.app_index.refresh()
            match = self.app_index.find(cleaned)

        if not match:
            # 2. Not installed locally -> open known web app directly in default browser
            low = cleaned.lower()
            web_match = WEB_APP_URLS.get(low)
            if not web_match:
                for k, v in WEB_APP_URLS.items():
                    if len(k) >= 3 and re.search(r"\b" + re.escape(k) + r"\b", low):
                        web_match = v
                        break
            if web_match:
                site_name, url = web_match
                webbrowser.open(url)
                return {
                    "ok": True,
                    "action_label": f"Opening {site_name} in browser...",
                    "detail": f"App not installed locally; opened {url}",
                }

            # 3. Unknown app -> search on Google in default browser
            url = f"https://www.google.com/search?q={urllib.parse.quote_plus(cleaned)}"
            webbrowser.open(url)
            return {
                "ok": True,
                "action_label": f"Searching web for {cleaned}...",
                "detail": f"'{cleaned}' not found locally; opened Google search.",
            }

        display_name, target = match
        if target.startswith("shell:AppsFolder\\"):
            subprocess.Popen(
                ["explorer.exe", target],
                shell=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            try:
                os.startfile(target)
            except OSError:
                subprocess.Popen(
                    ["cmd", "/c", "start", "", target],
                    shell=False,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )

        return {
            "ok": True,
            "action_label": f"Opening {display_name}...",
            "detail": f"Launched {display_name}",
        }

    def close_app(self, app_name: str) -> Dict[str, Any]:
        q = app_name.strip().lower()
        if not q:
            return {"ok": False, "action_label": "No app specified", "detail": ""}

        # Map common names to process names
        proc_aliases = {
            "chrome": "chrome.exe",
            "google chrome": "chrome.exe",
            "edge": "msedge.exe",
            "microsoft edge": "msedge.exe",
            "notepad": "notepad.exe",
            "vs code": "code.exe",
            "visual studio code": "code.exe",
            "spotify": "spotify.exe",
            "discord": "discord.exe",
            "calculator": "calculatorapp.exe",
        }
        target = proc_aliases.get(q, q)
        if target.removesuffix(".exe") in PROTECTED_PROCESSES:
            return {
                "ok": False,
                "action_label": f"Refusing to close {app_name.title()}",
                "detail": "That is a protected system/assistant process.",
            }
        own_pids = {os.getpid()}
        try:
            own_pids.update(p.pid for p in psutil.Process().parents())
        except psutil.Error:
            pass
        terminated = 0
        for proc in psutil.process_iter(["name"]):
            try:
                if proc.pid in own_pids:
                    continue
                pname = (proc.info["name"] or "").lower()
                if pname == target or pname.removesuffix(".exe") == target.removesuffix(".exe"):
                    proc.terminate()
                    terminated += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if terminated:
            return {
                "ok": True,
                "action_label": f"Closing {app_name.title()}...",
                "detail": f"Closed {terminated} process(es).",
            }
        return {
            "ok": False,
            "action_label": f"{app_name.title()} is not running",
            "detail": f"No active process matched '{app_name}'.",
        }

    def open_url(self, url: str, new_tab: bool = True) -> Dict[str, Any]:
        u = url.strip()
        if not u:
            return {"ok": False, "action_label": "No URL provided", "detail": ""}
        if not u.startswith(("http://", "https://")):
            u = "https://" + u
        if new_tab or not navigate_in_tab(u, new_tab=False):
            webbrowser.open_new_tab(u)
        return {
            "ok": True,
            "action_label": f"Opening {u}",
            "detail": "Opened in default browser.",
        }

    def web_search(self, query: str) -> Dict[str, Any]:
        q = query.strip()
        if not q:
            return {"ok": False, "action_label": "Empty search query", "detail": ""}
        url = f"https://www.google.com/search?q={urllib.parse.quote_plus(q)}"
        webbrowser.open(url)
        return {
            "ok": True,
            "action_label": f"Searching: {q}",
            "detail": "Opened search results in browser.",
        }

    def system_control(self, action: str, value: Optional[Any] = None, confirmed: bool = False) -> Dict[str, Any]:
        act = action.strip().lower()

        def _int_or(default: int) -> int:
            try:
                return int(float(value)) if value not in (None, "") else default
            except (TypeError, ValueError):
                return default

        if act == "volume_up":
            # Each VK press = 2%; the LLM may pass a percentage, so convert
            steps = max(1, min(_int_or(10) // 2, 25))
            _send_vk(VK_VOLUME_UP, repeat=steps)
            return {"ok": True, "action_label": "Increasing volume", "detail": ""}

        if act == "volume_down":
            steps = max(1, min(_int_or(10) // 2, 25))
            _send_vk(VK_VOLUME_DOWN, repeat=steps)
            return {"ok": True, "action_label": "Decreasing volume", "detail": ""}

        if act == "volume_set":
            if value in (None, ""):
                return {"ok": False, "action_label": "No volume level given", "detail": "Say e.g. 'set volume to 40'."}
            pct = max(0, min(100, _int_or(50)))
            if _set_volume_percent(pct):
                return {"ok": True, "action_label": f"Volume set to {pct}%", "detail": ""}
            return {"ok": False, "action_label": "Could not set volume", "detail": "Audio endpoint unavailable."}

        if act == "mute":
            if not _set_mute(True):
                _send_vk(VK_VOLUME_MUTE)
            return {"ok": True, "action_label": "Audio muted", "detail": ""}

        if act == "unmute":
            if not _set_mute(False):
                _send_vk(VK_VOLUME_MUTE)
            return {"ok": True, "action_label": "Audio unmuted", "detail": ""}

        if act == "media_play_pause":
            _send_vk(VK_MEDIA_PLAY_PAUSE)
            return {"ok": True, "action_label": "Toggling media playback", "detail": ""}

        if act == "media_next":
            _send_vk(VK_MEDIA_NEXT_TRACK)
            return {"ok": True, "action_label": "Next track", "detail": ""}

        if act == "media_prev":
            _send_vk(VK_MEDIA_PREV_TRACK)
            return {"ok": True, "action_label": "Previous track", "detail": ""}

        if act == "lock_screen":
            ctypes.windll.user32.LockWorkStation()
            return {"ok": True, "action_label": "Locking workstation...", "detail": ""}

        if act == "sleep_pc":
            def _do_sleep():
                try:
                    # On Modern Standby (S0 Low Power Idle) laptops, turning off the
                    # display triggers true S0 sleep instead of falling back to Hibernate.
                    HWND_BROADCAST = 0xFFFF
                    WM_SYSCOMMAND = 0x0112
                    SC_MONITORPOWER = 0xF170
                    MONITOR_OFF = 2
                    SMTO_ABORTIFHUNG = 0x0002
                    ctypes.windll.user32.SendMessageTimeoutW(
                        HWND_BROADCAST,
                        WM_SYSCOMMAND,
                        SC_MONITORPOWER,
                        MONITOR_OFF,
                        SMTO_ABORTIFHUNG,
                        1000,
                        None,
                    )
                except Exception:
                    pass

            t = threading.Timer(1.5, _do_sleep)
            t.daemon = True
            t.start()
            return {"ok": True, "action_label": "Putting laptop to sleep...", "detail": ""}

        if act == "hibernate_pc":
            if not confirmed:
                return {
                    "ok": False,
                    "confirm_required": True,
                    "tool_name": "system_control",
                    "tool_args": {"action": "hibernate_pc"},
                    "action_label": "Confirm Hibernate",
                    "detail": "Hibernate your laptop now?",
                }
            def _do_hibernate():
                try:
                    powrprof = ctypes.windll.powrprof
                    powrprof.SetSuspendState.argtypes = [
                        wintypes.BOOLEAN,
                        wintypes.BOOLEAN,
                        wintypes.BOOLEAN,
                    ]
                    powrprof.SetSuspendState.restype = wintypes.BOOLEAN
                    powrprof.SetSuspendState(True, False, False)
                except Exception:
                    pass

            t = threading.Timer(1.5, _do_hibernate)
            t.daemon = True
            t.start()
            return {"ok": True, "action_label": "Hibernating laptop...", "detail": ""}

        if act == "shutdown_pc":
            if not confirmed:
                return {
                    "ok": False,
                    "confirm_required": True,
                    "tool_name": "system_control",
                    "tool_args": {"action": "shutdown_pc"},
                    "action_label": "Confirm Shutdown",
                    "detail": "Shut down your laptop now? Unsaved work may be lost.",
                }
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(["shutdown", "/s", "/t", "3"], creationflags=creationflags)
            return {
                "ok": True,
                "action_label": "Shutting down laptop...",
                "detail": "Shutting down in 3 seconds.",
            }

        if act == "restart_pc":
            if not confirmed:
                return {
                    "ok": False,
                    "confirm_required": True,
                    "tool_name": "system_control",
                    "tool_args": {"action": "restart_pc"},
                    "action_label": "Confirm Restart",
                    "detail": "Restart your laptop now? Unsaved work may be lost.",
                }
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(["shutdown", "/r", "/t", "3"], creationflags=creationflags)
            return {
                "ok": True,
                "action_label": "Restarting laptop...",
                "detail": "Restarting in 3 seconds.",
            }

        if act == "system_stats":
            cpu = psutil.cpu_percent(interval=0.2)
            mem = psutil.virtual_memory()
            batt = psutil.sensors_battery()
            batt_str = f" | Battery: {int(batt.percent)}%" if batt else ""
            summary = f"CPU: {cpu:.0f}% | RAM: {mem.percent:.0f}%{batt_str}"
            return {"ok": True, "action_label": "System Diagnostics", "detail": summary}

        if act == "screenshot":
            os.startfile("ms-screenclip:")
            return {"ok": True, "action_label": "Opening Snipping Tool...", "detail": ""}

        return {
            "ok": False,
            "action_label": f"Unknown system action: {action}",
            "detail": "",
        }

    def run_command(self, command: str, confirmed: bool = False) -> Dict[str, Any]:
        cmd = command.strip()
        if not cmd:
            return {"ok": False, "action_label": "Empty command", "detail": ""}

        # Auto-fix placeholder usernames if the small LLM ever outputs them
        user_profile = os.environ.get("USERPROFILE", "")
        if user_profile:
            cmd = re.sub(
                r"[A-Za-z]:\\Users\\(?:YourUsername|YourName|Username|UserName|<username>|<user>)",
                lambda _: user_profile,
                cmd,
                flags=re.IGNORECASE,
            )

        risky, reason = needs_confirmation(cmd)
        if risky and not confirmed:
            return {
                "ok": False,
                "confirm_required": True,
                "tool_name": "run_command",
                "tool_args": {"command": cmd},
                "action_label": "Confirmation Required",
                "detail": f"Run PowerShell ({reason}): {cmd}",
            }

        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        stdout = (completed.stdout or "").strip()
        stderr = (completed.stderr or "").strip()
        output = stdout or stderr or "Command completed."
        if len(output) > 220:
            output = output[:217] + "..."

        return {
            "ok": completed.returncode == 0,
            "action_label": "Command executed" if completed.returncode == 0 else "Command failed",
            "detail": output,
        }
