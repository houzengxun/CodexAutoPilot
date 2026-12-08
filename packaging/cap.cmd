@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
set "PYTHONHOME="
set "PYTHONPATH="
set "ACTIVE="
set "CAP_SUPPORT=%LOCALAPPDATA%\CodexAutoPilot"
if defined CODEXAUTOPILOT_HOME set "CAP_SUPPORT=%CODEXAUTOPILOT_HOME%"
if exist "%CAP_SUPPORT%\installed-version" set /p ACTIVE=<"%CAP_SUPPORT%\installed-version"
if not defined ACTIVE exit /b 1
"%ACTIVE%\python\python.exe" -I -X utf8 "%ACTIVE%\desktop.py" cli %*
