@echo off
chcp 65001 > nul
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (
  echo 先に setup.bat を実行してください
  pause
  exit /b 1
)
call .venv\Scripts\activate.bat
python run.py --replay samples/sales_meeting.txt --speed 20 --context samples/context_sample.md --kb samples/kb --mode sales %*
pause
