@echo off
setlocal DisableDelayedExpansion
set "MINIMAP_RUNTIME="
for /f "delims=" %%R in ('dir /b /a:d /o:-n "%~dp0runtimes\win-x64-*" 2^>nul') do if not defined MINIMAP_RUNTIME if exist "%~dp0runtimes\%%R\python.exe" set "MINIMAP_RUNTIME=%~dp0runtimes\%%R"
if not defined MINIMAP_RUNTIME goto system_python
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONNOUSERSITE=1"
set "TCL_LIBRARY="
set "TK_LIBRARY="
if /I "%~1"=="--check" goto console
if /I "%~1"=="--help" goto console
if /I "%~1"=="--archive-installed-maps" goto console
start "" "%MINIMAP_RUNTIME%\pythonw.exe" -B "%~dp0live_reload.py" --replace-overlay %*
exit /b

:console
"%MINIMAP_RUNTIME%\python.exe" -B "%~dp0live_reload.py" %*
exit /b %errorlevel%

:system_python
where pythonw.exe >nul 2>&1
if errorlevel 1 (
    python "%~dp0live_reload.py" --replace-overlay %*
) else (
    start "" pythonw.exe "%~dp0live_reload.py" --replace-overlay %*
)
