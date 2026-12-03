#!/usr/bin/env python3
"""Slackの指定チャンネルを一括取得して JSONL に保存（日次ダイジェスト用）。Claude等は使わない。

  python slack_export.py general,proj-x --hours 24 --out slack_today.jsonl
  python offline.py slack_today.jsonl --mode chat --final        # → グラレコHTML・議事録・清書ダイジェスト
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server.slack_source import SlackClient, SlackSource, load_token  # noqa: E402


def main():
    p = argparse.ArgumentParser()
    p.add_argument("channels", help="チャンネル名かIDをカンマ区切り")
    p.add_argument("--hours", type=float, default=24.0)
    p.add_argument("--out", default=None)
    p.add_argument("--token-file", default=".slack_token")
    p.add_argument("--api", default="https://slack.com/api/", help=argparse.SUPPRESS)
    a = p.parse_args()
    start = time.time() - a.hours * 3600
    rows: list[dict] = []
    status: list[tuple[str, str]] = []
    src = SlackSource(
        SlackClient(load_token(a.token_file), base=a.api),
        a.channels.split(","),
        lambda text, who, source, ts, te: rows.append({"t": round(ts - start, 1), "speaker": who, "text": text}),
        lambda s, d: status.append((s, d)),
        since_hours=a.hours,
    )
    auth = src.client.call("auth.test")
    src.me_id = auth.get("user_id", "")
    if not src.resolve_channels():
        raise SystemExit("チャンネルが見つかりません: " + "; ".join(d for _, d in status))
    src.poll_once(backfill=True)
    rows.sort(key=lambda r: r["t"])
    out = Path(a.out or f"slack_{time.strftime('%Y%m%d-%H%M')}.jsonl")
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    print(f"{len(rows)}件を保存: {out}  (API呼出 {src.client.calls}回)")
    for s, d in status:
        if s == "error":
            print("  ⚠", d)


if __name__ == "__main__":
    main()
