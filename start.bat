@echo off
rem Vessel Trajectory Query System - one-click start
rem PostgreSQL cannot run from a path containing non-ASCII characters, so the project folder is mapped to drive V:
set "ROOT=%~dp0"
if not exist V:\backend subst V: "%ROOT:~0,-1%"
if not exist V:\backend (echo Drive V: is already in use by something else. Edit start.bat to use another letter. & pause & exit /b 1)
V:
cd \
runtime\pgsql\bin\pg_isready -h 127.0.0.1 -p 5433 >nul 2>&1 || runtime\pgsql\bin\pg_ctl -D V:/runtime/pgdata -l V:/runtime/pg.log -w start
start "" http://127.0.0.1:8000
runtime\venv\Scripts\python -m uvicorn app.main:app --app-dir V:\backend --host 127.0.0.1 --port 8000
