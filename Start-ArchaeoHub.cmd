@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-ArchaeoHub.ps1" %*
if errorlevel 1 pause