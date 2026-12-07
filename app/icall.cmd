@echo off
chcp 65001 >nul
setlocal
net session >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs -ArgumentList '%*'" >nul 2>&1
    exit /b 0
)
cd /d "%~dp0"
if not exist outputs mkdir outputs
del "outputs\%~n0.txt" >nul 2>&1
set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python not found: install Python 3.12 and add it to PATH,
        echo         or put a portable runtime under "%~dp0runtime\".
        exit /b 1
    )
    set "PY=python"
)
"%PY%" "%~dp0%~n0.py" %* > "outputs\%~n0.txt" 2>&1
type "outputs\%~n0.txt"
endlocal
