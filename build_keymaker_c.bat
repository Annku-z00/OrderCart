@echo off
REM ===========================================================================
REM  build_keymaker_c.bat - build the native KeyMaker.exe (Win32, no Python GUI)
REM
REM  Produces:  admin_keymaker\KeyMaker.exe   (~60 KB, single file, no console)
REM
REM  Needs a C compiler.  Prefers gcc (MinGW-w64), falls back to MSVC cl.exe.
REM  Install MinGW-w64 with:   winget install BrechtSanders.WinLibs.POSIX.UCRT
REM ===========================================================================
setlocal enabledelayedexpansion

cd /d "%~dp0"
set SRC=admin_keymaker\KeyMaker.c
set OUT=admin_keymaker\KeyMaker.exe

if not exist "%SRC%" (
    echo [x] %SRC% not found - run this from the project folder.
    exit /b 1
)

REM --- a running KeyMaker.exe locks the output -------------------------------
REM Windows refuses to relink an exe that is still open and gcc reports the
REM bare "Permission denied" - which reads like a compiler error.  Say so.
tasklist /FI "IMAGENAME eq KeyMaker.exe" 2>nul | findstr /I /C:"KeyMaker.exe" >nul
if not errorlevel 1 (
    echo [x] KeyMaker.exe is running - close it and run this again.
    echo     ^(Windows will not overwrite a running executable.^)
    exit /b 1
)

REM --- find a compiler -------------------------------------------------------
set "GCC="
where gcc >nul 2>&1 && set "GCC=gcc"
if not defined GCC (
    for /d %%D in ("%LOCALAPPDATA%\Microsoft\WinGet\Packages\BrechtSanders.WinLibs*") do (
        if exist "%%D\mingw64\bin\gcc.exe" set "GCC=%%D\mingw64\bin\gcc.exe"
    )
)

if defined GCC (
    echo [1/2] Building with GCC: !GCC!
    "!GCC!" "%SRC%" -o "%OUT%" ^
        -mwindows -O2 -s -std=gnu99 ^
        -lcomctl32 -lwinhttp -lcrypt32 -lbcrypt -lshlwapi -lshell32 -lgdi32 -luser32
    if errorlevel 1 goto :fail
    goto :done
)

REM --- MSVC fallback ---------------------------------------------------------
where cl >nul 2>&1
if errorlevel 1 (
    echo [x] No compiler found.
    echo     Install MinGW-w64:  winget install BrechtSanders.WinLibs.POSIX.UCRT
    echo     ...or run this from a "Developer Command Prompt for VS".
    exit /b 1
)

echo [1/2] Building with MSVC...
cl /nologo /O2 /GS- /utf-8 /DUNICODE /D_UNICODE /DWIN32_LEAN_AND_MEAN ^
   /Fe:"%OUT%" "%SRC%" ^
   /link /SUBSYSTEM:WINDOWS comctl32.lib winhttp.lib crypt32.lib bcrypt.lib ^
         shlwapi.lib shell32.lib gdi32.lib user32.lib
if errorlevel 1 goto :fail

:done
echo [2/2] Built %OUT%
for %%F in ("%OUT%") do echo      size: %%~zF bytes
echo.
echo Ship these three files together:
echo      KeyMaker.exe
echo      sign_cli.py          (the RSA signer - keep private.pem beside it)
echo      private.pem          (NEVER hand this to a customer)
exit /b 0

:fail
echo [x] Build failed.
exit /b 1
