@echo off
rem Print what would be shown on Discord right now (no Discord app required).
cd /d "%~dp0"
python "%~dp0bionic_rpc.py" --preview %*
pause
