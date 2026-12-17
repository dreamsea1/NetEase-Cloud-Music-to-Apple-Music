@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 run.py %*
) else (
  where python >nul 2>nul
  if %errorlevel%==0 (
    python run.py %*
  ) else (
    echo Python 3.10 or newer was not found. Install it from https://www.python.org/downloads/ and try again.
    pause
    exit /b 1
  )
)
if errorlevel 1 pause
endlocal
