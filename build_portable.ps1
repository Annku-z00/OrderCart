<#
.SYNOPSIS
    Build the protected, portable OrderCart release.

.DESCRIPTION
    Wrapper around tools\build_portable.py.  It locates a 64-bit Python 3.12,
    puts Anaconda's DLL folders on PATH (libexpat, libffi, tcl/tk), refuses a
    PYTHONOPTIMIZE build (-OO breaks pycparser/pythonnet) and then runs the
    Python driver, which does the real work:

        1. obfuscate + encrypt the application source
        2. compile every first-party module to native .pyd with Nuitka
        3. package with PyInstaller
        4. assemble dist\OrderCart_Portable\ and zip it

.PARAMETER SkipNative
    Debug only: ship obfuscated bytecode instead of native modules.

.PARAMETER NoZip
    Skip dist\OrderCart_Portable_v<APP_VERSION>.zip and dist\SHA256SUMS.txt.

.PARAMETER KeepStage
    Keep build\portable_stage and build\pyinstaller_work for inspection.

.EXAMPLE
    .\build_portable.ps1
    .\build_portable.ps1 -NoZip -KeepStage
#>
[CmdletBinding()]
param(
    [switch]$SkipNative,
    [switch]$NoZip,
    [switch]$KeepStage
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Definition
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
Write-Host "==============================================="
Write-Host "  OrderCart - portable protected build"
Write-Host "==============================================="
Write-Host ""

$Python = Find-Python
if ($null -eq $Python) {
    Write-Host "*** No Python found. Install Python 3.12 (64-bit) and retry. ***"
    exit 1
}

$Exe = $Python.Exe
$PrefixArgs = $Python.Prefix
$Version = & $Exe @PrefixArgs -c "import sys; print(sys.version.split()[0]); print(64 if sys.maxsize > 2**32 else 32)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "*** Python could not be started. ***"
    exit 1
}
Write-Host "Python : $($Version -join ' / ')  ($Exe $($PrefixArgs -join ' '))"

# The release version lives in updater.py (APP_VERSION) and is mirrored into
# VERSION by the driver.  Read it here too, so the printed artefact names can
# never drift from the ZIP the in-app updater expects.
$AppVersion = (& $Exe @PrefixArgs -c "import updater; print(updater.APP_VERSION)").Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($AppVersion)) {
    Write-Host "*** Could not read updater.APP_VERSION. ***"
    exit 1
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

$DriverArgs = @("tools\build_portable.py")
if ($SkipNative) { $DriverArgs += "--skip-native" }
if ($NoZip) { $DriverArgs += "--no-zip" }
if ($KeepStage) { $DriverArgs += "--keep-stage" }

& $Exe @PrefixArgs @DriverArgs
$Code = $LASTEXITCODE

# Mandatory post-build audit: neonize must ship with its native core.
if ($Code -eq 0) {
    $Internal = Join-Path $Root "dist\OrderCart_Portable\_internal"
    $NeonizeDir = Join-Path $Internal "neonize"
    if (-not (Test-Path $NeonizeDir)) {
        Write-Host "*** AUDIT FAILED: neonize missing from $Internal ***"
        exit 1
    }
    $Dll = Get-ChildItem -Path $NeonizeDir -Recurse -Filter "*.dll" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $Dll) {
        Write-Host "*** AUDIT FAILED: neonize native .dll missing ***"
        exit 1
    }
    Write-Host "Audit     : neonize present ($($Dll.FullName))"
}

Write-Host ""
if ($Code -eq 0) {
    Write-Host "Release  : dist\OrderCart_Portable\"
    Write-Host "Archive  : dist\OrderCart_Portable_v$AppVersion.zip"
    Write-Host "Checksums: dist\SHA256SUMS.txt"
} else {
    Write-Host "*** BUILD FAILED - see the messages above. ***"
}
exit $Code
