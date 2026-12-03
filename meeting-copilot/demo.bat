@echo off
chcp 65001 > nul
cd /d %~dp0
call .venv\Scripts\activate.bat
python run.py --replay samples/sales_meeting.txt --speed 20 --context samples/context_sample.md %*
pause
