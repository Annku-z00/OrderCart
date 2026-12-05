@echo off
REM ===========================================================================
REM  OrderCart - build the Windows installer
REM
REM  1. runs build.bat      -> dist\OrderCart\  (PyInstaller --onedir bundle)
REM  2. compiles installer\OrderCart.iss with Inno Setup
REM                         -> dist\OrderCart-Setup-<version>.exe
REM
REM  Prerequisites on the BUILD machine:
REM    * Python 3.12 + requirements.txt (same as build.bat)
REM    * Inno Setup 6   ->   winget install JRSoftware.InnoSetup
REM
REM  The setup is per-user (%LOCALAPPDATA%\Programs\OrderCart), so it needs no
REM  administrator rights. It offers the optional "WhatsApp engine" task, which
REM  installs Docker Desktop (one UAC prompt) and starts the WAHA container.
REM ===========================================================================

setlocal

set APP_NAME=OrderCart
set ISS=installer\%APP_NAME%.iss

echo.
echo === OrderCart installer ===
echo.

REM --- 1. PyInstaller bundle -------------------------------------------------
call "%~dp0build.bat"
if errorlevel 1 goto :fail

REM --- 2. version -------------------------------------------------------------
set APP_VERSION=
if exist VERSION set /p APP_VERSION=<VERSION
if not defined APP_VERSION set APP_VERSION=0.0.0
echo [installer] Version %APP_VERSION%

REM --- 3. Inno Setup compiler -------------------------------------------------
set ISCC=
where iscc.exe >nul 2>&1
if not errorlevel 1 for /f "delims=" %%i in ('where iscc.exe') do if not defined ISCC set "ISCC=%%i"
for %%p in (
  "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
  "%ProgramFiles%\Inno Setup 6\ISCC.exe"
  "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
  "C:\InnoSetup6\ISCC.exe"
) do (
  if not defined ISCC if exist "%%~p" set "ISCC=%%~p"
)
if not defined ISCC (
  echo.
  echo *** Inno Setup 6 not found ***
  echo Install it once with:   winget install JRSoftware.InnoSetup
  goto :fail
)

if not exist "%ISS%" (
  echo *** Missing installer script: %ISS% ***
  goto :fail
)
if not exist "dist\%APP_NAME%\%APP_NAME%.exe" (
  echo *** Missing bundle: dist\%APP_NAME%\%APP_NAME%.exe - build.bat did not finish? ***
  goto :fail
)

echo [installer] Compiling %ISS% ...
"%ISCC%" /DMyAppVersion=%APP_VERSION% "%ISS%"
if errorlevel 1 goto :fail

echo.
echo === Installer ready ===
echo.
echo   Setup      : dist\%APP_NAME%-Setup-%APP_VERSION%.exe
echo   Installs to: %%LOCALAPPDATA%%\Programs\%APP_NAME%
echo   Optional   : WhatsApp engine (Docker Desktop + WAHA)
echo.
echo Distribute this single .exe. It needs internet only for the optional
echo Docker/WAHA download; OrderCart's OCR (Google Lens) needs internet at run time.
echo.

endlocal
exit /b 0

:fail
echo.
echo *** INSTALLER BUILD FAILED ***
echo.
endlocal
exit /b 1
