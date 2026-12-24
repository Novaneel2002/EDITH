import difflib
import json
import os
import shutil
import subprocess
import winreg
from pathlib import Path
from typing import Dict, Optional, Tuple


# Built-in Windows targets
BUILTIN_TARGETS: Dict[str, Tuple[str, str]] = {
    "notepad": ("Notepad", "notepad.exe"),
    "calculator": ("Calculator", "calc.exe"),
    "calc": ("Calculator", "calc.exe"),
    "paint": ("Paint", "mspaint.exe"),
    "file explorer": ("File Explorer", "explorer.exe"),
    "explorer": ("File Explorer", "explorer.exe"),
    "files": ("File Explorer", "explorer.exe"),
    "task manager": ("Task Manager", "taskmgr.exe"),
    "settings": ("Windows Settings", "ms-settings:"),
    "control panel": ("Control Panel", "control.exe"),
    "command prompt": ("Command Prompt", "cmd.exe"),
    "cmd": ("Command Prompt", "cmd.exe"),
    "powershell": ("PowerShell", "powershell.exe"),
    "terminal": ("Windows Terminal", "wt.exe"),
    "snipping tool": ("Snipping Tool", "ms-screenclip:"),
    "clock": ("Clock", "ms-clock:"),
    "calendar": ("Calendar", "outlookcal:"),
    "store": ("Microsoft Store", "ms-windows-store:"),
    "microsoft store": ("Microsoft Store", "ms-windows-store:"),
    "edge": ("Microsoft Edge", "msedge.exe"),
    "microsoft edge": ("Microsoft Edge", "msedge.exe"),
}

ALIASES: Dict[str, str] = {
    "chrome": "google chrome",
    "browser": "google chrome",
    "vs code": "visual studio code",
    "vscode": "visual studio code",
    "code": "visual studio code",
    "word": "word",
    "excel": "excel",
    "powerpoint": "powerpoint",
    "ppt": "powerpoint",
    "obs": "obs studio",
    "vlc": "vlc media player",
    "whatsapp": "whatsapp",
    "spotify": "spotify",
    "discord": "discord",
    "telegram": "telegram",
    "steam": "steam",
    "notion": "notion",
    "brave": "brave",
    "firefox": "firefox",
    "postman": "postman",
}


class AppIndex:
    """Indexes Windows Start Menu shortcuts, Desktop shortcuts, Registry App Paths, and built-in apps."""

    def __init__(self) -> None:
        self.apps: Dict[str, Tuple[str, str]] = {}  # normalized_name -> (Display Name, target path)
        self.refresh()

    def _index_registry_app_paths(self) -> None:
        subkey_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, subkey_path) as root_key:
                    idx = 0
                    while True:
                        try:
                            exe_name = winreg.EnumKey(root_key, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(root_key, exe_name) as app_key:
                                exe_path, _ = winreg.QueryValueEx(app_key, "")
                                if exe_path and os.path.exists(exe_path.strip('"')):
                                    stem = Path(exe_name).stem.lower()
                                    clean_path = exe_path.strip('"')
                                    if stem not in self.apps:
                                        self.apps[stem] = (Path(exe_name).stem.title(), clean_path)
                                    # Add friendly alias for chrome.exe -> google chrome
                                    if stem == "chrome" and "google chrome" not in self.apps:
                                        self.apps["google chrome"] = ("Google Chrome", clean_path)
                        except OSError:
                            continue
            except OSError:
                continue

    def refresh(self) -> None:
        self.apps = dict(BUILTIN_TARGETS)

        search_dirs = []
        program_data = os.environ.get("PROGRAMDATA")
        app_data = os.environ.get("APPDATA")
        user_profile = os.environ.get("USERPROFILE")

        if program_data:
            search_dirs.append(Path(program_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        if app_data:
            search_dirs.append(Path(app_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        if user_profile:
            search_dirs.append(Path(user_profile) / "Desktop")
            search_dirs.append(Path(user_profile) / "OneDrive" / "Desktop")

        for root in search_dirs:
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if path.suffix.lower() in {".lnk", ".url", ".appref-ms"}:
                    name = path.stem.strip()
                    key = name.lower()
                    if any(skip in key for skip in ("uninstall", "readme", "help", "manual", "license")):
                        continue
                    if key not in self.apps:
                        self.apps[key] = (name, str(path))

        self._index_registry_app_paths()
        self._index_start_apps()

    def _index_start_apps(self) -> None:
        """Indexes all Windows Start & Microsoft Store (UWP/MSIX) apps via Get-StartApps."""
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    "Get-StartApps | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return
            items = json.loads(proc.stdout)
            if isinstance(items, dict):
                items = [items]
            for item in items:
                name = str(item.get("Name") or "").strip()
                app_id = str(item.get("AppID") or "").strip()
                if not name or not app_id:
                    continue
                key = name.lower()
                if any(skip in key for skip in ("uninstall", "readme", "help", "manual", "license")):
                    continue
                if key not in self.apps:
                    self.apps[key] = (name, f"shell:AppsFolder\\{app_id}")
        except Exception:
            pass

    def find(self, query: str) -> Optional[Tuple[str, str]]:
        """Returns (display_name, launch_target) if a match is found."""
        if not query:
            return None
        raw_q = query.strip().lower()
        q = ALIASES.get(raw_q, raw_q)

        # 1. Exact match (check both aliased and raw)
        if q in self.apps:
            return self.apps[q]
        if raw_q in self.apps:
            return self.apps[raw_q]

        # 2. Substring match on whole words or query inside app name
        substring_hits = [
            (k, v) for k, v in self.apps.items()
            if q in k or raw_q in k
        ]
        if substring_hits:
            substring_hits.sort(key=lambda item: (abs(len(item[0]) - len(q)), len(item[0])))
            return substring_hits[0][1]

        # 3. High-confidence fuzzy match (strict cutoff to avoid false positives like Chrome -> Google Earth)
        matches = difflib.get_close_matches(q, self.apps.keys(), n=1, cutoff=0.80)
        if matches:
            return self.apps[matches[0]]

        # 4. Executable on PATH
        exe = shutil.which(raw_q) or shutil.which(f"{raw_q}.exe")
        if exe:
            return (query.strip().title(), exe)

        return None

    def list_sample_names(self, limit: int = 40) -> list[str]:
        return sorted({v[0] for v in self.apps.values()})[:limit]
