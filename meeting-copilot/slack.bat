@echo off
chcp 65001 > nul
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (
  echo 先に setup.bat を実行してください
  pause
  exit /b 1
)
if not exist .slack_token (
  echo .slack_token がありません。docs\SLACK.md の手順でトークンを作成して保存してください
  pause
  exit /b 1
)
call .venv\Scripts\activate.bat
rem 例: slack.bat general,proj-x
python run.py --slack %* --port 8770
pause
