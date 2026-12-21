@echo off
setlocal
cd /d "%~dp0"
title RealTTS Portable Update

if not exist "%~dp0python_embeded\python.exe" (
  echo [RealTTS] Fehler: python_embeded\python.exe fehlt.
  echo Bitte das komplette Archiv entpacken und Update.bat im Ordner RealTTS-Portable starten.
  pause
  exit /b 1
)

echo [RealTTS] Hinweis: Bitte RealTTS Portable vor dem Update beenden (Fenster von Start.bat schliessen).
echo.

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

"%~dp0python_embeded\python.exe" "%~dp0app\update.py" %*
set "RC=%ERRORLEVEL%"
echo.
set "NOPAUSE="
for %%A in (%*) do (
  if /i "%%~A"=="--yes" set "NOPAUSE=1"
  if /i "%%~A"=="--check" set "NOPAUSE=1"
)
if not defined NOPAUSE pause
endlocal & exit /b %RC%
