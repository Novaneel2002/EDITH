$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$BackendDir = Join-Path $Root "backend"
$VenvDir = Join-Path $BackendDir ".venv"
$Python = Join-Path $VenvDir "Scripts\python.exe"
$Reqs = Join-Path $BackendDir "requirements.txt"
$StartScript = Join-Path $Root "start-edith.ps1"
$SpotifyScript = Join-Path $Root "setup-spotify.ps1"

$WhisperModel = if ($env:EDITH_WHISPER_MODEL) { $env:EDITH_WHISPER_MODEL } else { "large-v3-turbo" }
$TtsVoice     = if ($env:EDITH_TTS_VOICE)      { $env:EDITH_TTS_VOICE }      else { "en_US-lessac-medium" }
$LlmModel     = if ($env:EDITH_LLM_MODEL)     { $env:EDITH_LLM_MODEL }     else { "qwen2.5:3b" }
$OllamaUrl    = if ($env:EDITH_OLLAMA_URL)    { $env:EDITH_OLLAMA_URL.TrimEnd("/") } else { "http://127.0.0.1:11434" }

$hasWarnings = $false

# In Windows PowerShell 5.1, $ErrorActionPreference does NOT stop on native-exe failures,
# so check $LASTEXITCODE explicitly after every external command.
function Assert-LastExit([string]$step) {
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] $step failed (exit code $LASTEXITCODE). Setup aborted." -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

function Test-Python310Plus([string]$exe, [string[]]$extraArgs = @()) {
    try {
        $info = & $exe @extraArgs -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}'); print(sys.executable); sys.exit(0 if sys.version_info >= (3, 10) else 2)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $info.Count -ge 2) {
            return @{ Version = $info[0].Trim(); Path = $info[1].Trim() }
        }
    } catch { }
    return $null
}

function Find-SystemPython {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") {
        $res = Test-Python310Plus $cmd.Source
        if ($res) { return $res }
    }
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $res = Test-Python310Plus $pyLauncher.Source @("-3")
        if ($res) { return $res }
    }
    return $null
}

function Test-OllamaReady([string]$url) {
    try {
        Invoke-RestMethod -Uri "$url/api/tags" -TimeoutSec 2 | Out-Null
        return $true
    } catch {
        return $false
    }
}

Write-Host "=== E.D.I.T.H. v0.1 Local Setup ===" -ForegroundColor Cyan

Write-Host "[1/5] Checking Python 3.10+ virtual environment..." -ForegroundColor Cyan
if (-not (Test-Path $Python)) {
    $sysPy = Find-SystemPython
    if (-not $sysPy) {
        Write-Host "[ERROR] Python 3.10+ not found on PATH or via 'py -3' (the Microsoft Store stub doesn't count)." -ForegroundColor Red
        Write-Host "Install from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') and re-run." -ForegroundColor Yellow
        exit 1
    }
    Write-Host "      Using Python $($sysPy.Version) ($($sysPy.Path))" -ForegroundColor DarkGray
    & $sysPy.Path -m venv $VenvDir
    Assert-LastExit "Creating virtual environment"
} else {
    $venvPy = Test-Python310Plus $Python
    if (-not $venvPy) {
        Write-Host "[ERROR] Existing venv at $VenvDir is broken or older than Python 3.10." -ForegroundColor Red
        Write-Host "Delete '$VenvDir' and re-run this script." -ForegroundColor Yellow
        exit 1
    }
    Write-Host "      venv already exists (Python $($venvPy.Version))." -ForegroundColor DarkGray
}

Write-Host "[2/5] Installing Python packages (PySide6, faster-whisper, Piper TTS, etc.)..." -ForegroundColor Cyan
if (-not (Test-Path $Reqs)) {
    Write-Host "[ERROR] Requirements file not found: $Reqs" -ForegroundColor Red
    exit 1
}
& $Python -m pip install --upgrade pip
Assert-LastExit "Upgrading pip"
& $Python -m pip install -r $Reqs
Assert-LastExit "Installing requirements"

Write-Host "[3/5] Pre-downloading offline Whisper STT model ($WhisperModel)..." -ForegroundColor Cyan
& $Python -c "import os, sys; from faster_whisper import WhisperModel; cache = os.path.join(sys.argv[2], 'models', 'whisper'); os.makedirs(cache, exist_ok=True); WhisperModel(sys.argv[1], device='cpu', compute_type='int8', download_root=cache); print(f'Whisper model cached offline: {sys.argv[1]}')" $WhisperModel $BackendDir
Assert-LastExit "Downloading Whisper model"

Write-Host "[4/5] Pre-downloading offline Piper TTS voice ($TtsVoice)..." -ForegroundColor Cyan
& $Python -c "import sys; sys.path.insert(0, sys.argv[1]); from tts_engine import TTSEngine; onnx, _ = TTSEngine()._ensure_voice_files(); print(f'Piper voice cached offline: {onnx.name}')" $BackendDir
Assert-LastExit "Downloading Piper TTS voice"

Write-Host "[5/5] Checking local Ollama LLM ($LlmModel)..." -ForegroundColor Cyan
$ollama = Get-Command ollama -ErrorAction SilentlyContinue
$ollamaPath = if ($ollama) { $ollama.Source } elseif (Test-Path "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe") { "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" } else { $null }
if (-not $ollamaPath) {
    $hasWarnings = $true
    Write-Host "[WARN] Ollama is not installed yet." -ForegroundColor Yellow
    Write-Host "       1) Download & install Ollama (free): https://ollama.com/download" -ForegroundColor Yellow
    Write-Host "       2) Then run: ollama pull $LlmModel" -ForegroundColor Yellow
} else {
    if (-not (Test-OllamaReady $OllamaUrl)) {
        Write-Host "      Starting local Ollama server..." -ForegroundColor DarkGray
        Start-Process -FilePath $ollamaPath -ArgumentList "serve" -WindowStyle Hidden
        $ready = $false
        for ($i = 0; $i -lt 10; $i++) {
            Start-Sleep -Seconds 1
            if (Test-OllamaReady $OllamaUrl) { $ready = $true; break }
        }
        if (-not $ready) {
            Write-Host "[WARN] Ollama server did not respond within 10s; attempting pull anyway..." -ForegroundColor Yellow
        }
    }
    Write-Host "      Pulling local LLM ($LlmModel)..." -ForegroundColor Cyan
    & $ollamaPath pull $LlmModel
    if ($LASTEXITCODE -ne 0) {
        $hasWarnings = $true
        Write-Host "[WARN] 'ollama pull $LlmModel' failed. Make sure Ollama is running, then run: ollama pull $LlmModel" -ForegroundColor Yellow
    }
}

# Quick microphone sanity check (non-fatal)
$micCheck = & $Python -c "import sounddevice as sd; devs = [d['name'] for d in sd.query_devices() if d['max_input_channels'] > 0]; print(devs[0] if devs else '')" 2>$null
if ($LASTEXITCODE -eq 0 -and $micCheck) {
    Write-Host "      Microphone detected: $micCheck" -ForegroundColor DarkGray
} else {
    $hasWarnings = $true
    Write-Host "[WARN] No microphone input device detected. Check Windows Privacy > Microphone settings before using voice commands." -ForegroundColor Yellow
}

if ($hasWarnings) {
    Write-Host "`nSetup finished with warnings (see above). You can still launch E.D.I.T.H. with:" -ForegroundColor Yellow
} else {
    Write-Host "`nSetup complete! Launch E.D.I.T.H. anytime with:" -ForegroundColor Green
}
Write-Host "  powershell -ExecutionPolicy Bypass -File `"$StartScript`"" -ForegroundColor White
if (Test-Path $SpotifyScript) {
    Write-Host "Optional — set up Spotify Premium voice control:" -ForegroundColor DarkGray
    Write-Host "  powershell -ExecutionPolicy Bypass -File `"$SpotifyScript`"" -ForegroundColor DarkGray
}
