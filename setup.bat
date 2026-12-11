@echo off
setlocal enabledelayedexpansion

rem Creates a desktop shortcut to CAN_Tool.exe for a new user.
rem Assumes CAN_Tool.exe and any required hardware drivers (e.g. Vector XL
rem Driver Library, ICS, PCAN) are already installed.

set "EXE=%~dp0dist\CAN_Tool.exe"
set "DIST_DIR=%~dp0dist"
set "SHORTCUT=%USERPROFILE%\Desktop\CAN Tool.lnk"
set "BUNDLED_VXLAPI=%~dp0XL Driver Library 25.20.14.0\bin\vxlapi64.dll"

set "REQ=%~dp0requirements-build.txt"

cd /d "%~dp0"

rem ---- Python virtual environments (same folders build_exe.bat uses) ----
rem 64-bit is required; 32-bit is optional (needs a 32-bit Python 3.13).
call :setup_venv "%~dp0.venv314" "-3.14" required
if errorlevel 1 exit /b 1
call :setup_venv "%~dp0.venv314-32" "-3.14-32" optional
if errorlevel 1 exit /b 1
echo.

rem ---- Desktop shortcut for the built executable ----
if not exist "%EXE%" (
    echo [WARN] CAN_Tool.exe not found at:
    echo   %EXE%
    echo [INFO] Skipping driver check and shortcut. Run build_exe.bat to build it.
    pause
    exit /b 0
)

echo [INFO] Checking for Vector XL Driver (vxlapi64.dll)...
if exist "%SystemRoot%\System32\vxlapi64.dll" (
    echo [OK] Vector XL Driver found in System32.
) else if exist "%DIST_DIR%\vxlapi64.dll" (
    echo [OK] vxlapi64.dll already present next to CAN_Tool.exe.
) else if exist "%BUNDLED_VXLAPI%" (
    echo [WARN] Vector XL Driver not installed system-wide.
    echo [INFO] Copying bundled vxlapi64.dll next to CAN_Tool.exe...
    copy /y "%BUNDLED_VXLAPI%" "%DIST_DIR%\vxlapi64.dll" >nul
    echo [NOTE] This only provides the user-mode API DLL. Real Vector
    echo        hardware (CANcase, VN16xx, etc.) still requires the full
    echo        Vector driver package installed from Vector's website.
) else (
    echo [WARN] vxlapi64.dll not found anywhere. Vector hardware support
    echo        will not work until the Vector XL Driver is installed.
)
echo.

echo [INFO] Creating desktop shortcut...
powershell -NoProfile -Command ^
    "$ws = New-Object -ComObject WScript.Shell;" ^
    "$sc = $ws.CreateShortcut('%SHORTCUT%');" ^
    "$sc.TargetPath = '%EXE%';" ^
    "$sc.WorkingDirectory = '%~dp0dist';" ^
    "$sc.IconLocation = '%EXE%';" ^
    "$sc.Save()"

if errorlevel 1 (
    echo [ERROR] Failed to create shortcut.
    pause
    exit /b 1
)

echo.
echo [OK] Shortcut created on Desktop: "CAN Tool"
echo You can now launch CAN Tool from the desktop shortcut or directly via:
echo   %EXE%
pause
exit /b 0

rem ---- Subroutine: %1=venv dir, %2=py launcher version, %3=required|optional ----
:setup_venv
set "SV_DIR=%~1"
set "SV_PY=%~1\Scripts\python.exe"
if exist "%SV_PY%" goto sv_install
echo [INFO] Creating virtual environment: %SV_DIR%
where py >nul 2>nul
if errorlevel 1 goto sv_nopy
py %~2 --version >nul 2>nul
if errorlevel 1 goto sv_nopy
py %~2 -m venv "%SV_DIR%"
if errorlevel 1 goto sv_fail
:sv_install
if not exist "%REQ%" (
    echo [ERROR] requirements-build.txt not found at: %REQ%
    pause
    exit /b 1
)
echo [INFO] Installing dependencies into %SV_DIR% ...
"%SV_PY%" -m pip install --upgrade pip
"%SV_PY%" -m pip install -r "%REQ%"
if errorlevel 1 goto sv_fail
echo [OK] Virtual environment ready: %SV_DIR%
exit /b 0
:sv_nopy
echo [%~3] Python launcher "py %~2" not available.
if /i "%~3"=="optional" (
    echo [INFO] Skipping %SV_DIR%. Install that Python from python.org to enable it.
    exit /b 0
)
echo [ERROR] Install Python 3.13 and make sure the "py" launcher is available.
pause
exit /b 1
:sv_fail
echo [ERROR] Failed to set up %SV_DIR%.
if /i "%~3"=="optional" exit /b 0
pause
exit /b 1
