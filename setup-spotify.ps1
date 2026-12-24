$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $Root "backend\.venv\Scripts\python.exe"
$EnvFile = Join-Path $Root "backend\.env"
$RedirectUri = "http://127.0.0.1:8888/callback"

if (-not (Test-Path $Python)) {
    Write-Host "[ERROR] Virtual environment not found. Run setup-jarvis.ps1 first." -ForegroundColor Red
    exit 1
}

Write-Host "=== E.D.I.T.H. Spotify Premium Voice Control Setup ===" -ForegroundColor Cyan
Write-Host ""
Write-Host "1) Open https://developer.spotify.com/dashboard and log in." -ForegroundColor White
Write-Host "2) Click 'Create app' (any name/description)." -ForegroundColor White
Write-Host "3) Set Redirect URI to:  $RedirectUri" -ForegroundColor Yellow
Write-Host "4) Tick 'Web API', save, then copy your Client ID and Client Secret." -ForegroundColor White
Write-Host ""

$clientId = (Read-Host "Paste Spotify Client ID (or press Enter to reuse existing)").Trim()
$clientSecret = (Read-Host "Paste Spotify Client Secret (or press Enter to reuse existing)").Trim()

if ($clientId -and $clientSecret) {
    # Preserve any other keys already in backend/.env
    $existing = @()
    if (Test-Path $EnvFile) {
        $existing = Get-Content $EnvFile | Where-Object {
            $_ -notmatch '^\s*\uFEFF?SPOTIFY_(CLIENT_ID|CLIENT_SECRET|REDIRECT_URI)\s*='
        }
    }
    $lines = @($existing) + @(
        "SPOTIFY_CLIENT_ID=$clientId",
        "SPOTIFY_CLIENT_SECRET=$clientSecret",
        "SPOTIFY_REDIRECT_URI=$RedirectUri"
    )
    # Write UTF-8 without BOM so Python and other tools read the first key cleanly
    [System.IO.File]::WriteAllLines($EnvFile, [string[]]$lines, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Saved credentials to $EnvFile" -ForegroundColor Green
} elseif (-not (Test-Path $EnvFile)) {
    Write-Host "[ERROR] Both Client ID and Client Secret are required." -ForegroundColor Red
    exit 1
} else {
    Write-Host "Reusing existing credentials in $EnvFile" -ForegroundColor Green
}

Write-Host "`nOpening browser for one-time Spotify sign-in..." -ForegroundColor Cyan
& $Python -c "
import sys
sys.path.insert(0, r'$Root\backend')
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from media_controller import SPOTIFY_CACHE_PATH, SPOTIFY_SCOPES, _get_env

SPOTIFY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
auth = SpotifyOAuth(
    client_id=_get_env('SPOTIFY_CLIENT_ID'),
    client_secret=_get_env('SPOTIFY_CLIENT_SECRET'),
    redirect_uri=_get_env('SPOTIFY_REDIRECT_URI', '$RedirectUri'),
    scope=SPOTIFY_SCOPES,
    cache_path=str(SPOTIFY_CACHE_PATH),
    open_browser=True,
)
sp = spotipy.Spotify(auth_manager=auth)
me = sp.current_user()
print('Connected to Spotify as:', me.get('display_name') or me.get('id'))
"
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Spotify sign-in failed. Double-check your Client ID, Secret, and Redirect URI ($RedirectUri)." -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "`nAll set! Restart E.D.I.T.H. and say: 'Hey Edith, play Starboy on Spotify'" -ForegroundColor Green
