@echo off
cd /d "%~dp0"
if exist "dist\0.2.3\FrameShrink\FrameShrink.exe" (
    start "" "dist\0.2.3\FrameShrink\FrameShrink.exe" %*
) else (
    pythonw main.py %*
)
