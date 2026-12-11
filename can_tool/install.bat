@echo off
setlocal enabledelayedexpansion
title CAN Tool setup

rem Setup for the dist folder: puts a CAN Tool shortcut on the desktop and tells the user which hardware
rem driver has to be installed first.  CAN_Tool.exe itself needs no installation.
rem Run it from the folder it is in (double-click).

cd /d "%~dp0"
set "APP=%~dp0CAN_Tool.exe"
set "SHORTCUT=%USERPROFILE%\Desktop\CAN Tool.lnk"

if not exist "%APP%" (
    echo [ERROR] CAN_Tool.exe was not found next to install.bat.
    echo         Copy the whole folder, not only this file.
    pause
    exit /b 1
)

echo ================= CAN Tool setup =================
echo.

rem ---- 1. Hardware drivers: not part of CAN Tool, only checked ------------------------
echo [1/2] Hardware drivers
echo.
echo   IMPORTANT: the driver of your CAN interface must be installed on this PC BEFORE
echo   CAN Tool is used. It is not included here because the vendors' installers are large.
echo     - Vector hardware / virtual channels : the Vector driver ^(installed with CANoe or
echo                                            CANalyzer, or "Vector Driver Setup"^)
echo     - ICS neoVI / ValueCAN               : the Intrepid neoVI driver ^(icsneo40.dll, installed
echo                                            with Vehicle Spy / the Intrepid driver setup^)
echo     - PCAN, Kvaser, IXXAT ...            : the vendor's driver
echo.

if exist "%SystemRoot%\System32\vxlapi64.dll" (
    echo   [OK]   Vector driver found.
) else if exist "%SystemRoot%\SysWOW64\vxlapi.dll" (
    echo   [OK]   Vector driver found.
) else (
    echo   [WARN] No Vector driver found - install it before using a Vector interface.
)
if exist "%SystemRoot%\System32\icsneo40.dll" (
    echo   [OK]   neoVI driver found.
) else if exist "%SystemRoot%\SysWOW64\icsneo40.dll" (
    echo   [OK]   neoVI driver found.
) else (
    echo   [WARN] No neoVI driver found - install it before using a neoVI / ValueCAN interface.
)
echo.

rem ---- 2. Desktop shortcut ----------------------------------------------------------
echo [2/2] Desktop shortcut
powershell -NoProfile -Command ^
    "$ws = New-Object -ComObject WScript.Shell;" ^
    "$sc = $ws.CreateShortcut('%SHORTCUT%');" ^
    "$sc.TargetPath = '%APP%';" ^
    "$sc.WorkingDirectory = '%~dp0';" ^
    "$sc.IconLocation = '%APP%';" ^
    "$sc.Save()"
if errorlevel 1 (
    echo [ERROR] The shortcut could not be created. Start CAN_Tool.exe directly:
    echo         "%APP%"
    pause
    exit /b 1
)

echo [OK] Shortcut "CAN Tool" created on the desktop.
echo.
pause
exit /b 0
