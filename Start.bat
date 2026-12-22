@echo off
setlocal
cd /d "%~dp0"
title RealTTS Portable 1.3.1

if not exist "%~dp0python_embeded\python.exe" (
  echo [RealTTS] Fehler: python_embeded\python.exe fehlt.
  echo Bitte das komplette Archiv entpacken und Start.bat im Ordner RealTTS-Portable starten.
  pause
  exit /b 1
)
if not exist "%~dp0app\main.py" (
  echo [RealTTS] Fehler: app\main.py fehlt. Bitte das komplette Archiv entpacken.
  pause
  exit /b 1
)

rem Nur der mitgelieferte Interpreter wird verwendet; keine Installation beim Start.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "HF_HUB_OFFLINE=1"
set "HF_HUB_DISABLE_TELEMETRY=1"
set "HF_HUB_DISABLE_IMPLICIT_TOKEN=1"

"%~dp0python_embeded\python.exe" "%~dp0app\main.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [RealTTS] Die Anwendung wurde mit Fehlercode %RC% beendet.
  echo Details stehen in "%~dp0logs\app.log".
  pause
)
endlocal & exit /b %RC%
