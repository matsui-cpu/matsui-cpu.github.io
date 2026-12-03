#!/usr/bin/env bash
cd "$(dirname "$0")"
. .venv/bin/activate
CTX=""; [ -f my_context.md ] && CTX="--context my_context.md"
exec python run.py $CTX "$@"
