import base64
import ctypes
from ctypes import wintypes
import io
import time
from typing import Any, Dict, Optional

import httpx
import psutil

from config import OLLAMA_URL, VISION_KEEP_ALIVE, VISION_MODEL

BROWSER_PROCESSES = {
    "brave.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "opera.exe",
    "vivaldi.exe",
    "arc.exe",
}

_BROWSER_TITLE_SUFFIXES = (
    " - brave",
    " - google chrome",
    " - microsoft edge",
    " - mozilla firefox",
    " - opera",
    " - vivaldi",
)

_SITE_PATTERNS = (
    ("youtube", ("youtube",)),
    ("instagram", ("instagram",)),
    ("spotify", ("spotify",)),
    ("github", ("github",)),
    ("whatsapp", ("whatsapp",)),
    ("chatgpt", ("chatgpt",)),
    ("gmail", ("gmail",)),
    ("reddit", ("reddit",)),
    ("twitter", (" / x", "twitter")),
)

# Win32 virtual keys & clipboard constants
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt key (allows background process to bring window to foreground)
VK_RETURN = 0x0D
VK_A = 0x41
VK_L = 0x4C
VK_V = 0x56
VK_OEM_2 = 0xBF  # '/' key
KEYEVENTF_KEYUP = 0x0002
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
SW_RESTORE = 9


def _detect_site(title: str, process: str) -> str:
    low = title.lower()
    if process == "spotify.exe":
        return "spotify"
    for site, needles in _SITE_PATTERNS:
        if any(n in low for n in needles):
            return site
    return ""


def _is_tabbed_browser(title: str, process: str) -> bool:
    if process not in BROWSER_PROCESSES:
        return False
    low = title.lower().strip()
    if any(low.endswith(suf) for suf in _BROWSER_TITLE_SUFFIXES):
        return True
    if low in ("brave", "google chrome", "microsoft edge", "mozilla firefox", "new tab"):
        return True
    return False


def _window_info(hwnd: int) -> Dict[str, Any]:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    title = buf.value.strip()

    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name = ""
    if pid.value:
        try:
            proc_name = psutil.Process(pid.value).name().lower()
        except Exception:
            proc_name = ""

    is_browser = proc_name in BROWSER_PROCESSES
    tabbed = _is_tabbed_browser(title, proc_name)
    site = _detect_site(title, proc_name)
    return {
        "hwnd": int(hwnd),
        "title": title,
        "process": proc_name,
        "is_browser": is_browser,
        "is_tabbed_browser": tabbed,
        "is_pwa": is_browser and not tabbed and bool(title),
        "site": site,
    }


def get_active_window_context() -> Dict[str, Any]:
    """Returns metadata about the current foreground Windows window (<5ms)."""
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if hwnd:
            return _window_info(hwnd)
    except Exception:
        pass
    return {
        "hwnd": 0,
        "title": "",
        "process": "",
        "is_browser": False,
        "is_tabbed_browser": False,
        "is_pwa": False,
        "site": "",
    }


def find_window_by_site(site: str) -> Optional[Dict[str, Any]]:
    """Finds a visible browser/PWA window whose title matches `site` (e.g. 'youtube', 'instagram')."""
    target = (site or "").strip().lower()
    if not target:
        return None
    user32 = ctypes.windll.user32
    found: list[Dict[str, Any]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        info = _window_info(hwnd)
        if info["is_browser"] and info["site"] == target:
            found.append(info)
        return True

    try:
        user32.EnumWindows(_enum_cb, 0)
    except Exception:
        return None
    if not found:
        return None
    # Prefer tabbed browser window if both tabbed & PWA exist (supports direct URL navigation)
    tabbed = [w for w in found if w["is_tabbed_browser"]]
    return tabbed[0] if tabbed else found[0]


# Explicit 64-bit Win32 signatures (without restype=c_void_p, 64-bit handles get
# truncated to signed 32-bit ints and cause access violations in GlobalLock/wstring_at).
_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE

_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL


def _get_clipboard_text() -> Optional[str]:
    if not _user32.OpenClipboard(None):
        return None
    try:
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()


def _set_clipboard_text(text: str) -> bool:
    data = (text + "\0").encode("utf-16-le")
    if not _user32.OpenClipboard(None):
        return False
    try:
        _user32.EmptyClipboard()
        hmem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not hmem:
            return False
        ptr = _kernel32.GlobalLock(hmem)
        if not ptr:
            _kernel32.GlobalFree(hmem)
            return False
        ctypes.memmove(ptr, data, len(data))
        _kernel32.GlobalUnlock(hmem)
        if not _user32.SetClipboardData(CF_UNICODETEXT, hmem):
            _kernel32.GlobalFree(hmem)
            return False
        return True
    finally:
        _user32.CloseClipboard()


def _send_key(vk: int) -> None:
    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


def _send_combo(vk_mod: int, vk_key: int) -> None:
    user32 = ctypes.windll.user32
    user32.keybd_event(vk_mod, 0, 0, 0)
    user32.keybd_event(vk_key, 0, 0, 0)
    user32.keybd_event(vk_key, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(vk_mod, 0, KEYEVENTF_KEYUP, 0)


def _focus_window(hwnd: int) -> bool:
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    # Tap Alt briefly so Windows' foreground lock allows a background process to focus `hwnd`
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.10)
    return int(user32.GetForegroundWindow()) == int(hwnd)


def navigate_in_tab(
    url: str,
    target_site: Optional[str] = None,
    new_tab: bool = False,
) -> bool:
    """
    Navigates an existing browser tab to `url` via Ctrl+L -> paste -> Enter
    instead of spawning a new tab. Returns True if handled in-place, False otherwise.
    """
    if new_tab:
        return False

    ctx = get_active_window_context()
    win: Optional[Dict[str, Any]] = None
    if ctx["is_tabbed_browser"] and (not target_site or ctx["site"] == target_site):
        win = ctx
    elif target_site:
        cand = find_window_by_site(target_site)
        if cand and cand["is_tabbed_browser"]:
            win = cand

    if not win:
        return False

    prev_clip = _get_clipboard_text()
    try:
        if win["hwnd"] != ctx["hwnd"]:
            if not _focus_window(win["hwnd"]):
                return False
        if not _set_clipboard_text(url):
            return False
        _send_combo(VK_CONTROL, VK_L)
        time.sleep(0.07)
        _send_combo(VK_CONTROL, VK_V)
        time.sleep(0.05)
        _send_key(VK_RETURN)
        time.sleep(0.08)
        return True
    except Exception:
        return False
    finally:
        if prev_clip is not None:
            try:
                _set_clipboard_text(prev_clip)
            except Exception:
                pass


def search_in_youtube_pwa(query: str) -> bool:
    """If YouTube is open as a standalone PWA (no address bar), uses YouTube's '/' search shortcut."""
    ctx = get_active_window_context()
    win = ctx if (ctx["is_pwa"] and ctx["site"] == "youtube") else find_window_by_site("youtube")
    if not win or not win["is_pwa"]:
        return False

    prev_clip = _get_clipboard_text()
    try:
        if win["hwnd"] != ctx["hwnd"]:
            _focus_window(win["hwnd"])
        if not _set_clipboard_text(query):
            return False
        _send_key(VK_OEM_2)  # '/' focuses YouTube's search bar
        time.sleep(0.12)
        _send_combo(VK_CONTROL, VK_A)
        time.sleep(0.04)
        _send_combo(VK_CONTROL, VK_V)
        time.sleep(0.05)
        _send_key(VK_RETURN)
        time.sleep(0.08)
        return True
    except Exception:
        return False
    finally:
        if prev_clip is not None:
            try:
                _set_clipboard_text(prev_clip)
            except Exception:
                pass


def capture_screen_base64(max_width: int = 1280) -> str:
    """Captures the primary monitor on-demand and returns a resized JPEG base64 string."""
    import mss
    from PIL import Image

    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.rgb)

    if img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(img.height * ratio))), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def analyze_screen(question: str) -> Dict[str, Any]:
    """Captures a screenshot on-demand and queries the local Ollama vision model."""
    q = (question or "").strip() or "Describe concisely what is currently on my screen."
    ctx = get_active_window_context()
    try:
        b64 = capture_screen_base64()
    except Exception as exc:
        return {
            "ok": False,
            "action_label": "Screen capture failed",
            "detail": str(exc),
        }

    prompt = (
        f"Active window: {ctx['title'] or 'Unknown'} ({ctx['process'] or 'unknown'}).\n"
        f"User question: {q}\n"
        "Answer concisely in 1-2 short sentences (max 35 words) suitable for voice output."
    )

    try:
        resp = httpx.post(
            f"{OLLAMA_URL}/api/chat",
            json={
                "model": VISION_MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": prompt,
                        "images": [b64],
                    }
                ],
                "stream": False,
                "keep_alive": VISION_KEEP_ALIVE,
                "options": {
                    "temperature": 0.2,
                    "num_predict": 160,
                },
            },
            timeout=60.0,
        )
        resp.raise_for_status()
        answer = (resp.json().get("message", {}).get("content") or "").strip()
        if not answer:
            answer = "I couldn't read anything clearly on the screen."
        return {
            "ok": True,
            "action_label": "Screen Vision",
            "detail": answer,
        }
    except Exception as exc:
        return {
            "ok": False,
            "action_label": "Vision model unavailable",
            "detail": f"Make sure '{VISION_MODEL}' is pulled in Ollama ({exc}).",
        }


def extract_and_open_screen_link(hint: str = "") -> Dict[str, Any]:
    """Captures the screen at full resolution, asks the local vision model to extract
    the visible URL (e.g. a link in WhatsApp/Discord), and opens it in the browser."""
    import re
    import webbrowser

    ctx = get_active_window_context()
    try:
        # Higher resolution (1920px) so small URLs in chat apps stay crisp and readable
        b64 = capture_screen_base64(max_width=1920)
    except Exception as exc:
        return {"ok": False, "action_label": "Screen capture failed", "detail": str(exc)}

    hint_line = f"User hint: {hint}\n" if hint else ""
    prompt = (
        f"Active window: {ctx['title'] or 'Unknown'}.\n"
        f"{hint_line}"
        "Find the web link / URL visible on the screen (if there are multiple in a chat like WhatsApp, "
        "pick the most recent/prominent clickable link). "
        "Reply with ONLY the exact URL (e.g. https://...). Do NOT invent example.com. "
        "If no URL is visible, reply with ONLY: NONE"
    )

    try:
        resp = httpx.post(
            f"{OLLAMA_URL}/api/chat",
            json={
                "model": VISION_MODEL,
                "messages": [{"role": "user", "content": prompt, "images": [b64]}],
                "stream": False,
                "keep_alive": VISION_KEEP_ALIVE,
                "options": {"temperature": 0.0, "num_predict": 120},
            },
            timeout=60.0,
        )
        resp.raise_for_status()
        raw = (resp.json().get("message", {}).get("content") or "").strip()
    except Exception as exc:
        return {
            "ok": False,
            "action_label": "Vision model unavailable",
            "detail": f"Could not read link from screen ({exc}).",
        }

    m = re.search(r"(https?://[^\s<>\"'\]\)]+|www\.[^\s<>\"'\]\)]+)", raw, re.IGNORECASE)
    if not m:
        return {
            "ok": False,
            "action_label": "No link found on screen",
            "detail": "I couldn't spot a clickable link on your screen.",
        }

    url = m.group(1).rstrip(".,;:!?")
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    if "example.com" in url.lower():
        return {
            "ok": False,
            "action_label": "No link found on screen",
            "detail": "I couldn't clearly read a real link on your screen.",
        }

    webbrowser.open(url)
    return {
        "ok": True,
        "action_label": "Opening link from screen",
        "detail": url,
    }
