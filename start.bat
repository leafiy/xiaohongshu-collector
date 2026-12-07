@echo off
rem Windows: double-click to start. Arguments are passed on, e.g. "start.bat check".
rem Messages here stay ASCII: cmd.exe misreads non-ASCII text in batch files.
setlocal
cd /d "%~dp0"

if defined XHS_PYTHON (
  set "PYCMD=%XHS_PYTHON%"
  goto run
)
set "PYCMD=py -3"
%PYCMD% -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1 && goto run
set "PYCMD=python"
%PYCMD% -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1 && goto run
goto nopython

:run
%PYCMD% bootstrap.py %*
set "CODE=%ERRORLEVEL%"
if not "%CODE%"=="0" pause
exit /b %CODE%

:nopython
echo Python 3.9 or newer was not found.
where winget >nul 2>&1 || goto manual
choice /c YN /m "Install Python 3.12 now with winget"
if errorlevel 2 goto manual
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
echo.
echo Done. Close this window and double-click start.bat again.
pause
exit /b 0

:manual
echo Install Python from https://www.python.org/downloads/windows/
echo and tick "Add python.exe to PATH" in the installer. Then run start.bat again.
pause
exit /b 1
