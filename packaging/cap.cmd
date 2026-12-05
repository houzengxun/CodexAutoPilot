@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
set "ACTIVE="
if exist "%LOCALAPPDATA%\CodexAutoPilot\installed-version" set /p ACTIVE=<"%LOCALAPPDATA%\CodexAutoPilot\installed-version"
if not defined ACTIVE exit /b 1
"%ACTIVE%\python\python.exe" "%ACTIVE%\bin\cap-cli.py" %*
