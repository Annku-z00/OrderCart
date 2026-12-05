<#
.SYNOPSIS
    Build the customer release: OrderCart_v<version>_Win64.zip

.DESCRIPTION
    One command, no arguments needed.  Locates a 64-bit Python 3.12, puts
    Anaconda's DLL folders on PATH (libexpat / libffi / tcl live there, not in
    the interpreter folder), refuses PYTHONOPTIMIZE (-OO breaks pycparser ->
    pythonnet -> pywebview), and then runs build_pipeline\build_release.py,
    which does the real work:

        1. preflight (python, spec, PyInstaller, Nuitka, node/npx)
        2. protection pass  (docstrings/asserts/logs stripped, strings encrypted)
        3. front-end hardening (javascript-obfuscator + CSS/HTML comments)
        4. native compilation (Nuitka -> .pyd, no .py/.pyc of ours)
        5. PyInstaller --onedir --noconsole (UPX off, optimize=0)
        6. assembly (VC++ runtime, README.txt, asset manifest)
        7. audit (no source/bytecode/secrets/dev paths)
        8. archive (max deflate) + SHA256SUMS.txt
        9. verification (extract the ZIP, --self-test, window smoke test)

    Nothing is published unless every stage succeeds: dist\OrderCart\ and the
    ZIP stay untouched on a failed audit.

.PARAMETER SkipNative
    Debug only: ship obfuscated .pyc instead of Nuitka .pyd.  Never publish.

.PARAMETER NoZip
    Stop after the audit: no ZIP and no verification pass.

.PARAMETER KeepStage
    Keep build\release\ (PyInstaller output, logs, report) for inspection.

.PARAMETER StageOnly
    Stop right after PyInstaller, before assembly.

.PARAMETER NoGuiVerify
    Do not open the window during verification (CI / RDP session).

.PARAMETER GuiVerify
    Open the window even if an OrderCart.exe is already running.  That running
    copy owns the WhatsApp session, so this is off by default.

.PARAMETER Version
    Override the release version (default: updater.APP_VERSION, e.g. 2.3.0).

.EXAMPLE
    .\build_pipeline\build.ps1
    .\build_pipeline\build.ps1 -KeepStage -NoGuiVerify
#>
[CmdletBinding()]
param(
    [switch]$SkipNative,
    [switch]$NoZip,
    [switch]$KeepStage,
    [switch]$StageOnly,
    [switch]$NoGuiVerify,
    [switch]$GuiVerify,
    [string]$Version = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Definition)
Set-Location $Root

function Find-Python {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3.12 --version *> $null
        if ($LASTEXITCODE -eq 0) {
            return @{ Exe = "py"; Prefix = @("-3.12") }
        }
    }
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "C:\ProgramData\anaconda3\python.exe",
        "$env:USERPROFILE\anaconda3\python.exe"
    )
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) {
            return @{ Exe = $candidate; Prefix = @() }
        }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        return @{ Exe = "python"; Prefix = @() }
    }
    return $null
}

Write-Host ""
Write-Host "================================================="
Write-Host "  OrderCart - protected portable release builder"
Write-Host "================================================="
Write-Host ""

$Python = Find-Python
if ($null -eq $Python) {
    Write-Host "*** No Python found. Install Python 3.12 (64-bit) and retry. ***"
    exit 1
}

$Exe = $Python.Exe
$PrefixArgs = $Python.Prefix
$VersionInfo = & $Exe @PrefixArgs -c "import sys; print(sys.version.split()[0]); print(64 if sys.maxsize > 2**32 else 32)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "*** Python could not be started. ***"
    exit 1
}
Write-Host "Python : $($VersionInfo -join ' / ')  ($Exe $($PrefixArgs -join ' '))"

if ([string]::IsNullOrWhiteSpace($Version)) {
    $AppVersion = (& $Exe @PrefixArgs -c "import updater; print(updater.APP_VERSION)").Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($AppVersion)) {
        Write-Host "*** Could not read updater.APP_VERSION. ***"
        exit 1
    }
} else {
    $AppVersion = $Version.Trim()
}
Write-Host "Version: $AppVersion"

if ($env:PYTHONOPTIMIZE) {
    Write-Host "*** PYTHONOPTIMIZE is set to '$env:PYTHONOPTIMIZE' - it breaks pycparser/pythonnet. ***"
    Write-Host "*** Run  Remove-Item Env:PYTHONOPTIMIZE  then rebuild. ***"
    exit 1
}

# Anaconda keeps libexpat.dll / libffi / tcl outside the interpreter folder.
$SitePrefix = (& $Exe @PrefixArgs -c "import sys; print(sys.prefix)").Trim()
foreach ($Path in @(
        $SitePrefix,
        (Join-Path $SitePrefix "Library\bin"),
        (Join-Path $SitePrefix "Library\mingw-w64\bin"),
        (Join-Path $SitePrefix "DLLs"),
        (Join-Path $SitePrefix "Scripts"))) {
    if (Test-Path $Path) {
        $env:PATH = "$Path;$env:PATH"
    }
}

# Build dependencies (the driver preflights them too, with clearer messages).
& $Exe @PrefixArgs -c "import PyInstaller, nuitka, webview" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing build dependencies..."
    & $Exe @PrefixArgs -m pip install --disable-pip-version-check -r requirements.txt nuitka
    if ($LASTEXITCODE -ne 0) {
        Write-Host "*** dependency installation failed ***"
        exit 1
    }
}

$DriverArgs = @("build_pipeline\build_release.py", "--version", $AppVersion)
if ($SkipNative) {
    Write-Host ""
    Write-Host "*** WARNING: -SkipNative ships obfuscated .pyc instead of Nuitka .pyd. ***" -ForegroundColor Red
    Write-Host "***          This is a DEBUG build. Never publish it.                    ***" -ForegroundColor Red
    Write-Host ""
    $env:ORDERCART_ALLOW_SKIP_NATIVE = "1"
    $DriverArgs += "--skip-native"
}
if ($NoZip) { $DriverArgs += "--no-zip" }
if ($KeepStage) { $DriverArgs += "--keep-stage" }
if ($StageOnly) { $DriverArgs += "--stage-only" }
if ($NoGuiVerify) { $DriverArgs += "--no-gui-verify" }
if ($GuiVerify) { $DriverArgs += "--gui-verify" }

& $Exe @PrefixArgs @DriverArgs
$Code = $LASTEXITCODE

# Mandatory post-build audit: neonize must ship with its native core, and the
# archive must exist in the shape the in-app updater downloads.
if ($Code -eq 0 -and -not $NoZip -and -not $StageOnly) {
    $Release = Join-Path $Root "dist\OrderCart"
    $NeonizeDir = Join-Path $Release "_internal\neonize"
    if (-not (Test-Path $NeonizeDir)) {
        Write-Host "*** AUDIT FAILED: neonize missing from $NeonizeDir ***"
        exit 1
    }
    $Dll = Get-ChildItem -Path $NeonizeDir -Recurse -Filter "*.dll" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $Dll) {
        Write-Host "*** AUDIT FAILED: neonize native .dll missing ***"
        exit 1
    }
    Write-Host "Audit     : neonize present ($($Dll.Name))"

    $Zip = Join-Path $Root "dist\OrderCart_v${AppVersion}_Win64.zip"
    if (-not (Test-Path $Zip)) {
        Write-Host "*** AUDIT FAILED: $Zip was not created ***"
        exit 1
    }
    # Installs older than 2.3.0 only accept the legacy asset name, so a release
    # without it shows an Update button that cannot download anything.
    $LegacyZip = Join-Path $Root "dist\OrderCart_Portable_v${AppVersion}.zip"
    if (-not (Test-Path $LegacyZip)) {
        Write-Host "*** AUDIT FAILED: $LegacyZip was not created (legacy updater asset) ***"
        exit 1
    }
    $Sums = Join-Path $Root "dist\SHA256SUMS.txt"
    if (-not (Test-Path $Sums)) {
        Write-Host "*** AUDIT FAILED: $Sums was not created ***"
        exit 1
    }
    $SumsText = Get-Content -LiteralPath $Sums -Raw
    foreach ($Name in @([System.IO.Path]::GetFileName($Zip), [System.IO.Path]::GetFileName($LegacyZip))) {
        if ($SumsText -notmatch [regex]::Escape($Name)) {
            Write-Host "*** AUDIT FAILED: SHA256SUMS.txt has no entry for $Name ***"
            exit 1
        }
    }
    $Manifest = Join-Path $Release "asset_manifest.json"
    if (-not (Test-Path $Manifest)) {
        Write-Host "*** AUDIT FAILED: $Manifest is missing (runtime integrity is off) ***"
        exit 1
    }
    # 2.2.0-era updaters replaced only OrderCart.exe and _internal\.  The
    # fallback copy is what keeps an upgraded install's integrity check alive.
    $InternalManifest = Join-Path $Release "_internal\asset_manifest.json"
    if (-not (Test-Path $InternalManifest)) {
        Write-Host "*** AUDIT FAILED: $InternalManifest is missing (2.2.0 upgrade fallback) ***"
        exit 1
    }
    Write-Host "Audit     : both archives + SHA256SUMS + root/_internal asset manifests present"
}

Write-Host ""
if ($Code -eq 0) {
    if (-not $NoZip -and -not $StageOnly) {
        Write-Host "Release  : dist\OrderCart\"
        Write-Host "Archive  : dist\OrderCart_v${AppVersion}_Win64.zip"
        Write-Host "Checksums: dist\SHA256SUMS.txt"
    } else {
        Write-Host "Release  : dist\OrderCart\ (no archive)"
    }
} else {
    Write-Host "*** BUILD FAILED - see the messages above. ***"
}
exit $Code

