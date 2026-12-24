$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $Root "backend\.venv\Scripts\python.exe"
$Backend = Join-Path $Root "backend\server.py"
$Hud = Join-Path $Root "hud\jarvis_hud.py"
$LogDir = Join-Path $Root "logs"

if (-not (Test-Path $Python)) {
    Write-Error "Virtual environment not found at $Python. Run setup-jarvis.ps1 first."
    exit 1
}
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Prevent duplicate E.D.I.T.H. instances if launched again (path-independent: works from any folder)
$rootPattern = [regex]::Escape($Root) + '\\(backend\\server\.py|hud\\jarvis_hud\.py)'
Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" | Where-Object {
    $_.CommandLine -and $_.CommandLine -match $rootPattern
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

# Start Ollama in the background if installed and not already running
if (-not $env:OLLAMA_MODELS) {
    $userOllamaModels = [Environment]::GetEnvironmentVariable("OLLAMA_MODELS", "User")
    if ($userOllamaModels) { $env:OLLAMA_MODELS = $userOllamaModels }
}
$ollama = Get-Command ollama -ErrorAction SilentlyContinue
$ollamaPath = if ($ollama) { $ollama.Source } elseif (Test-Path "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe") { "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" } else { $null }
if ($ollamaPath) {
    $ollamaRunning = Get-Process -Name "ollama*" -ErrorAction SilentlyContinue
    if (-not $ollamaRunning) {
        Write-Host "[E.D.I.T.H.] Starting local Ollama server..." -ForegroundColor Cyan
        Start-Process -FilePath $ollamaPath -ArgumentList "serve" -WindowStyle Hidden
        # The backend retries the Ollama health check for ~15s, so no long sleep is needed here
    }
} else {
    Write-Host "[E.D.I.T.H.] Warning: Ollama is not installed yet. Install from https://ollama.com/download and run: ollama pull qwen2.5:3b" -ForegroundColor Yellow
}

Write-Host "[E.D.I.T.H.] Launching local AI backend (logs: $LogDir)..." -ForegroundColor Cyan
# Backend runs hidden, so capture its output - otherwise startup errors are invisible.
$backendProc = Start-Process -FilePath $Python `
    -ArgumentList "-u", "`"$Backend`"" `
    -WorkingDirectory (Join-Path $Root "backend") `
    -RedirectStandardOutput (Join-Path $LogDir "backend.log") `
    -RedirectStandardError (Join-Path $LogDir "backend.err.log") `
    -PassThru -WindowStyle Hidden

Start-Sleep -Milliseconds 800
if ($backendProc.HasExited) {
    Write-Host "[E.D.I.T.H.] Backend exited immediately (code $($backendProc.ExitCode)). See $LogDir\backend.err.log" -ForegroundColor Red
}

Write-Host "[E.D.I.T.H.] Launching HUD..." -ForegroundColor Cyan
try {
    & $Python $Hud
} finally {
    if ($backendProc -and -not $backendProc.HasExited) {
        Write-Host "[E.D.I.T.H.] Shutting down backend..." -ForegroundColor DarkCyan
        Stop-Process -Id $backendProc.Id -Force -ErrorAction SilentlyContinue
    }
}
