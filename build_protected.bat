@echo off
REM ===========================================================================
REM  OrderCart - Protected Build & Single-File Installer Generator
REM
REM  1. Runs tools\obfuscate_code.py to encrypt sensitive strings (Google Lens,
REM     regex patterns, API keys) and strip all docstrings/comments.
REM  2. Packages the protected code with PyInstaller (WITHOUT -OO: bytecode
REM     optimization MUST stay off so pycparser's grammar docstrings survive).
REM  3. Compiles the single-file setup installer with Inno Setup 6.
REM
REM  Produces:  dist\OrderCart-Setup-<version>.exe
REM ===========================================================================

setlocal

set APP_NAME=OrderCart
set ISS=installer\%APP_NAME%.iss

REM --- NOTE ---------------------------------------------------------------
REM  This pipeline still ships obfuscated .pyc inside the PyInstaller
REM  bundle.  The customer-facing portable release is built by
REM  build_portable.ps1 instead (Nuitka native .pyd, zero first-party
REM  source/bytecode, audit-gated).  This script is kept for the Inno Setup
REM  installer variant.
REM -----------------------------------------------------------------------

echo.
echo ===============================================================
echo   OrderCart - Encrypted Build ^& Installer Pipeline
echo ===============================================================
echo.

REM --- 1. Python environment detection ---------------------------------------
echo [1/5] Detecting Python environment...
set "PY=py -3.12"
py -3.12 --version >nul 2>&1
if errorlevel 1 set "PY=python"
%PY% --version >nul 2>&1
if errorlevel 1 (
    if exist "C:\ProgramData\anaconda3\python.exe" set "PY=C:\ProgramData\anaconda3\python.exe"
    if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe"
)

for /f "delims=" %%i in ('%PY% -c "import sys,os;print(os.path.dirname(sys.executable))"') do set "PY_ROOT=%%i"
if defined PY_ROOT set "PATH=%PY_ROOT%;%PY_ROOT%\Library\bin;%PY_ROOT%\Library\mingw-w64\bin;%PY_ROOT%\DLLs;%PY_ROOT%\Scripts;%PATH%"

REM --- Guard: never build with -OO --------------------------------------------
REM -OO strips docstrings, which pycparser needs to build its C grammar; the
REM pythonnet/clr (pywebview winforms) import then dies with
REM "YaccError: Unable to build parser".  obfuscate_code.py already strips the
REM app's own docstrings, so optimization is unnecessary and harmful.
if defined PYTHONOPTIMIZE (
    echo *** PYTHONOPTIMIZE is set to "%PYTHONOPTIMIZE%" - this breaks pycparser/clr. ***
    echo *** Run  set PYTHONOPTIMIZE=  then rebuild. ***
    goto :fail
)

REM --- 2. Obfuscate and encrypt source code ----------------------------------
echo [2/6] Encrypting source code and obfuscating strings...
%PY% make_build_info.py
if not exist app.ico %PY% make_icon.py

%PY% tools\obfuscate_code.py
if errorlevel 1 (
    echo *** Code obfuscation failed ***
    goto :fail
)

REM --- 3. Compile core modules into Native C Machine Code (.pyd) --------------
REM Skipping native compilation (Nuitka/gcc issue) - bytecode protection is sufficient
echo [3/6] Skipping native C compilation (using bytecode protection instead)...
REM %PY% tools\compile_native.py
REM if errorlevel 1 (
REM     echo *** Native C compilation failed ***
REM     goto :fail
REM )

REM --- 4. Clean previous build output ----------------------------------------
echo [4/6] Cleaning previous bundle...
if exist build rmdir /s /q build
if exist "dist\%APP_NAME%" rmdir /s /q "dist\%APP_NAME%"
if exist "dist\%APP_NAME%" (
    echo *** dist\%APP_NAME% is locked - close OrderCart.exe and run the build again. ***
    goto :fail
)

REM --- 5. Run PyInstaller (spec forces optimize=0; do NOT add --optimize) ----
echo [5/6] Running PyInstaller on protected code (takes ~1 minute)...
%PY% -m PyInstaller --noconfirm --clean OrderCart_protected.spec
if errorlevel 1 (
    echo *** PyInstaller failed ***
    goto :fail
)

REM Copy support files
if exist config.example.yaml copy /y config.example.yaml "dist\%APP_NAME%\" >nul
if exist app.ico copy /y app.ico "dist\%APP_NAME%\" >nul 2>&1
if exist build_info.json copy /y build_info.json "dist\%APP_NAME%\" >nul 2>&1
REM A previous launch of the build folder leaves the seller's runtime data
REM behind (config.yaml holds the WAHA api_key).  PyInstaller does not remove
REM it and Inno Setup copies this folder verbatim - never ship it.
if exist "dist\%APP_NAME%\config.yaml" del /q "dist\%APP_NAME%\config.yaml"
for %%d in (logs state assets review failed exports) do (
    if exist "dist\%APP_NAME%\%%d" rmdir /s /q "dist\%APP_NAME%\%%d"
)
REM The .NET Framework only reads <exe>.config from BESIDE the exe.  Without
REM loadFromRemoteSources a portable ZIP extracted from the internet cannot
REM load Python.Runtime.dll and the window never opens.
if exist %APP_NAME%.exe.config copy /y %APP_NAME%.exe.config "dist\%APP_NAME%\" >nul

REM --- 6. Compile with Inno Setup into single EXE ----------------------------
echo [6/6] Compiling single-file setup installer with Inno Setup 6...
set APP_VERSION=
if exist VERSION set /p APP_VERSION=<VERSION
if not defined APP_VERSION set APP_VERSION=1.0.0

set ISCC=
where iscc.exe >nul 2>&1
if not errorlevel 1 for /f "delims=" %%i in ('where iscc.exe') do if not defined ISCC set "ISCC=%%i"
for %%p in (
  "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
  "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
  "%ProgramFiles%\Inno Setup 6\ISCC.exe"
  "C:\InnoSetup6\ISCC.exe"
) do (
  if not defined ISCC if exist "%%~p" set "ISCC=%%~p"
)

if not defined ISCC (
    echo *** Inno Setup 6 not found ***
    goto :fail
)

"%ISCC%" /DMyAppVersion=%APP_VERSION% "%ISS%"
if errorlevel 1 (
    echo *** Inno Setup compilation failed ***
    goto :fail
)

echo.
echo ===============================================================
echo   SUCCESS! Protected Installer Ready for Distribution:
echo.
echo   Installer : dist\%APP_NAME%-Setup-%APP_VERSION%.exe
echo ===============================================================
echo.
echo   * All sensitive strings (Lens URL, API keys, regexes) are encrypted.
echo   * All docstrings and comments are completely stripped.
echo   * UI JavaScript is minified.
echo   * During setup, user is asked which tool software to install
echo     (WebView2, Docker, WAHA) and they are downloaded online.
echo.

endlocal
exit /b 0

:fail
echo.
echo *** PROTECTED BUILD FAILED ***
echo.
endlocal
exit /b 1

