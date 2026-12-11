@echo off
setlocal

set "SPEC=spec\can_tool.spec"
set "VENV_64=.venv314\Scripts\python.exe"
set "VENV_32=.venv314-32\Scripts\python.exe"
set "ARCH_LABEL="
set "VENV="
set "INTERACTIVE=1"

cd /d "%~dp0"

if /I "%~1"=="64" goto select64
if /I "%~1"=="x64" goto select64
if /I "%~1"=="32" goto select32
if /I "%~1"=="x86" goto select32
if not "%~1"=="" goto usage

echo Select build target:
echo   [1] 64-bit CAN_Tool.exe
echo   [2] 32-bit CAN_Tool.exe
set /p BUILD_CHOICE=Enter choice [1/2]: 

if "%BUILD_CHOICE%"=="" set "BUILD_CHOICE=1"
if "%BUILD_CHOICE%"=="1" goto select64
if "%BUILD_CHOICE%"=="2" goto select32

echo [ERROR] Invalid selection: %BUILD_CHOICE%
goto usage

:select64
set "ARCH_LABEL=64-bit"
set "VENV=%VENV_64%"
set "INTERACTIVE=0"
goto build

:select32
set "ARCH_LABEL=32-bit"
set "VENV=%VENV_32%"
set "INTERACTIVE=0"
goto build

:build
if not exist "%VENV%" (
    echo [ERROR] Virtual environment not found: %VENV%
    if /I "%ARCH_LABEL%"=="64-bit" (
        echo Run: py -3.13 -m venv .venv313 ^&^& .venv313\Scripts\pip install -r requirements-build.txt
    ) else (
        echo Run with a 32-bit Python installation: py -3.13-32 -m venv .venv313-32 ^&^& .venv313-32\Scripts\pip install -r requirements-build.txt
    )
    if "%~1"=="" pause
    exit /b 1
)

if exist "dist\CAN_Tool.exe" (
    del /f /q "dist\CAN_Tool.exe" >nul 2>nul
    if exist "dist\CAN_Tool.exe" (
        echo [ERROR] Cannot overwrite dist\CAN_Tool.exe. It is likely running or locked.
        echo Close CAN_Tool.exe and run this build command again.
        if "%~1"=="" pause
        exit /b 1
    )
)

echo [INFO] Building CAN_Tool.exe with %ARCH_LABEL% Python...
"%VENV%" -m PyInstaller "%SPEC%" --noconfirm

if %ERRORLEVEL% neq 0 (
    echo [ERROR] Build failed.
    if "%~1"=="" pause
    exit /b %ERRORLEVEL%
)

echo.
echo [INFO] Adding drivers, install.bat, seed-key DLLs and examples to dist...
"%VENV%" installer\package_dist.py
if %ERRORLEVEL% neq 0 (
    echo [ERROR] Completing dist failed.
    if "%~1"=="" pause
    exit /b %ERRORLEVEL%
)

echo.
echo [OK] Build complete: dist\ - CAN_Tool.exe with its setup files. Copy the whole folder; users run install.bat.
if "%~1"=="" pause
exit /b 0

:usage
echo Usage: %~nx0 [32^|64]
echo   32 = build with %VENV_32%
echo   64 = build with %VENV_64%
if "%~1"=="" pause
exit /b 1
