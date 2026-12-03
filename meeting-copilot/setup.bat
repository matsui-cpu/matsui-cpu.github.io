@echo off
chcp 65001 > nul
cd /d %~dp0
echo [1/3] Python venv を作成...
py -3 -m venv .venv || python -m venv .venv
call .venv\Scripts\activate.bat
echo [2/3] パッケージをインストール...
python -m pip install --upgrade pip
pip install -r requirements.txt -r requirements-asr.txt
echo [3/3] Ollama モデルを取得 (Ollama未インストールならスキップ)...
where ollama > nul 2>&1 && ollama pull qwen3:8b
echo.
echo 完了しました。start.bat で起動します。デモは demo.bat
pause
