import os
import re

# WebSocket server (Backend <-> PySide6 HUD)
WS_HOST = "127.0.0.1"
WS_PORT = 8765

# Local Ollama LLM settings (runs on RTX 3050 6GB, ~2GB VRAM)
OLLAMA_URL = os.environ.get("JARVIS_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("JARVIS_LLM_MODEL", "qwen2.5:3b")
OLLAMA_KEEP_ALIVE = "30m"

# Local Vision LLM (on-demand screen reading, short keep_alive so it frees VRAM)
VISION_MODEL = os.environ.get("JARVIS_VISION_MODEL", "qwen2.5vl:3b")
VISION_KEEP_ALIVE = "2m"

# Local Speech-to-Text (faster-whisper) — multilingual 'small' supports English, Hindi & Hinglish
WHISPER_MODEL = os.environ.get("JARVIS_WHISPER_MODEL", "small")
WHISPER_DEVICE = os.environ.get("JARVIS_WHISPER_DEVICE", "auto")        # Uses CUDA GPU if available, else CPU
WHISPER_COMPUTE_TYPE = os.environ.get("JARVIS_WHISPER_COMPUTE", "int8_float16")
WHISPER_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "whisper")

# Voice Output: Edge Neural TTS (bubbly Indian English + Hindi) with 100% offline Piper fallback
TTS_EDGE_ENABLED = os.environ.get("EDITH_EDGE_TTS", "1").strip().lower() not in ("0", "false", "no")
TTS_EDGE_VOICE_EN = os.environ.get("EDITH_EDGE_VOICE_EN", "en-IN-NeerjaExpressiveNeural")
TTS_EDGE_VOICE_HI = os.environ.get("EDITH_EDGE_VOICE_HI", "hi-IN-SwaraNeural")
TTS_VOICE_NAME = os.environ.get("EDITH_TTS_VOICE", "en_US-lessac-medium")
TTS_VOICE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "voices")

# Wake word: detected via Whisper transcript + learned aliases/voiceprint (see voice_profile.py)

# Audio capture settings
SAMPLE_RATE = 16000
CHANNELS = 1
CHUNK_SAMPLES = 1280          # 80ms frames
SILENCE_RMS_THRESHOLD = 0.012 # Adaptive fallback if ambient noise is low
SILENCE_DURATION_SEC = 1.05   # Wait ~1.0s of silence after speech ends before transcribing
MIN_SPEECH_SEC = 0.30
MAX_RECORD_SEC = 15.0

# Safety patterns: commands matching these require explicit UI confirmation
# NOTE: this is a denylist and can never be complete. Anything that deletes, overwrites,
# kills, downloads/executes code or changes system config should require confirmation.
DANGEROUS_COMMAND_PATTERNS = [
    # Deletion / overwrite (incl. common aliases: ri, rni, del, erase, rd, rmdir)
    re.compile(r"(?<![\w-])(remove-item|ri|rm|del|erase|rmdir|rd|clear-content|clc|clear-item|cli|clear-recyclebin)(?![\w-])", re.IGNORECASE),
    re.compile(r"(?<![\w-])(set-content|sc|add-content|out-file|move-item|mv|move|rename-item|ren|rni|copy-item|cp|copy)(?![\w-])", re.IGNORECASE),
    re.compile(r"(?<!\S)>{1,2}", re.IGNORECASE),  # redirection overwrites/creates files
    # Disk / boot / system
    re.compile(r"(?<![\w-])(format-volume|format|clear-disk|initialize-disk|diskpart|bcdedit|cipher|vssadmin|wbadmin|fsutil|sfc|dism)(?![\w-])", re.IGNORECASE),
    re.compile(r"\b(stop-computer|restart-computer|shutdown|logoff)\b", re.IGNORECASE),
    re.compile(r"\b(reg(\.exe)?\s+(delete|add|import)|remove-itemproperty|set-itemproperty|new-itemproperty)\b", re.IGNORECASE),
    # Process / service control
    re.compile(r"(?<![\w-])(stop-process|spps|kill|taskkill|stop-service|set-service|new-service|sc\.exe)(?![\w-])", re.IGNORECASE),
    # Security / users / policy / scheduled tasks
    re.compile(r"\b(set-executionpolicy|net\s+user|net\s+localgroup|icacls|takeown|set-acl|schtasks|register-scheduledtask|set-mppreference|netsh)\b", re.IGNORECASE),
    # Downloading / dynamic code execution / nested shells
    re.compile(r"(?<![\w-])(invoke-expression|iex|invoke-webrequest|iwr|invoke-restmethod|irm|curl|wget|start-bitstransfer|bitsadmin|certutil)(?![\w-])", re.IGNORECASE),
    re.compile(r"(?<![\w-])(start-process|saps|start|cmd|powershell|pwsh|wscript|cscript|mshta|rundll32|regsvr32)(?![\w-])", re.IGNORECASE),
    re.compile(r"-(e|en|enc|encodedcommand)\b", re.IGNORECASE),
    re.compile(r"\b(uninstall-package|remove-appxpackage|winget\s+uninstall)\b", re.IGNORECASE),
]

# ALLOWLIST: run_command executes WITHOUT confirmation only if every command in the
# pipeline/statement list is one of these read-only / harmless commands. Anything else
# (unknown cmdlets, executables, scripts, method calls) requires APPROVE in the HUD.
SAFE_COMMANDS = {
    # Read-only filesystem / navigation
    "get-childitem", "gci", "ls", "dir", "get-content", "gc", "cat", "type",
    "get-item", "gi", "get-itemproperty", "gp", "get-location", "gl", "pwd",
    "set-location", "cd", "sl", "push-location", "pop-location", "test-path",
    "resolve-path", "split-path", "join-path", "get-filehash", "tree",
    # System info
    "get-date", "get-process", "ps", "gps", "get-service", "gsv", "get-computerinfo",
    "get-netipaddress", "get-netadapter", "get-netipconfiguration", "get-netconnectionprofile",
    "get-volume", "get-psdrive", "gdr", "get-disk", "get-ciminstance", "gcim",
    "get-wmiobject", "gwmi", "get-hotfix", "get-command", "gcm", "get-help", "get-uptime",
    "get-clipboard", "get-culture", "get-timezone", "get-host", "get-history",
    "get-startapps", "get-printer", "get-localuser",
    # Network diagnostics
    "test-connection", "test-netconnection", "ipconfig", "ping", "nslookup", "tracert",
    "getmac", "netstat", "arp", "resolve-dnsname",
    "whoami", "hostname", "systeminfo", "tasklist", "where.exe", "findstr",
    # Pipeline / formatting
    "measure-object", "measure", "select-object", "select", "where-object", "where", "?",
    "sort-object", "sort", "group-object", "group", "foreach-object", "%",
    "format-table", "ft", "format-list", "fl", "format-wide", "fw", "out-string", "out-host",
    "write-output", "echo", "write", "write-host", "select-string", "sls",
    "convertto-json", "convertfrom-json", "convertto-csv", "set-clipboard",
    # Opening folders / creating folders (non-destructive)
    "invoke-item", "ii", "explorer", "mkdir", "md", "new-item", "ni",
}

# Seconds before an unanswered APPROVE/CANCEL prompt is auto-cancelled
CONFIRM_TIMEOUT_SEC = 30.0

# Seconds E.D.I.T.H. stays in Active Mode (keeping chat window & context open) before returning to Standby
ACTIVE_SESSION_TIMEOUT_SEC = 120.0
