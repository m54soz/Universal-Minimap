@echo off
setlocal DisableDelayedExpansion
echo Installing Universal Minimap in your Documents folder. This can take a moment.
echo.
if not exist "%~dp0install_overlay.py" goto incomplete
set "MINIMAP_RUNTIME="
for /f "delims=" %%R in ('dir /b /a:d /o:-n "%~dp0runtimes\win-x64-*" 2^>nul') do if not defined MINIMAP_RUNTIME if exist "%~dp0runtimes\%%R\python.exe" set "MINIMAP_RUNTIME=%~dp0runtimes\%%R"
if defined MINIMAP_RUNTIME (
    set "PYTHONHOME="
    set "PYTHONPATH="
    set "PYTHONNOUSERSITE=1"
    "%MINIMAP_RUNTIME%\python.exe" -B "%~dp0install_overlay.py"
) else (
    where python.exe >nul 2>&1
    if errorlevel 1 goto incomplete
    python "%~dp0install_overlay.py"
)
if errorlevel 1 (
    pause
    exit /b 1
)
pause
exit /b 0

:incomplete
echo The installer could not find all its files. Right-click the ZIP and choose Extract All.
echo Open the extracted folder and run Install Universal Minimap.cmd again.
pause
exit /b 1
