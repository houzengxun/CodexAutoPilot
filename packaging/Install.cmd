@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "CPU=%PROCESSOR_ARCHITECTURE%"
if defined PROCESSOR_ARCHITEW6432 set "CPU=%PROCESSOR_ARCHITEW6432%"
if /i "%CPU%"=="AMD64" set "ARCH=x86_64"
if /i "%CPU%"=="ARM64" set "ARCH=aarch64"
if not defined ARCH goto fail
set "CAP_ARCHIVE=runtime\%ARCH%.tar.gz"
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; if((Get-FileHash -Algorithm SHA256 -LiteralPath $env:CAP_ARCHIVE).Hash -ne ((Get-Content ('runtime/'+$env:ARCH+'.sha256')) -split ' ')[0]) {exit 1}"
if errorlevel 1 goto fail
set "STAGE=%TEMP%\cap-install-%RANDOM%-%RANDOM%"
mkdir "%STAGE%" || goto fail
tar.exe -xzf "%CAP_ARCHIVE%" -C "%STAGE%" || goto fail
set "PYTHONUTF8=1"
"%STAGE%\python\python.exe" -I prepare.py %*
set "RC=%ERRORLEVEL%"
rmdir /s /q "%STAGE%"
if not "%RC%"=="0" goto fail
exit /b 0
:fail
echo Installation failed. Check the message above.
if "%~1"=="" pause
exit /b 1
