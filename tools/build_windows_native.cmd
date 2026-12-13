@echo off
setlocal
where cl.exe >nul 2>nul
if errorlevel 1 (
    echo Run this script from the x64 Native Tools Command Prompt for Visual Studio.
    exit /b 1
)
if /i not "%VSCMD_ARG_TGT_ARCH%"=="x64" (
    echo Select the x64 Visual Studio toolchain before building the minimap.
    exit /b 1
)
set "source=%~dp0native"
set "output=%~dp0..\dist\native"
if not exist "%output%" mkdir "%output%"
pushd "%output%" || exit /b 1
set "flags=/nologo /W4 /LD /O2 /MT /EHsc /std:c++17"
cl %flags% /fp:precise "%source%\WindowsRaster.cpp" "%source%\WindowsComposition.cpp" "%source%\WindowsAnimatedHud.cpp" "%source%\RouteStroke.cpp" "%source%\RoadTile.cpp" /Fe:UniversalMinimapRaster.dll /link d3d11.lib d2d1.lib dcomp.lib
if errorlevel 1 goto :failed
cl %flags% /fp:precise "%source%\GpuRoute.cpp" /Fe:UniversalMinimapGpuRoute.dll /link d3d11.lib d3dcompiler.lib
if errorlevel 1 goto :failed
cl %flags% /fp:precise "%source%\MotionReceiver.cpp" /Fe:MinimapMotionReceiver.dll /link ws2_32.lib
if errorlevel 1 goto :failed
cl %flags% "%source%\WindowsPreviewComposition.cpp" /Fe:UniversalMinimapPreview.dll /link d3d11.lib dcomp.lib
if errorlevel 1 goto :failed
popd
exit /b 0

:failed
popd
exit /b 1
