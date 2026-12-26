import difflib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from screen_context import navigate_in_tab, search_in_youtube_pwa
from voice_profile import add_auto_vocab, correct_known_names

BACKEND_DIR = Path(__file__).resolve().parent
ENV_PATH = BACKEND_DIR / ".env"
SPOTIFY_CACHE_PATH = BACKEND_DIR / "models" / ".spotify_cache"
SPOTIFY_PLAYLISTS_PATH = BACKEND_DIR / "models" / "spotify_playlists.json"

SPOTIFY_SCOPES = " ".join([
    "user-modify-playback-state",
    "user-read-playback-state",
    "user-read-currently-playing",
    "user-library-modify",
    "user-library-read",
    "playlist-read-private",
    "playlist-read-collaborative",
])


def _norm_playlist_name(name: str) -> str:
    """Normalizes playlist names so spoken forms match stylized titles
    (e.g. 'Moooooooo(d)' <-> 'mood', 'Alex + Sam' <-> 'alex and sam' / 'alex plus sam')."""
    s = name.lower().replace("&", " and ").replace("+", " and ")
    s = re.sub(r"\bplus\b", "and", s)
    s = re.sub(r"[^a-z0-9\s]", "", s)
    # Collapse 3+ repeated letters (e.g. 'moooooood' -> 'mood')
    s = re.sub(r"(.)\1{2,}", r"\1\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _match_own_playlist(playlists: list, query: str, allow_fuzzy: bool = True) -> Optional[Dict[str, Any]]:
    low_q = query.lower().strip()
    norm_q = _norm_playlist_name(query)
    if not norm_q:
        return None
    # 1. Exact raw or normalized match
    for p in playlists:
        name = p["name"]
        if name.lower() == low_q or _norm_playlist_name(name) == norm_q:
            return p
    if not allow_fuzzy:
        return None
    # 2. Substring match on raw or normalized form
    for p in playlists:
        name = p["name"]
        if low_q in name.lower() or norm_q in _norm_playlist_name(name):
            return p
    # 3. Close fuzzy match (handles minor STT slips in playlist names)
    best, best_score = None, 0.0
    for p in playlists:
        score = difflib.SequenceMatcher(None, norm_q, _norm_playlist_name(p["name"])).ratio()
        if score > best_score:
            best, best_score = p, score
    return best if best_score >= 0.72 else None


def _to_spotify_playlist_uri(value: str) -> Optional[str]:
    """Converts a Spotify playlist share URL or URI into 'spotify:playlist:<id>'."""
    v = (value or "").strip()
    if v.startswith("spotify:playlist:"):
        return v
    m = re.search(r"open\.spotify\.com/playlist/([A-Za-z0-9]+)", v)
    if m:
        return f"spotify:playlist:{m.group(1)}"
    return None


def _load_custom_playlists() -> list:
    """Loads optional pinned playlists (e.g. Spotify Blends hidden by the Web API) from
    backend/models/spotify_playlists.json as {'Playlist Name': 'https://open.spotify.com/playlist/...'}."""
    if not SPOTIFY_PLAYLISTS_PATH.exists():
        return []
    try:
        data = json.loads(SPOTIFY_PLAYLISTS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return []
        out = []
        for name, target in data.items():
            uri = _to_spotify_playlist_uri(str(target))
            if name and uri:
                out.append({"name": str(name), "uri": uri})
        return out
    except Exception:
        return []


def _load_local_env() -> Dict[str, str]:
    """Reads key=value pairs from backend/.env if present (without overriding real env vars)."""
    values: Dict[str, str] = {}
    if ENV_PATH.exists():
        try:
            for line in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    values[k] = v
        except Exception:
            pass
    return values


def _get_env(key: str, default: str = "") -> str:
    return os.environ.get(key) or _load_local_env().get(key, default)


class YouTubeController:
    """Handles YouTube search and direct instant-play via yt-dlp (opens a new tab by default)."""

    def sync_browser_channels(self) -> int:
        """Passively learns YouTube channel/creator names from local Chrome/Brave/Edge History (read-only copy)."""
        local_app = os.environ.get("LOCALAPPDATA", "")
        if not local_app:
            return 0
        history_paths = [
            Path(local_app) / "Google" / "Chrome" / "User Data" / "Default" / "History",
            Path(local_app) / "BraveSoftware" / "Brave-Browser" / "User Data" / "Default" / "History",
            Path(local_app) / "Microsoft" / "Edge" / "User Data" / "Default" / "History",
        ]
        channels: list[str] = []
        for hp in history_paths:
            if not hp.is_file():
                continue
            tmp_path = None
            try:
                fd, tmp_path = tempfile.mkstemp(suffix=".sqlite")
                os.close(fd)
                shutil.copy2(hp, tmp_path)
                conn = sqlite3.connect(tmp_path)
                try:
                    cur = conn.execute(
                        "SELECT title FROM urls "
                        "WHERE (url LIKE '%youtube.com/@%' OR url LIKE '%youtube.com/c/%' OR url LIKE '%youtube.com/channel/%') "
                        "AND title LIKE '% - YouTube' "
                        "ORDER BY last_visit_time DESC LIMIT 40"
                    )
                    for (title,) in cur.fetchall():
                        name = re.sub(r"\s*-\s*YouTube\s*$", "", str(title or "")).strip()
                        if name:
                            channels.append(name)
                finally:
                    conn.close()
            except Exception:
                pass
            finally:
                if tmp_path:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
        return add_auto_vocab("youtube_channels", channels) if channels else 0

    def search(self, query: str, new_tab: bool = True) -> Dict[str, Any]:
        q = correct_known_names(query.strip())
        if not q:
            if new_tab or not navigate_in_tab("https://www.youtube.com", target_site="youtube", new_tab=False):
                webbrowser.open_new_tab("https://www.youtube.com")
            return {"ok": True, "action_label": "Opening YouTube...", "detail": ""}
        url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}"
        in_place = False
        if not new_tab:
            in_place = navigate_in_tab(url, target_site="youtube", new_tab=False)
            if not in_place:
                in_place = search_in_youtube_pwa(q)
        if not in_place:
            webbrowser.open_new_tab(url)
        return {
            "ok": True,
            "action_label": f"Searching YouTube: {q}",
            "detail": "Searched in current YouTube window." if in_place else "Opened YouTube search results.",
        }

    def play(self, query: str, new_tab: bool = True) -> Dict[str, Any]:
        q = correct_known_names(query.strip())
        if not q:
            return self.search("", new_tab=new_tab)

        try:
            import yt_dlp

            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "skip_download": True,
                "default_search": "ytsearch1",
                "noplaylist": True,
                "socket_timeout": 6,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"ytsearch1:{q}", download=False)
                entries = (info or {}).get("entries") or []
                if entries:
                    entry = entries[0]
                    video_id = entry.get("id")
                    title = entry.get("title") or q
                    channel = entry.get("channel") or entry.get("uploader") or ""
                    if channel:
                        add_auto_vocab("youtube_channels", [channel])
                    if video_id:
                        url = f"https://www.youtube.com/watch?v={video_id}"
                        if new_tab or not navigate_in_tab(url, target_site="youtube", new_tab=False):
                            webbrowser.open_new_tab(url)
                        return {
                            "ok": True,
                            "action_label": f"Playing on YouTube: {title}",
                            "detail": title,
                        }
        except Exception as exc:
            print(f"[E.D.I.T.H.] yt-dlp lookup failed, falling back to search page: {exc}", flush=True)

        return self.search(q, new_tab=new_tab)


class SpotifyController:
    """
    Full voice control for Spotify Premium via Spotify Web API (spotipy),
    with graceful fallback to Spotify URI search & media keys if API credentials aren't set up yet.
    """

    def __init__(
        self,
        launch_spotify: Optional[Callable[[], Any]] = None,
        send_media_key: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._launch_spotify = launch_spotify
        self._send_media_key = send_media_key
        self._sp = None

    def is_configured(self) -> bool:
        return bool(_get_env("SPOTIFY_CLIENT_ID") and _get_env("SPOTIFY_CLIENT_SECRET"))

    def _get_client(self):
        if not self.is_configured():
            return None
        if not SPOTIFY_CACHE_PATH.exists():
            # Needs one-time interactive login via setup-spotify.ps1
            return None
        if self._sp is not None:
            return self._sp

        import spotipy
        from spotipy.oauth2 import SpotifyOAuth

        SPOTIFY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        auth = SpotifyOAuth(
            client_id=_get_env("SPOTIFY_CLIENT_ID"),
            client_secret=_get_env("SPOTIFY_CLIENT_SECRET"),
            redirect_uri=_get_env("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
            scope=SPOTIFY_SCOPES,
            cache_path=str(SPOTIFY_CACHE_PATH),
            open_browser=False,
        )
        token = auth.get_cached_token()
        if not token:
            return None
        self._sp = spotipy.Spotify(auth_manager=auth, requests_timeout=8)
        return self._sp

    def _ensure_device(self, sp) -> Optional[str]:
        """Finds an active Spotify device, or launches Spotify desktop and waits briefly."""
        def _pick() -> Optional[str]:
            devices = (sp.devices() or {}).get("devices") or []
            for d in devices:
                if d.get("is_active"):
                    return d["id"]
            for d in devices:
                if (d.get("type") or "").lower() == "computer":
                    return d["id"]
            return devices[0]["id"] if devices else None

        dev_id = _pick()
        if dev_id:
            return dev_id

        if self._launch_spotify:
            try:
                self._launch_spotify()
                for _ in range(10):
                    time.sleep(0.5)
                    dev_id = _pick()
                    if dev_id:
                        return dev_id
            except Exception:
                pass
        return None

    def _open_spotify_search_uri(self, query: str) -> Dict[str, Any]:
        q = query.strip()
        try:
            os.startfile(f"spotify:search:{urllib.parse.quote(q)}")
        except OSError:
            webbrowser.open(f"https://open.spotify.com/search/{urllib.parse.quote(q)}")
        return {
            "ok": True,
            "action_label": f"Searching Spotify: {q}",
            "detail": "Run setup-spotify.ps1 once for instant Spotify voice playback.",
        }

    def sync_favorite_artists(self) -> int:
        """Pulls artist names from the user's Spotify Liked Songs into auto_vocab.json (one-shot, lightweight)."""
        try:
            sp = self._get_client()
            if sp is None:
                return 0
            artists: list[str] = []
            saved = sp.current_user_saved_tracks(limit=50)
            for item in (saved or {}).get("items") or []:
                track = (item or {}).get("track") or {}
                for a in track.get("artists") or []:
                    if isinstance(a, dict) and a.get("name"):
                        artists.append(a["name"])
            return add_auto_vocab("spotify_artists", artists) if artists else 0
        except Exception:
            return 0

    def control(
        self,
        action: str,
        query: str = "",
        kind: str = "track",
        value: Optional[Any] = None,
    ) -> Dict[str, Any]:
        act = (action or "").strip().lower()
        q = correct_known_names((query or "").strip())

        if act == "search":
            if not q:
                if self._launch_spotify:
                    self._launch_spotify()
                return {"ok": True, "action_label": "Opening Spotify...", "detail": ""}
            try:
                os.startfile(f"spotify:search:{urllib.parse.quote(q)}")
            except OSError:
                webbrowser.open(f"https://open.spotify.com/search/{urllib.parse.quote(q)}")
            return {"ok": True, "action_label": f"Searching Spotify: {q}", "detail": ""}

        sp = None
        try:
            sp = self._get_client()
        except Exception as exc:
            print(f"[E.D.I.T.H.] Spotify client init error: {exc}", flush=True)

        # Fallback when Spotify Web API hasn't been authenticated yet
        if sp is None:
            if act == "play" and q:
                return self._open_spotify_search_uri(q)
            if act in ("play", "pause") and self._send_media_key:
                self._send_media_key("play_pause")
                return {"ok": True, "action_label": f"Spotify {act}", "detail": "Using media keys (run setup-spotify.ps1 for full API control)."}
            if act == "next" and self._send_media_key:
                self._send_media_key("next")
                return {"ok": True, "action_label": "Next track", "detail": ""}
            if act == "previous" and self._send_media_key:
                self._send_media_key("prev")
                return {"ok": True, "action_label": "Previous track", "detail": ""}
            return {
                "ok": False,
                "action_label": "Spotify API not linked yet",
                "detail": "Run setup-spotify.ps1 once to link your Spotify Premium account.",
            }

        try:
            if act == "now_playing":
                cur = sp.current_playback()
                item = (cur or {}).get("item")
                if not item:
                    return {"ok": True, "action_label": "Nothing playing", "detail": "Spotify is not playing anything right now."}
                name = item.get("name", "Unknown")
                artist_list = [a.get("name", "") for a in item.get("artists", []) if a.get("name")]
                if artist_list:
                    add_auto_vocab("spotify_artists", artist_list)
                artists = ", ".join(artist_list)
                summary = f"{name} by {artists}" if artists else name
                return {"ok": True, "action_label": "Now Playing", "detail": summary}

            if act == "like":
                cur = sp.current_playback()
                item = (cur or {}).get("item")
                if not item or not item.get("id"):
                    return {"ok": False, "action_label": "Nothing playing", "detail": "No active track to like."}
                sp.current_user_saved_tracks_add([item["id"]])
                return {"ok": True, "action_label": f"Liked {item.get('name', 'track')}", "detail": "Saved to your Liked Songs."}

            dev_id = self._ensure_device(sp)
            if not dev_id:
                if act == "play" and q:
                    return self._open_spotify_search_uri(q)
                return {
                    "ok": False,
                    "action_label": "No active Spotify device",
                    "detail": "Open Spotify on your PC or phone first so it appears as a device.",
                }

            if act == "play":
                if not q:
                    cur = sp.current_playback()
                    if cur and cur.get("is_playing"):
                        return {"ok": True, "action_label": "Spotify is already playing", "detail": ""}
                    try:
                        sp.start_playback(device_id=dev_id)
                    except Exception:
                        if self._send_media_key:
                            self._send_media_key("play_pause")
                        else:
                            raise
                    return {"ok": True, "action_label": "Resuming Spotify", "detail": ""}

                search_type = (kind or "track").strip().lower()
                if search_type not in ("track", "artist", "album", "playlist"):
                    search_type = "track"

                # Handle "liked songs" specially
                if "liked song" in q.lower():
                    saved = sp.current_user_saved_tracks(limit=30)
                    uris = [it["track"]["uri"] for it in (saved or {}).get("items", []) if it and it.get("track")]
                    if uris:
                        sp.start_playback(device_id=dev_id, uris=uris)
                        return {"ok": True, "action_label": "Playing Liked Songs", "detail": ""}

                # Strip filler words like "my ... playlist" / "... album" / "... song" so Spotify finds the real name
                clean_q = re.sub(r"^(?:my|the)\s+", "", q, flags=re.IGNORECASE).strip()
                clean_q = re.sub(r"\s+(?:playlist|album|song|track)$", "", clean_q, flags=re.IGNORECASE).strip() or q

                # 1. Check pinned custom playlists first (works for Spotify Blends hidden by the Web API)
                custom = _load_custom_playlists()
                if custom:
                    pin_match = _match_own_playlist(custom, clean_q, allow_fuzzy=True)
                    if pin_match:
                        sp.start_playback(device_id=dev_id, context_uri=pin_match["uri"])
                        return {"ok": True, "action_label": f"Playing {pin_match['name']} on Spotify", "detail": pin_match["name"]}

                # 2. Check the user's OWN playlists (exact match even if they omitted the word 'playlist')
                try:
                    mine = (sp.current_user_playlists(limit=50) or {}).get("items") or []
                    mine = [p for p in mine if isinstance(p, dict) and p.get("name") and p.get("uri")]
                    own_match = _match_own_playlist(mine, clean_q, allow_fuzzy=(search_type == "playlist"))
                    if own_match:
                        sp.start_playback(device_id=dev_id, context_uri=own_match["uri"])
                        return {"ok": True, "action_label": f"Playing {own_match['name']} on Spotify", "detail": own_match["name"]}
                except Exception:
                    pass

                res = sp.search(q=clean_q, type=search_type, limit=5)
                key = f"{search_type}s"
                # Spotify's search API can return None entries in items (especially for playlists)
                items = [it for it in ((res.get(key) or {}).get("items") or []) if isinstance(it, dict) and it.get("uri")]
                if not items and search_type != "track":
                    res = sp.search(q=clean_q, type="track", limit=5)
                    items = [it for it in ((res.get("tracks") or {}).get("items") or []) if isinstance(it, dict) and it.get("uri")]
                    search_type = "track"
                if not items:
                    return {"ok": False, "action_label": f"Not found on Spotify: {q}", "detail": ""}

                top = items[0]
                uri = top["uri"]
                title = top.get("name", q)
                if search_type == "track":
                    artist_list = [a.get("name", "") for a in top.get("artists", []) if a.get("name")]
                    if artist_list:
                        add_auto_vocab("spotify_artists", artist_list)
                    artists = ", ".join(artist_list)
                    sp.start_playback(device_id=dev_id, uris=[uri])
                    label = f"Playing {title} by {artists}" if artists else f"Playing {title}"
                    return {"ok": True, "action_label": label, "detail": label}
                else:
                    if search_type == "artist" and title:
                        add_auto_vocab("spotify_artists", [title])
                    sp.start_playback(device_id=dev_id, context_uri=uri)
                    return {"ok": True, "action_label": f"Playing {title} on Spotify", "detail": title}

            if act == "queue":
                if not q:
                    return {"ok": False, "action_label": "No song specified", "detail": ""}
                res = sp.search(q=q, type="track", limit=1)
                items = (res.get("tracks") or {}).get("items") or []
                if not items:
                    return {"ok": False, "action_label": f"Track not found: {q}", "detail": ""}
                top = items[0]
                sp.add_to_queue(top["uri"], device_id=dev_id)
                return {"ok": True, "action_label": f"Queued {top.get('name', q)}", "detail": "Added to Spotify queue."}

            if act == "pause":
                cur = sp.current_playback()
                if cur and not cur.get("is_playing"):
                    return {"ok": True, "action_label": "Spotify is already paused", "detail": ""}
                sp.pause_playback(device_id=dev_id)
                return {"ok": True, "action_label": "Paused Spotify", "detail": ""}

            if act == "next":
                sp.next_track(device_id=dev_id)
                return {"ok": True, "action_label": "Next track", "detail": ""}

            if act == "previous":
                sp.previous_track(device_id=dev_id)
                return {"ok": True, "action_label": "Previous track", "detail": ""}

            if act == "shuffle":
                state = True if value is None else bool(value)
                if isinstance(value, str):
                    state = value.strip().lower() not in ("false", "off", "0", "no")
                sp.shuffle(state, device_id=dev_id)
                return {"ok": True, "action_label": f"Shuffle {'on' if state else 'off'}", "detail": ""}

            if act == "volume":
                if value is None:
                    return {"ok": False, "action_label": "No volume level specified", "detail": ""}
                pct = max(0, min(100, int(float(value))))
                sp.volume(pct, device_id=dev_id)
                return {"ok": True, "action_label": f"Spotify volume {pct}%", "detail": ""}

            return {"ok": False, "action_label": f"Unknown Spotify action: {action}", "detail": ""}
        except Exception as exc:
            return {"ok": False, "action_label": "Spotify error", "detail": str(exc)[:180]}
