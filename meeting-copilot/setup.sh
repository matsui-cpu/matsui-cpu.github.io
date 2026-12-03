#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
python3 -m venv .venv || { echo "venv作成に失敗（Ubuntu等は: sudo apt install python3-venv）"; exit 1; }
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt -r requirements-asr.txt
if ! command -v ollama >/dev/null; then
  echo "Ollama 未インストール: https://ollama.com/download → ollama pull qwen3:8b"
elif ! ollama pull qwen3:8b; then
  echo "モデル取得に失敗: Ollama を起動（ollama serve）してから再実行してください"
fi
[ "$(uname)" = "Darwin" ] && [ "$(uname -m)" = "arm64" ] && echo "Apple Silicon: 高速化するなら pip install mlx-whisper（README参照）"
echo "完了: ./start.sh で起動 / ./demo.sh でデモ"
