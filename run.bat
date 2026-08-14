@echo off
setlocal
title Douyin Video No-Watermark Downloader

rem Launch without a console window when possible (pyw / pythonw),
rem otherwise fall back to a console python for error reporting.

where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -3 "%~dp0douyin_downloader.py" --gui
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0douyin_downloader.py" --gui
    exit /b 0
)

where python >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0douyin_downloader.py" --gui
    if errorlevel 1 pause
    exit /b 0
)

echo.
echo [ERROR] Python 3 was not found on this computer.
echo         Please install it from  https://www.python.org/downloads/
echo         and tick  "Add Python to PATH"  during installation.
echo.
pause
endlocal
