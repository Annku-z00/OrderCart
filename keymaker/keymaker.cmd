@echo off
REM Run OrderCart KeyMaker from anywhere.  The data files live next to this
REM script (keymaker\clients.json, private.key, public.key, version.json).
setlocal
pushd "%~dp0.."
py -3.12 -m keymaker %*
set "code=%ERRORLEVEL%"
popd
exit /b %code%
