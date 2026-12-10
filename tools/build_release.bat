@echo off
REM Rebuild the XAG Fixed-Wing Swarm release. Double-click, or run from cmd:
REM     tools\build_release.bat V1-03
REM     tools\build_release.bat V1-03 swarm        (only what changed)
REM Output: release\Xag FixedWing Swarm <version>\  and  <version>.zip
setlocal
cd /d "%~dp0.."

set "VERSION=%~1"
set "PART=%~2"
if "%VERSION%"=="" set /p "VERSION=New version name (e.g. V1-03): "
if "%VERSION%"=="" (echo No version given. & pause & exit /b 1)

if "%PART%"=="" (
  echo.
  echo What changed?
  echo   all      everything             ^(~40 min^)
  echo   swarm    swarm code only        ^(fixed_wing_windows_exe^)
  echo   server   server code only       ^(Xag-Server^)
  echo   gui      GUI / logo / icon only ^(GCS-live, tools\release\icons^)
  echo   sim      simulator files only
  set /p "PART=Type one [all]: "
)
if "%PART%"=="" set "PART=all"

set "SKIP="
if /i "%PART%"=="all"    set "SKIP="
if /i "%PART%"=="swarm"  set "SKIP=--skip launcher,server,gui,sim"
if /i "%PART%"=="server" set "SKIP=--skip launcher,swarm,gui,sim"
if /i "%PART%"=="gui"    set "SKIP=--skip server,swarm,sim"
if /i "%PART%"=="sim"    set "SKIP=--skip launcher,server,swarm,gui"

echo.
echo Building %VERSION% (%PART%) ...
C:\Python310\python.exe tools\build_release.py %VERSION% %SKIP%
if errorlevel 1 (echo. & echo BUILD FAILED - see the messages above. & pause & exit /b 1)
echo.
echo Done: release\Xag FixedWing Swarm %VERSION%
pause
