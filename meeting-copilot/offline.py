#!/usr/bin/env python3
"""録音済み/文字起こし済みの会議テキストを一気に処理して、グラレコ状態と議事録を作る（会議後の整理用）。

  python offline.py samples/sales_meeting.txt --llm none
  python offline.py logs/20261203-xxxx/transcript.jsonl --llm-model qwen3:14b --out out/
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server.app import parse_replay  # noqa: E402
from server.engine import Engine, EngineConfig  # noqa: E402
from server.llm import LLM, LLMConfig  # noqa: E402


async def process(engine: Engine, items: list[dict], board_every: float, copilot_every: float) -> None:
    next_board = board_every
    next_cp = copilot_every
    for it in items:
        if it["t"] >= next_board:
            await engine.update_board()
            next_board = it["t"] + board_every
        if it["t"] >= next_cp:
            await engine.update_copilot()
            next_cp = it["t"] + copilot_every
        engine.add_segment(it["text"], it["speaker"], "replay", it["t"])
    await engine.update_board()
    await engine.update_copilot()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("transcript")
    p.add_argument("--llm", default="ollama", choices=["ollama", "openai", "none"])
    p.add_argument("--llm-url", default=None)
    p.add_argument("--llm-model", default="auto", help="auto=メモリと取得済みモデルから選ぶ")
    p.add_argument("--board-every", type=float, default=60.0, help="会議時間で何秒ごとにボード更新するか")
    p.add_argument("--copilot-every", type=float, default=120.0)
    p.add_argument("--context")
    p.add_argument("--kb")
    p.add_argument("--mode", default="general")
    p.add_argument("--out", default="out")
    p.add_argument("--final", action="store_true", help="LLMで清書した議事録 minutes_final.md も作る")
    a = p.parse_args()
    url = a.llm_url or ("http://localhost:11434" if a.llm == "ollama" else "http://localhost:1234")
    if a.llm_model == "auto":
        from server import autoconf

        a.llm_model, why = autoconf.pick_llm_model(url) if a.llm == "ollama" else (autoconf.LLM_DEFAULT, "")
        print(f"LLMモデル(auto): {a.llm_model}  {why}")
    llm = LLM(LLMConfig(backend=a.llm, base_url=url, model=a.llm_model))
    out = Path(a.out)
    engine = Engine(llm, EngineConfig(log_dir=str(out), board_min_chars=1, board_max_chars=3500, mode=a.mode))
    if a.context:
        engine.context = Path(a.context).read_text(encoding="utf-8")
    if a.kb:
        from server.kb import KnowledgeBase

        engine.kb = KnowledgeBase()
        engine.kb.load_dir(a.kb)
    if not Path(a.transcript).exists():
        raise SystemExit(f"ファイルが見つかりません: {a.transcript}")
    ok, why = llm.available()
    if a.llm != "none" and not ok:
        print(f"⚠ LLMが使えないためルールベースで処理します: {why}")
    items = parse_replay(a.transcript)
    t0 = time.time()
    asyncio.run(process(engine, items, a.board_every, a.copilot_every))
    if a.final:
        if not llm.available()[0]:
            print("⚠ LLMが使えないため清書（minutes_final.md）はスキップしました: " + llm.available()[1])
        else:
            asyncio.run(engine.final_minutes())
    st = engine.snapshot()
    print(f"処理: {len(items)}発言 / {time.time()-t0:.1f}秒 / LLM呼出 {llm.calls}回 / 保存先 {engine.log_path}")
    print(f"テーマ: {st['meeting']['theme']}")
    for t in st["topics"]:
        print(f"  {t['icon']} [{int(t['start'])//60:02d}:{int(t['start'])%60:02d}] {t['title']} — {t['summary'][:50]}")
    print(f"決定 {len(st['decisions'])} / TODO {len(st['actions'])} / 懸念 {len(st['concerns'])} / 問い {len(st['questions'])}")
    from server.app import build_snapshot

    (engine.log_path / "graphic-recording.html").write_text(build_snapshot(engine), encoding="utf-8")
    (engine.log_path / "state.json").write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
