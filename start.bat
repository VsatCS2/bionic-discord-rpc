@echo off
rem Run the Bionic -> Discord Rich Presence bridge in a console window.
cd /d "%~dp0"
python "%~dp0bionic_rpc.py" %*
if errorlevel 1 pause
