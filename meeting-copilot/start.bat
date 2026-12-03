@echo off
chcp 65001 > nul
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (
  echo 先に setup.bat を実行してください
  pause
  exit /b 1
)
call .venv\Scripts\activate.bat
set CTX=
if exist my_context.md set CTX=--context my_context.md
python run.py %CTX% %*
pause
