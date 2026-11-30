@echo off
cd /d "%~dp0"
python tools\ingest.py %*
pause
