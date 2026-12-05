<#
.SYNOPSIS
    Prepare the WhatsApp engine OrderCart talks to: Docker Desktop + WAHA.

.DESCRIPTION
    Run by the OrderCart installer (optional task) and by the Start Menu
    shortcut "Set up WhatsApp engine".  It:

      1. finds Docker Desktop (or installs it when -InstallDocker is given),
      2. starts the Docker engine and waits for it,
      3. pulls the WAHA image and (re)creates the `ordercart-waha` container,
      4. writes the generated API key + base URL into config.yaml,
      5. waits until the WAHA port answers.

    The API key is written to config.yaml but never to the log.  Nothing
    outside OrderCart's own folder is touched, except Docker itself.

.PARAMETER AppDir
    The OrderCart install folder (defaults to the parent of this script).

.PARAMETER InstallDocker
    Download and install Docker Desktop when the docker CLI is missing.
    That needs an administrator prompt (UAC) and may need a reboot.

.PARAMETER Interactive
    Pause at the end so the window stays readable when launched from the
    Start Menu shortcut.

.PARAMETER Port
    Host port for WAHA (default: read from config.yaml, else 3001).
#>
[CmdletBinding()]
param(
    [string]$AppDir = "",
    [switch]$InstallDocker,
    [switch]$Interactive,
    [int]$Port = 0
)

$ErrorActionPreference = 'Stop'

if (-not $AppDir) { $AppDir = Split-Path -Parent $PSScriptRoot }
if (-not (Test-Path -LiteralPath $AppDir)) {
    Write-Host "OrderCart folder not found: $AppDir" -ForegroundColor Red
    exit 1
}

$logDir = Join-Path $AppDir 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir 'waha-setup.log'
$containerName = 'ordercart-waha'
$imageName = 'devlikeapro/waha'

function Write-Log([string]$Message, [string]$Level = 'INFO') {
    $line = "{0}  {1,-5} {2}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Message
    try { Add-Content -LiteralPath $logFile -Value $line -Encoding utf8 } catch { }
    if ($Level -eq 'ERROR') { Write-Host $Message -ForegroundColor Red }
    elseif ($Level -eq 'WARN') { Write-Host $Message -ForegroundColor Yellow }
    else { Write-Host $Message }
}

function Write-Step([string]$Message) {
    Write-Host ""
    Write-Host "== $Message" -ForegroundColor Cyan
    Write-Log "== $Message"
}

function Stop-Setup([string]$Message) {
    Write-Log $Message 'ERROR'
    if ($Interactive) { Read-Host "Press Enter to close" | Out-Null }
    exit 1
}

# ---------------------------------------------------------------- config.yaml

function Read-ConfigValue([string]$Key) {
    $path = Join-Path $AppDir 'config.yaml'
    if (-not (Test-Path -LiteralPath $path)) { return "" }
    $inBlock = $false
    foreach ($line in Get-Content -LiteralPath $path) {
        if ($line -match '^whatsapp_api:\s*$') { $inBlock = $true; continue }
        if ($inBlock -and $line -match '^\S') { break }
        if ($inBlock -and $line -match ("^\s+" + [regex]::Escape($Key) + ":\s*(.*)$")) {
            return $matches[1].Trim().Trim('"').Trim("'")
        }
    }
    return ""
}

function Set-ConfigValue([string]$Key, [string]$Value) {
    $path = Join-Path $AppDir 'config.yaml'
    if (-not (Test-Path -LiteralPath $path)) {
        $example = Join-Path $AppDir 'config.example.yaml'
        if (Test-Path -LiteralPath $example) {
            Copy-Item -LiteralPath $example -Destination $path
        }
        else {
            $seed = "whatsapp_api:`n  provider: waha`n  base_url: `"http://localhost:$Port`"`n  api_key: `"$Value`"`n"
            Set-Content -LiteralPath $path -Value $seed -Encoding utf8
        }
    }

    $lines = @(Get-Content -LiteralPath $path)
    $inBlock = $false
    $seenBlock = $false
    $seenKey = $false

    for ($i = 0; $i -lt $lines.Count; $i++) {
        $line = $lines[$i]
        if ($line -match '^whatsapp_api:\s*$') {
            $inBlock = $true
            $seenBlock = $true
            continue
        }
        if ($inBlock -and $line -match '^\S') { $inBlock = $false }
        if ($inBlock -and $line -match ("^(\s+)" + [regex]::Escape($Key) + ":\s*")) {
            $lines[$i] = "$($matches[1])$Key`: `"$Value`""
            $seenKey = $true
        }
    }

    if (-not $seenBlock) {
        $lines += 'whatsapp_api:'
        $lines += "  $Key`: `"$Value`""
    }
    elseif (-not $seenKey) {
        # Put the key right after the whatsapp_api: line, before any sub-keys.
        $index = 0
        for ($i = 0; $i -lt $lines.Count; $i++) {
            if ($lines[$i] -match '^whatsapp_api:\s*$') { $index = $i; break }
        }
        $lines = @($lines[0..$index]) + @("  $Key`: `"$Value`"") + @($lines[($index + 1)..($lines.Count - 1)])
    }

    Set-Content -LiteralPath $path -Value $lines -Encoding utf8
}

function New-ApiKey {
    $bytes = New-Object 'System.Byte[]' 24
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
}

# ------------------------------------------------------------------- docker

function Test-DockerCli {
    $cmd = Get-Command docker -ErrorAction SilentlyContinue
    return [bool]$cmd
}

function Test-DockerEngine {
    if (-not (Test-DockerCli)) { return $false }
    try {
        $null = & docker info --format '{{.ServerVersion}}' 2>$null
        return ($LASTEXITCODE -eq 0)
    }
    catch { return $false }
}

function Wait-ForDocker([int]$TimeoutSeconds = 300) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-DockerEngine) { return $true }
        Start-Sleep -Seconds 4
    }
    return $false
}

function Start-DockerDesktop {
    $candidates = @(
        (Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Docker\Docker\Docker Desktop.exe')
    )
    foreach ($exe in $candidates) {
        if ($exe -and (Test-Path -LiteralPath $exe)) {
            Write-Log "Starting Docker Desktop: $exe"
            Start-Process -FilePath $exe | Out-Null
            return $true
        }
    }
    return $false
}

function Install-DockerDesktop {
    $installer = Join-Path $env:TEMP 'DockerDesktopInstaller.exe'
    $url = 'https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe'

    Write-Step 'Downloading Docker Desktop from online (about 600 MB)'
    $downloadSuccess = $false

    # Prefer built-in curl.exe for high-speed download with progress bar
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        Write-Log "Downloading Docker Desktop via curl..."
        & curl.exe -fSL --progress-bar "$url" -o "$installer"
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $installer) -and (Get-Item -LiteralPath $installer).Length -gt 10000000) {
            $downloadSuccess = $true
        }
    }

    if (-not $downloadSuccess) {
        Write-Log "Downloading Docker Desktop via WebClient / Invoke-WebRequest..."
        $oldProgress = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'
        try {
            Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
            $downloadSuccess = $true
        }
        catch {
            Stop-Setup "Could not download Docker Desktop: $($_.Exception.Message)"
        }
        finally {
            $ProgressPreference = $oldProgress
        }
    }

    $signature = Get-AuthenticodeSignature -LiteralPath $installer
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Docker') {
        Stop-Setup 'The downloaded Docker Desktop installer is not validly signed - aborted.'
    }

    Write-Step 'Installing Docker Desktop (accept the Windows administrator prompt)'
    try {
        $proc = Start-Process -FilePath $installer `
            -ArgumentList 'install', '--quiet', '--accept-license' `
            -Verb RunAs -Wait -PassThru
    }
    catch {
        Stop-Setup 'Docker Desktop was not installed (the administrator prompt was declined).'
    }
    if ($proc.ExitCode -ne 0 -and $proc.ExitCode -ne 3010) {
        Stop-Setup "Docker Desktop installer returned $($proc.ExitCode)."
    }
    Write-Log "Docker Desktop installer finished (exit $($proc.ExitCode))."
}

function Get-Docker {
    if (Test-DockerEngine) {
        Write-Log 'Docker engine is already running.'
        return
    }

    if (Test-DockerCli) {
        Write-Step 'Docker is installed but the engine is not running - starting it'
        if (-not (Start-DockerDesktop)) {
            Stop-Setup 'Docker Desktop folder not found. Start Docker Desktop manually and run this again.'
        }
        if (-not (Wait-ForDocker 300)) {
            Stop-Setup 'Docker did not start within 5 minutes. Reboot Windows, start Docker Desktop, then run "Set up WhatsApp engine" again.'
        }
        Write-Log 'Docker engine is up.'
        return
    }

    if (-not $InstallDocker) {
        Stop-Setup 'Docker Desktop is required but not installed. Run "Set up WhatsApp engine" from the Start Menu (it installs Docker for you).'
    }

    Install-DockerDesktop
    Write-Step 'Starting Docker Desktop for the first time (this can take a few minutes)'
    Start-DockerDesktop | Out-Null
    if (-not (Wait-ForDocker 420)) {
        Stop-Setup 'Docker was installed but has not started yet. On a fresh machine, WSL2 may need a reboot: reboot, open Docker Desktop once, then run "Set up WhatsApp engine" again.'
    }
    Write-Log 'Docker engine is up.'
}

function Invoke-Docker([string[]]$Arguments) {
    Write-Log ("docker " + ($Arguments -join ' '))
    & docker @Arguments
    if ($LASTEXITCODE -ne 0) {
        Stop-Setup ("docker " + $Arguments[0] + " failed (exit $LASTEXITCODE).")
    }
}

# --------------------------------------------------------------------- main

Write-Log 'OrderCart WhatsApp engine setup started'
Write-Log "App folder: $AppDir"

# --- 1. decide the URL / port and the API key -----------------------------
$baseUrl = Read-ConfigValue 'base_url'
if ($baseUrl -and $baseUrl -notmatch '://(localhost|127\.0\.0\.1)(:\d+)?/?$') {
    Write-Log "config.yaml points at a remote WhatsApp API ($baseUrl) - no local container needed." 'WARN'
    Write-Host "config.yaml already points at $baseUrl - leaving the local Docker setup alone."
    if ($Interactive) { Read-Host "Press Enter to close" | Out-Null }
    exit 0
}

if ($Port -le 0) {
    if ($baseUrl -match ':(\d+)/?$') { $Port = [int]$matches[1] } else { $Port = 3001 }
}
Write-Log "WAHA will listen on http://localhost:$Port"

$apiKey = Read-ConfigValue 'api_key'
if (-not $apiKey) {
    $apiKey = New-ApiKey
    Write-Log 'Generated a new WAHA API key (stored in config.yaml).'
}

# Make sure config.yaml matches the container we are about to start.
Set-ConfigValue 'base_url' "http://localhost:$Port"
Set-ConfigValue 'api_key' $apiKey
Write-Log 'config.yaml updated (whatsapp_api.base_url / api_key).'

# --- 2. Docker -------------------------------------------------------------
Get-Docker

# --- 3. WAHA -----------------------------------------------------------------
Write-Step "Pulling $imageName (first run downloads about 1 GB)"
Invoke-Docker @('pull', $imageName)

$existing = & docker ps -a --filter "name=^/$containerName$" --format '{{.Names}}' 2>$null
if ($existing) {
    Write-Step "Replacing the existing $containerName container"
    Invoke-Docker @('rm', '-f', $containerName)
}

$dataRoot = Join-Path $AppDir 'waha-data'
New-Item -ItemType Directory -Force -Path (Join-Path $dataRoot 'sessions') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $dataRoot 'files') | Out-Null

Write-Step 'Starting WAHA'
Invoke-Docker @(
    'run', '-d',
    '--name', $containerName,
    '--restart', 'unless-stopped',
    '-p', "${Port}:3000",
    '-e', "WAHA_API_KEY=$apiKey",
    '-e', 'WHATSAPP_DEFAULT_ENGINE=WEBJS',
    '-e', 'WHATSAPP_FILES_LIFETIME=0',
    '-e', 'WHATSAPP_DOWNLOAD_MEDIA=true',
    '-v', "$dataRoot\sessions:/app/.sessions",
    '-v', "$dataRoot\files:/tmp/whatsapp-files",
    $imageName
)

# --- 4. wait for the port ---------------------------------------------------
Write-Step 'Waiting for WAHA to answer'
$deadline = (Get-Date).AddSeconds(180)
$ready = $false
while ((Get-Date) -lt $deadline) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $client.Connect('127.0.0.1', $Port)
        if ($client.Connected) { $ready = $true; break }
    }
    catch { }
    finally { $client.Dispose() }
    Start-Sleep -Seconds 3
}

if (-not $ready) {
    Write-Log 'WAHA did not open its port in time. Check the container log with: docker logs ordercart-waha' 'WARN'
    Write-Host ""
    Write-Host "WAHA is starting but the port is not open yet." -ForegroundColor Yellow
    Write-Host "Check it in a minute with:  docker logs $containerName" -ForegroundColor Yellow
}
else {
    Write-Log "WAHA is listening on http://localhost:$Port"
}

Write-Host ""
Write-Host "WhatsApp engine ready: http://localhost:$Port" -ForegroundColor Green
Write-Host "API key: saved in config.yaml (not shown here)."
Write-Host ""
Write-Host "Next: open OrderCart, go to Settings -> WhatsApp accounts,"
Write-Host "press the QR button and link the phone."
Write-Host ""

if ($Interactive) { Read-Host "Press Enter to close" | Out-Null }
exit 0
