import json
from pathlib import Path
from typing import Any, Dict, Optional

USER_PROFILE_PATH = Path(__file__).resolve().parent / "models" / "user_profile.json"

_PLATFORM_URLS: Dict[str, str] = {
    "instagram": "https://www.instagram.com/{handle}/",
    "insta": "https://www.instagram.com/{handle}/",
    "facebook": "https://www.facebook.com/{handle}",
    "fb": "https://www.facebook.com/{handle}",
    "github": "https://github.com/{handle}",
    "twitter": "https://x.com/{handle}",
    "x": "https://x.com/{handle}",
    "linkedin": "https://www.linkedin.com/in/{handle}/",
    "youtube": "https://www.youtube.com/@{handle}",
}

_PLATFORM_CANONICAL: Dict[str, str] = {
    "insta": "instagram",
    "fb": "facebook",
    "x": "twitter",
}


def load_user_profile() -> Dict[str, Any]:
    """Loads local-only user details from backend/models/user_profile.json (gitignored)."""
    if not USER_PROFILE_PATH.exists():
        return {}
    try:
        data = json.loads(USER_PROFILE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_my_profile_url(platform: str) -> Optional[str]:
    """Returns the user's own profile URL for a given platform (e.g. 'instagram', 'github')."""
    p = (platform or "").strip().lower()
    canon = _PLATFORM_CANONICAL.get(p, p)
    handles = load_user_profile().get("handles") or {}
    raw = str(handles.get(canon) or handles.get(p) or "").strip()
    if not raw:
        return None
    if raw.startswith(("http://", "https://")):
        return raw
    handle = raw.lstrip("@").strip("/")
    template = _PLATFORM_URLS.get(canon) or _PLATFORM_URLS.get(p)
    return template.format(handle=handle) if template else None


def resolve_contact_handle(name: str, platform: str = "instagram") -> Optional[str]:
    """Looks up a saved friend/contact's handle from user_profile.json."""
    q = (name or "").strip().lower()
    if not q:
        return None
    canon = _PLATFORM_CANONICAL.get(platform.lower(), platform.lower())
    contacts = load_user_profile().get("contacts") or {}
    for contact_name, info in contacts.items():
        cname = str(contact_name).strip().lower()
        if cname == q or q in cname or cname in q:
            if isinstance(info, str) and canon == "instagram":
                val = info.strip().lstrip("@")
                return val or None
            if isinstance(info, dict):
                val = str(info.get(canon) or info.get(platform.lower()) or "").strip().lstrip("@")
                if val:
                    return val
    return None


def format_profile_for_llm() -> str:
    """Compact summary of non-empty user details for LLM context (emails, personalization, etc.)."""
    prof = load_user_profile()
    if not prof:
        return ""
    parts = []
    for key, label in (("name", "Name"), ("nickname", "Nickname"), ("email", "Email"), ("location", "Location"), ("notes", "Notes")):
        val = str(prof.get(key) or "").strip()
        if val:
            parts.append(f"{label}: {val}")
    handles = prof.get("handles") or {}
    h_list = [f"{k}=@{str(v).lstrip('@')}" for k, v in handles.items() if str(v or "").strip()]
    if h_list:
        parts.append("Handles: " + ", ".join(h_list))
    return "; ".join(parts)
