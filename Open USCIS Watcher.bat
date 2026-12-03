@echo off
rem Opens the USCIS Watcher app in your browser (starts it in the background if needed).
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0app.py"
) else (
    start "USCIS Watcher" python "%~dp0app.py"
)
