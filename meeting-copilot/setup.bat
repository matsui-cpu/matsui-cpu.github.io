@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo [1/3] Python venv を作成...
py -3.12 -m venv .venv 2> nul || py -3 -m venv .venv || python -m venv .venv || goto :err
call .venv\Scripts\activate.bat || goto :err
echo [2/3] パッケージをインストール...
python -m pip install --upgrade pip || goto :err
pip install -r requirements.txt -r requirements-asr.txt || goto :err
echo [3/3] Ollama モデルを取得...
where ollama > nul 2>&1
if errorlevel 1 (
  echo   Ollama が見つかりません。https://ollama.com/download から入れて「ollama pull qwen3:8b」を実行してください
) else (
  ollama pull qwen3:8b || echo   モデル取得に失敗しました。Ollama アプリを起動してから再実行してください
)
echo.
echo 完了しました。start.bat で起動します。デモは demo.bat
pause
exit /b 0
:err
echo.
echo セットアップに失敗しました。上のエラーを確認してください（Python 3.10以上が必要）
pause
exit /b 1
