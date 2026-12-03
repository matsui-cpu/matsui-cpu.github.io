#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt -r requirements-asr.txt
command -v ollama >/dev/null && ollama pull qwen3:8b || echo "Ollama 未インストール: https://ollama.com/download"
echo "完了: ./start.sh で起動 / ./demo.sh でデモ"
