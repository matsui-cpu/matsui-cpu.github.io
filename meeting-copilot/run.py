#!/usr/bin/env python3
"""Meeting Copilot 起動スクリプト（完全ローカル）

例:
  python run.py                                  # マイク+PC音声を文字起こし、Ollama(qwen3:8b)で要約
  python run.py --llm none                       # LLMなし（ルールベース）で試す
  python run.py --replay samples/sales_meeting.txt --speed 20   # 録音なしでデモ再生
  python run.py --no-asr                         # 文字起こしはブラウザ(Chrome)音声認識 or 手入力
  python run.py --list-devices                   # 録音デバイス一覧
  python run.py --asr-model large-v3-turbo --llm-model qwen3:14b
  python run.py --llm openai --llm-url http://localhost:1234 --llm-model <LM Studioのモデル名>
"""
from __future__ import annotations

import argparse
import sys
import webbrowser
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.engine import Engine, EngineConfig  # noqa: E402
from server.llm import LLM, LLMConfig  # noqa: E402
from server.profiles import PROFILES  # noqa: E402


def main():
    p = argparse.ArgumentParser(description="ローカル会議コパイロット")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--title", default="会議")
    p.add_argument("--mode", default=None, choices=sorted(PROFILES), help="会議タイプ（既定: general、--slack 時は chat）")
    p.add_argument("--kb", help="手元資料フォルダ（.md/.txt: 製品資料・FAQ・価格表・過去議事録など）。回答案の根拠に使う")
    p.add_argument("--context", help="会議前情報のテキスト/Markdownファイル（目的・自分の立場・相手・想定論点・NG事項）")
    # LLM
    p.add_argument("--llm", default="ollama", choices=["ollama", "openai", "none"])
    p.add_argument("--llm-url", default=None, help="既定: ollama=http://localhost:11434 / openai=http://localhost:1234")
    p.add_argument("--llm-model", default="auto", help="auto=メモリと取得済みモデルから選ぶ（32GB以上で qwen3:30b-a3b、それ以外 qwen3:8b）")
    p.add_argument("--copilot-model", default=None, help="回答案だけ別の(小さく速い)モデルにする 例: qwen3:4b")
    p.add_argument("--num-ctx", type=int, default=8192)
    p.add_argument("--board-interval", type=float, default=30.0, help="ボード更新間隔(秒)")
    p.add_argument("--copilot-interval", type=float, default=15.0, help="コパイロット更新間隔(秒)")
    # ASR
    p.add_argument("--no-asr", action="store_true", help="PC内の音声認識を使わない（= --asr none）")
    p.add_argument("--asr", default="whisper", choices=["whisper", "livecaptions", "none"],
                   help="whisper=faster-whisper(マイク+PC音声) / livecaptions=Windows11ライブキャプション取込")
    p.add_argument("--no-autostart", action="store_true", help="起動時に録音を開始しない（画面のボタンで開始）")
    p.add_argument("--asr-model", default="auto", help="auto=Apple Silicon+mlx-whisper なら whisper-large-v3-turbo(mlx)、それ以外 kotoba-whisper")
    p.add_argument("--asr-device", default="auto")
    p.add_argument("--compute-type", default="default")
    p.add_argument("--beam-size", type=int, default=1)
    p.add_argument("--mic", default="", help="マイク名の一部（既定マイクは空）。'none'で無効")
    p.add_argument("--loopback", default="", help="PC再生音デバイス名の一部（既定スピーカーは空）。'none'で無効")
    p.add_argument("--me", default="自分", help="マイク側の話者名")
    p.add_argument("--them", default="相手", help="PC再生音側の話者名")
    p.add_argument("--hotwords", default="", help="固有名詞・専門用語（認識精度向上用、スペース区切り）")
    p.add_argument("--list-devices", action="store_true")
    # Replay
    p.add_argument("--replay", help="テキスト/JSONLの会話を再生（デモ・検証用）")
    p.add_argument("--speed", type=float, default=10.0, help="リプレイ速度倍率")
    # Slack
    p.add_argument("--slack", help="Slackを監視してまとめ続ける: チャンネル名かIDをカンマ区切り 例: general,proj-x")
    p.add_argument("--slack-poll", type=float, default=45.0, help="Slackの確認間隔(秒)")
    p.add_argument("--slack-since", type=float, default=24.0, help="起動時に遡って読む時間(時間)")
    p.add_argument("--slack-token-file", default=".slack_token")
    p.add_argument("--slack-api", default="https://slack.com/api/", help=argparse.SUPPRESS)
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args()

    if a.list_devices:
        from server.asr import list_devices

        try:
            print(list_devices())
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"音声デバイスにアクセスできません（Linuxは PulseAudio/PipeWire が必要）: {type(e).__name__}: {e}")
        return

    if a.mode is None:
        a.mode = "chat" if a.slack else "general"
    for f in (a.replay, a.context):
        if f and not Path(f).exists():
            raise SystemExit(f"ファイルが見つかりません: {f}")
    if a.kb and not Path(a.kb).is_dir():
        raise SystemExit(f"--kb のフォルダが見つかりません: {a.kb}")
    url = a.llm_url or ("http://localhost:11434" if a.llm == "ollama" else "http://localhost:1234")
    from server import autoconf

    if a.llm_model == "auto":
        a.llm_model, why = autoconf.pick_llm_model(url) if a.llm == "ollama" else (autoconf.LLM_DEFAULT, "")
        print(f"  LLMモデル(auto): {a.llm_model}  {why}")
    if a.asr_model == "auto":
        a.asr_model, why = autoconf.pick_asr_model()
        if a.asr == "whisper" and not a.replay and not a.slack:
            print(f"  音声認識モデル(auto): {a.asr_model}  {why}")
    llm = LLM(LLMConfig(backend=a.llm, base_url=url, model=a.llm_model, num_ctx=a.num_ctx))
    cllm = None
    if a.copilot_model:
        cllm = LLM(LLMConfig(backend=a.llm, base_url=url, model=a.copilot_model, num_ctx=a.num_ctx))
    engine = Engine(llm, copilot_llm=cllm, cfg=EngineConfig(board_interval=a.board_interval, copilot_interval=a.copilot_interval, title=a.title, mode=a.mode))
    if a.context:
        engine.context = Path(a.context).read_text(encoding="utf-8")
    if a.kb:
        from server.kb import KnowledgeBase

        engine.kb = KnowledgeBase()
        print(f"  手元資料: {engine.kb.load_dir(a.kb)} 件の断片を読み込みました ({a.kb})")
    if engine.context and not a.hotwords:
        from server.kb import hotwords_from_context

        a.hotwords = hotwords_from_context(engine.context)

    replay = None
    if a.replay:
        from server.app import parse_replay

        replay = {"items": parse_replay(a.replay), "speed": a.speed}
        # リプレイ速度に合わせて更新間隔も短縮（会議時間ベースで同じ頻度になるように）
        sp = max(a.speed, 1.0)
        engine.cfg.board_interval = max(1.0, a.board_interval / sp)
        engine.cfg.board_force_after = max(2.0, engine.cfg.board_force_after / sp)
        engine.cfg.copilot_interval = max(1.0, a.copilot_interval / sp)

    asr_factory = None
    if a.no_asr:
        a.asr = "none"
    if a.slack:
        from server.slack_source import SlackClient, SlackSource, load_token

        token = load_token(a.slack_token_file)
        engine.started_at = time.time() - a.slack_since * 3600  # 遡り分も経過時間が正になるように
        engine.state["meeting"]["started_at"] = engine.started_at
        engine.cfg.copilot_window = 12 * 3600   # チャットは発言間隔が長い
        engine.cfg.board_force_after = max(engine.cfg.board_force_after, 120)
        engine.cfg.board_min_chars = 1          # チャットは少量でも間隔ごとに反映
        if a.title == "会議":
            engine.state["meeting"]["title"] = "Slack: " + a.slack
        channels = a.slack.split(",")

        def asr_factory(on_segment, on_status, on_partial=None):
            src = SlackSource(
                SlackClient(token, base=a.slack_api),
                channels,
                lambda text, who, source, ts, te: on_segment(text, who, source, ts - engine.started_at, te - engine.started_at),
                on_status,
                poll=a.slack_poll,
                since_hours=a.slack_since,
            )

            def on_me(name):
                engine.context = (engine.context + f"\n\n自分のSlack表示名: @{name}（このメンションは自分宛て）").strip()

            src.on_me = on_me
            return src

        asr_factory.autostart = True
        a.asr = "slack"
    elif a.asr == "livecaptions" and not a.replay:
        from server.livecaptions import LiveCaptionsSource

        def asr_factory(on_segment, on_status, on_partial=None):
            return LiveCaptionsSource(on_segment, on_status, speaker=a.them, on_partial=on_partial)

        asr_factory.autostart = not a.no_autostart
    elif a.asr == "whisper" and not a.replay:
        from server.asr import ASR, ASRConfig

        cfg = ASRConfig(
            model=a.asr_model,
            device=a.asr_device,
            compute_type=a.compute_type,
            beam_size=a.beam_size,
            mic=None if a.mic == "none" else a.mic,
            loopback=None if a.loopback == "none" else a.loopback,
            mic_label=a.me,
            loopback_label=a.them,
            initial_prompt=a.hotwords,
        )

        def asr_factory(on_segment, on_status, on_partial=None):
            return ASR(cfg, on_segment, on_status)

        asr_factory.autostart = not a.no_autostart

    from server.app import create_app

    engine.status["input"] = "replay" if a.replay else a.asr
    app = create_app(engine, asr_factory, replay)
    import uvicorn

    target = f"http://{a.host}:{a.port}/"
    print(f"\n  Meeting Copilot: {target}\n  LLM: {llm.label}   入力: {'off' if asr_factory is None else (a.asr_model if a.asr == 'whisper' else a.asr)}   モード: {a.mode}")
    ok, detail = llm.available()
    if a.llm != "none" and not ok:
        print(f"  ⚠ LLMが使えないためルールベースで動作します: {detail}\n    → Ollama を起動（アプリ起動 or `ollama serve`）し `ollama pull {a.llm_model}`")
    print()
    if not a.no_browser:
        try:
            webbrowser.open(target)
        except Exception:  # noqa: BLE001
            pass
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
