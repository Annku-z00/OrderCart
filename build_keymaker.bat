@echo off
REM ===========================================================================
REM  KeyMaker - one-click PyInstaller build (the seller's licence tool)
REM
REM  Produces:  dist\AdminKeyMaker\AdminKeyMaker.exe  (--onedir, no console)
REM
REM  Run this from the project folder:   build_keymaker.bat
REM
REM  Never copy private.pem / clients.json / git.json INTO the bundle:
REM  KeyMaker reads them from the folder that holds the exe (see
REM  admin_keymaker.app.default_folder), and the signing key must not travel
REM  with a build you hand to anyone.
REM ===========================================================================

setlocal

set APP_NAME=AdminKeyMaker
set SPEC=admin_keymaker\%APP_NAME%.spec

echo.
echo === KeyMaker build (seller tool) ===
echo.

set "PY=py -3.12"
py -3.12 --version >nul 2>&1
if errorlevel 1 set "PY=python"
%PY% --version >nul 2>&1
if errorlevel 1 (
    if exist "C:\ProgramData\anaconda3\python.exe" set "PY=C:\ProgramData\anaconda3\python.exe"
    if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe"
)
for /f "delims=" %%i in ('%PY% -c "import sys,os;print(os.path.dirname(sys.executable))"') do set "PY_ROOT=%%i"
if defined PY_ROOT set "PATH=%PY_ROOT%;%PY_ROOT%\Library\bin;%PY_ROOT%\DLLs;%PY_ROOT%\Scripts;%PATH%"

echo [1/4] Checking build tools...
%PY% -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo      PyInstaller not found - installing...
    %PY% -m pip install pyinstaller
    if errorlevel 1 goto :fail
)
if not exist "%SPEC%" (
    echo      %SPEC% missing - cannot build.
    goto :fail
)

echo [2/4] Cleaning previous build...
if exist "dist\%APP_NAME%" rmdir /s /q "dist\%APP_NAME%"
if exist "dist\%APP_NAME%" (
    echo      dist\%APP_NAME% is locked - close AdminKeyMaker.exe and try again.
    goto :fail
)

echo [3/4] Running PyInstaller...
REM build\ is shared with the OrderCart build; only KeyMaker's own work folder
REM is removed so a parallel OrderCart output is left alone.
if exist "build\%APP_NAME%" rmdir /s /q "build\%APP_NAME%"
%PY% -m PyInstaller --noconfirm --clean --distpath dist --workpath build\%APP_NAME% "%SPEC%"
if errorlevel 1 goto :fail

echo [4/4] Preparing the seller's folder...
REM The key and the client list stay OUT of the build - this only makes the
REM bundle ready to receive them.
if exist "admin_keymaker\clients.json" (
    echo      NOTE: clients.json stays in admin_keymaker\ - copy it next to the
    echo            exe only if you want one folder to hand over.
)

echo.
echo === Build complete ===
echo.
echo   Executable : dist\%APP_NAME%\%APP_NAME%.exe
echo.
echo Before first use, run once (from the project folder):
echo     py -3.12 tools\generate_msguard_keys.py
echo then copy admin_keymaker\private.pem and admin_keymaker\clients.json
echo next to dist\%APP_NAME%\%APP_NAME%.exe and press Publish.
echo.
endlocal
exit /b 0

:fail
echo.
echo *** BUILD FAILED ***
echo.
endlocal
exit /b 1
