@echo off
rem AI Nexus dashboard launcher: double-click to start it in the background (no window), the browser opens when it is ready
rem To see the output in this window instead (troubleshooting), run: start-nexus.bat --console
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Virtual env not found. Double-click install.bat first.
  pause
  exit /b 1
)
if /i "%~1"=="--console" goto console
rem pythonw cannot print errors: make sure the launcher can be loaded before handing over to it
".venv\Scripts\python.exe" -P -c "import nexus.tools.launch"
if errorlevel 1 (
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -P -m nexus.tools.launch
exit /b 0

:console
echo [RelayTern] Open the login link shown below in your browser  (close this window to stop)
".venv\Scripts\python.exe" -P -m nexus.web --project "%~dp0."
if errorlevel 1 pause
