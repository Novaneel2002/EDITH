$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $Root "backend\.venv\Scripts\python.exe"
$Backend = Join-Path $Root "backend\server.py"
$Hud = Join-Path $Root "hud\edith_hud.py"
$LogDir = Join-Path $Root "logs"

if (-not (Test-Path $Python)) {
    Write-Error "Virtual environment not found at $Python. Run setup-edith.ps1 first."
    exit 1
}
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Stop-EdithProcesses {
    param([switch]$IncludeLaunchers)

    $rootEsc = [regex]::Escape($Root)

    if ($IncludeLaunchers) {
        Get-CimInstance Win32_Process -Filter "Name LIKE 'powershell%'" -ErrorAction SilentlyContinue | Where-Object {
            $_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine -match ($rootEsc + '\\start-edith\.ps1')
        } | ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }

    $pyPattern = $rootEsc + '\\(backend\\server\.py|hud\\edith_hud\.py)'
    $targets = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and $_.CommandLine -match $pyPattern
    })
    foreach ($proc in $targets) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }

    # Wait briefly so stopped processes release backend.log and port 8765 before restarting
    if ($targets.Count -gt 0) {
        $deadline = (Get-Date).AddSeconds(3)
        while ((Get-Date) -lt $deadline) {
            $alive = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue | Where-Object {
                $_.CommandLine -and $_.CommandLine -match $pyPattern
            })
            if ($alive.Count -eq 0) { break }
            Start-Sleep -Milliseconds 150
        }
    }
}

# Prevent duplicate E.D.I.T.H. instances if launched again (path-independent: works from any folder)
Stop-EdithProcesses -IncludeLaunchers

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
$hudErrLog = Join-Path $LogDir "hud.err.log"
try {
    & $Python $Hud 2> $hudErrLog
} finally {
    Write-Host "[E.D.I.T.H.] Shutting down backend..." -ForegroundColor DarkCyan
    if ($backendProc -and -not $backendProc.HasExited) {
        Stop-Process -Id $backendProc.Id -Force -ErrorAction SilentlyContinue
    }
    Stop-EdithProcesses
}
