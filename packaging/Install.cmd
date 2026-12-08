@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "PYTHONHOME="
set "PYTHONPATH="
set "CPU=%PROCESSOR_ARCHITECTURE%"
if defined PROCESSOR_ARCHITEW6432 set "CPU=%PROCESSOR_ARCHITEW6432%"
set "ARCH="
if /i "%CPU%"=="AMD64" set "ARCH=x86_64"
if /i "%CPU%"=="ARM64" set "ARCH=aarch64"
if not defined ARCH goto fail
set "CAP_ARCHIVE=runtime\%ARCH%.tar.gz"
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $stream=[IO.File]::OpenRead([IO.Path]::GetFullPath($env:CAP_ARCHIVE)); try {$hash=[BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($stream)).Replace('-','')} finally {$stream.Dispose()}; if($hash -ne ([IO.File]::ReadAllText([IO.Path]::GetFullPath('runtime/'+$env:ARCH+'.sha256')) -split ' ')[0]) {exit 1}"
if errorlevel 1 goto fail
set "STAGE=%TEMP%\cap-install-%RANDOM%-%RANDOM%"
mkdir "%STAGE%" || goto fail
tar.exe -xzf "%CAP_ARCHIVE%" -C "%STAGE%"
if errorlevel 1 goto cleanup
set "PYTHONUTF8=1"
"%STAGE%\python\python.exe" -I prepare.py %*
:cleanup
set "RC=%ERRORLEVEL%"
rmdir /s /q "%STAGE%"
if not "%RC%"=="0" goto fail
popd
exit /b 0
:fail
popd
echo Installation failed. Check the message above.
if "%~1"=="" pause
exit /b 1
