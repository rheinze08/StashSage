@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-gui.ps1"
if errorlevel 1 pause
