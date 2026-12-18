@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" "scripts\open_evidence_review.py"
) else (
  python "scripts\open_evidence_review.py"
)
if errorlevel 1 pause
