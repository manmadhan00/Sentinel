@echo off
title Sentinel - Autonomous On-Call Agent
cd /d "%~dp0"
where python >nul 2>nul || (echo Python 3.10+ is required: https://www.python.org/downloads/ && pause && exit /b)
if not exist .venv (echo Creating virtual environment... & python -m venv .venv)
call .venv\Scripts\activate
pip install -q -r requirements.txt
echo.
echo Running tests and benchmark...
python -m pytest -q
python bench\run_bench.py --seeds 10
echo.
echo Starting the console on http://localhost:8400
start "" http://localhost:8400
python -m uvicorn app.main:app --port 8400
pause
