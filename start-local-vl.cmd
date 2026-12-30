@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" -m vec_memory.cli serve-service private/local-vl-service --port 18091 --enable-models
