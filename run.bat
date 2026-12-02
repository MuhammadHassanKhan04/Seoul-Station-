@echo off
title Seoul Station Stock Management

echo ========================================
echo   Seoul Station Stock Management System
echo ========================================
echo.

REM Create virtual environment if it doesn't exist
if not exist "venv" (
    echo Creating virtual environment...
    python -m venv venv
    echo Virtual environment created.
    echo.
)

REM Activate virtual environment
call venv\Scripts\activate.bat

REM Install requirements
echo Installing requirements...
pip install -r requirements.txt
echo.

REM Run the application
echo Starting Seoul Station Stock Management...
echo.
python app.py

pause
