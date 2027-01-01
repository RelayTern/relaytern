@echo off
rem AI Nexus installer: double-click it. Safe to run again, an existing .venv is checked and kept.
rem It never installs Git, Python or any CLI, and needs no administrator rights.
rem Keep this file ASCII: cmd may misread other text here. The messages are in templates\install (Chinese) and templates\install-en (UTF-8).
setlocal
cd /d "%~dp0" || (pause & exit /b 1)
rem look for programs in PATH only, never in the current directory
set "NoDefaultCurrentDirectoryInExePath=1"
rem the py launcher must not download a missing Python by itself
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYLAUNCHER_ALWAYS_INSTALL="
set "PY="
set "OLD="
set "ANSWER="
set "START="
set "CODEPAGE="
for /f "tokens=2 delims=:." %%c in ('chcp') do set /a "CODEPAGE=%%c" >nul 2>nul
rem Chinese if Windows is displayed in Chinese, English otherwise; NEXUS_LANG=zh or en overrides it. nexus.doctor and the board get the same choice
if /i not "%NEXUS_LANG%"=="zh" if /i not "%NEXUS_LANG%"=="en" call :language
set "TEXTS=install-en"
if /i "%NEXUS_LANG%"=="zh" set "TEXTS=install"
call :install
set "RESULT=%errorlevel%"
if defined START "%~dp0start-nexus.bat"
echo.
pause
exit /b %RESULT%

:install
echo [1/5] Git
call git --version || (set "WHY=git" & goto failed)

echo [2/5] Python
if exist ".venv\Scripts\python.exe" goto existing
call :try py -3
if not defined PY call :try python
if not defined PY if defined OLD (call %OLD% --version & set "WHY=python-old" & goto failed)
if not defined PY (set "WHY=python" & goto failed)
call %PY% --version

echo [3/5] .venv
call %PY% -m venv .venv || (set "WHY=venv" & goto failed)
goto packages

:existing
".venv\Scripts\python.exe" --version
echo [3/5] .venv
".venv\Scripts\python.exe" -P -c "import sys, pip; sys.exit(sys.version_info < (3, 12))" || (set "WHY=venv-broken" & goto failed)

:packages
echo [4/5] pip install
".venv\Scripts\python.exe" -P -m pip install --disable-pip-version-check -e . || (set "WHY=pip" & goto failed)

echo [5/5] nexus.doctor
".venv\Scripts\python.exe" -P -m nexus.doctor || (set "WHY=doctor" & goto failed)

call :say done
set /p "ANSWER=[y/N] "
if /i "%ANSWER:~0,1%"=="y" set "START=1"
exit /b 0

:failed
call :say %WHY%
exit /b 1

rem usage: call :try COMMAND. Sets PY if it runs Python 3.12 or newer, OLD if it runs an older one
:try
call %* -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 3)" >nul 2>nul
if %errorlevel%==0 set "PY=%*"
if %errorlevel%==3 set "OLD=%*"
exit /b 0

rem usage: call :say NAME. Shows a message; the code page is UTF-8 only while it is printed
:say
echo.
chcp 65001 >nul
type "templates\%TEXTS%\%1.txt"
if defined CODEPAGE chcp %CODEPAGE% >nul
exit /b 0

rem sets NEXUS_LANG from the display language: chosen by the user, else the one Windows uses, else the one it was installed in (a number, Chinese ends in 04)
:language
set "NEXUS_LANG=en"
set "UI="
call :ask "HKCU\Control Panel\Desktop" PreferredUILanguages
if not defined UI call :ask "HKCU\Control Panel\Desktop\MuiCached" MachinePreferredUILanguages
if not defined UI call :ask "HKLM\SYSTEM\CurrentControlSet\Control\Nls\Language" InstallLanguage
if not defined UI exit /b 0
if /i "%UI:~0,2%"=="zh" set "NEXUS_LANG=zh"
if "%UI:~2%"=="04" set "NEXUS_LANG=zh"
exit /b 0

rem usage: call :ask KEY NAME. Sets UI to that registry value, if there is one
:ask
for /f "tokens=1,3" %%a in ('reg query %1 /v %2 2^>nul') do if /i "%%a"=="%2" set "UI=%%b"
exit /b 0
