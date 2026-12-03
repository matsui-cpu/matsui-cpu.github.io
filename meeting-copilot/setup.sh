#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
# 音声認識ライブラリ(ctranslate2)は Python 3.15 未対応（2026-12 時点）なので 3.10〜3.14 を選ぶ
PY=""
for c in python3.12 python3.13 python3.11 python3.14 python3.10 python3; do
  if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] <= (3,14) else 1)' 2>/dev/null; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10〜3.14 が見つかりません（3.12 推奨）。https://www.python.org/ から入れるか、uv があれば: uv python install 3.12"
  exit 1
fi
echo "使う Python: $($PY --version)"
"$PY" -m venv .venv || { echo "venv作成に失敗（Ubuntu等は: sudo apt install python3-venv）"; exit 1; }
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt -r requirements-asr.txt
if [ "$(uname)" = "Darwin" ] && [ "$(uname -m)" = "arm64" ]; then
  echo "Apple Silicon: 音声認識を GPU で動かす mlx-whisper を入れます（CPU版より約6倍速い）"
  pip install mlx-whisper || echo "mlx-whisper の導入に失敗（CPU版の kotoba-whisper で動きます）"
fi
if ! command -v ollama >/dev/null; then
  echo "Ollama 未インストール: https://ollama.com/download（Mac は brew install ollama でも可）→ ollama pull qwen3:8b"
elif ! ollama pull qwen3:8b; then
  echo "モデル取得に失敗: Ollama を起動（ollama serve）してから再実行してください"
fi
MEM_GB=$(python -c 'import os;print(int(os.sysconf("SC_PAGE_SIZE")*os.sysconf("SC_PHYS_PAGES")/1024**3))' 2>/dev/null || echo 0)
if [ "$MEM_GB" -ge 30 ]; then
  echo "メモリ${MEM_GB}GB: ollama pull qwen3:30b-a3b（18GB）を入れると、8b より速く賢くなります（起動時に自動で選ばれます）"
fi
echo "完了: python doctor.py で確認 → ./start.sh で起動 / ./demo.sh でデモ"
