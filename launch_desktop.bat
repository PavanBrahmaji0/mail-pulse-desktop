@echo off
cd /d "%~dp0"
echo Starting MailPulse Desktop...
.venv\Scripts\python.exe desktop_app.py
if errorlevel 1 (
    echo.
    echo MailPulse Desktop exited with an error.
    pause
)
