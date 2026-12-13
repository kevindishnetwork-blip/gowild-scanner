@echo off
rem Clears the back office password and makes a new one-time setup code.
cd /d "%~dp0"
".venv\Scripts\python.exe" backoffice.py reset-password
echo.
echo Your new setup code:
type data\setup-code.txt
echo.
pause
