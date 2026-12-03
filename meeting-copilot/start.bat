@echo off
chcp 65001 > nul
cd /d %~dp0
call .venv\Scripts\activate.bat
set CTX=
if exist my_context.md set CTX=--context my_context.md
python run.py %CTX% %*
pause
