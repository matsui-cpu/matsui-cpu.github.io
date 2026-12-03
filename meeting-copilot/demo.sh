#!/usr/bin/env bash
cd "$(dirname "$0")"
. .venv/bin/activate
exec python run.py --replay samples/sales_meeting.txt --speed 20 --context samples/context_sample.md --kb samples/kb --mode sales "$@"
