@echo off
setlocal DisableDelayedExpansion
set "entry=%~dp0tools\sidelight_windows.py"
"%SystemRoot%\System32\where.exe" py.exe >nul 2>&1
if errorlevel 1 goto python
py.exe -3 -B -X utf8 "%entry%" %*
goto done
:python
python.exe -B -X utf8 "%entry%" %*
:done
set "rc=%errorlevel%"
if "%~1"=="" pause
exit /b %rc%
