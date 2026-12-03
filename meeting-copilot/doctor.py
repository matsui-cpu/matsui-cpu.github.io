#!/usr/bin/env python3
"""動作環境チェック（初回に実行）: python doctor.py [--llm-model qwen3:8b] [--slack]

Python / パッケージ / Ollama とモデル / LLM の JSON 出力と速度 / 音声デバイス / 音声認識モデル / Slack トークン を順に確認する。
"""
from __future__ import annotations

import argparse
import importlib
import platform
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

OK, NG, WARN = "✅", "❌", "⚠️"


def line(mark, title, detail=""):
    print(f"{mark} {title}" + (f" — {detail}" if detail else ""))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--llm", default="ollama", choices=["ollama", "openai"])
    p.add_argument("--llm-url", default=None)
    p.add_argument("--llm-model", default="auto")
    p.add_argument("--asr-model", default="auto")
    p.add_argument("--load-asr", action="store_true", help="音声認識モデルを実際に読み込む（初回はダウンロード）")
    p.add_argument("--slack", action="store_true", help="Slackトークンも確認")
    a = p.parse_args()

    print(f"OS: {platform.system()} {platform.release()} ({platform.machine()}) / Python {sys.version.split()[0]}\n")
    line(OK if sys.version_info >= (3, 10) else NG, "Python 3.10以上", sys.version.split()[0])

    for mod, need in (("fastapi", True), ("uvicorn", True), ("numpy", False), ("soundcard", False), ("faster_whisper", False)):
        try:
            importlib.import_module(mod)
            line(OK, f"パッケージ {mod}")
        except Exception as e:  # noqa: BLE001
            line(NG if need else WARN, f"パッケージ {mod}", f"{type(e).__name__}: {e}"[:120] + (" → pip install -r requirements.txt" if need else " → 音声認識に必要: pip install -r requirements-asr.txt"))

    # LLM
    from server import prompts
    from server.llm import LLM, LLMConfig

    url = a.llm_url or ("http://localhost:11434" if a.llm == "ollama" else "http://localhost:1234")
    from server import autoconf

    print(f"メモリ: {autoconf.total_memory_gb():.0f}GB")
    if a.llm_model == "auto":
        a.llm_model, why = autoconf.pick_llm_model(url) if a.llm == "ollama" else (autoconf.LLM_DEFAULT, "")
        line(OK, f"LLMモデル(auto) {a.llm_model}", why)
    if a.asr_model == "auto":
        a.asr_model, why = autoconf.pick_asr_model()
        line(OK, f"音声認識モデル(auto) {a.asr_model}", why)
    llm = LLM(LLMConfig(backend=a.llm, base_url=url, model=a.llm_model))
    ok, detail = llm.available()
    line(OK if ok else NG, f"LLM {llm.label}", detail if not ok else url)
    if ok:
        t0 = time.time()
        try:
            out = llm.chat_json(
                prompts.COPILOT_SYSTEM,
                "## 直近の会話\n[00:10] 相手: 予算は800万円くらいなんですが、4月までに稼働できますか？",
                prompts.COPILOT_SCHEMA,
                600,
            )
            dt = time.time() - t0
            good = isinstance(out, dict) and out.get("replies")
            mark = OK if good and dt < 30 else WARN
            line(mark, "LLMの構造化出力と速度", f"{dt:.1f}秒" + ("（遅い: GPU推奨。--copilot-model qwen3:4b など小さいモデルを）" if dt >= 30 else ""))
            if good:
                print("    回答案の例:", str(out["replies"][0].get("text", ""))[:80])
        except Exception as e:  # noqa: BLE001
            line(NG, "LLMの構造化出力", str(e)[:200])

    # 音声デバイス
    try:
        from server.asr import list_devices

        print("\n" + list_devices() + "\n")
        line(OK, "音声デバイス一覧を取得")
        try:
            import numpy as np
            import soundcard as sc

            from server.asr import silent_input_hint

            mic = sc.default_microphone()
            with mic.recorder(samplerate=16000, channels=1) as rec:
                data = np.asarray(rec.record(numframes=16000), dtype=np.float32)
            if not data.any():
                line(NG, "マイクの録音（1秒）", silent_input_hint("自分", mic.name))
            else:
                line(OK, "マイクの録音（1秒）", f"{mic.name} 音量 {float(np.sqrt((data * data).mean())):.4f}")
        except Exception as e:  # noqa: BLE001
            line(WARN, "マイクの録音（1秒）", f"{type(e).__name__}: {e}"[:160])
        if platform.system() == "Darwin":
            from server.asr import _find_mic

            bh = _find_mic("", True)
            if bh is not None:
                line(OK, "相手の声（PC再生音）", f"{bh.name} を使います（出力先を「複数出力装置」にしておく）")
            else:
                line(WARN, "相手の声（PC再生音）", "BlackHole 2ch が未導入 → 入れると自動で使います（README「相手の声を録れるようにする」）")
    except Exception as e:  # noqa: BLE001
        line(WARN, "音声デバイス", f"{type(e).__name__}: {e}"[:160] + " → --asr livecaptions / --no-asr でも利用可")

    try:
        import ctranslate2

        n = ctranslate2.get_cuda_device_count()
        if n or a.asr_model.startswith("mlx-community/") is False:
            line(OK if n else WARN, "GPU (CUDA)", f"{n}台" if n else "なし（CPUで動作。--asr-model small / large-v3-turbo を推奨）")
    except Exception:  # noqa: BLE001
        pass

    if a.load_asr:
        try:
            import numpy as np

            from server.asr import ASR, SR, ASRConfig

            t0 = time.time()
            asr = ASR(ASRConfig(model=a.asr_model), lambda *x: None, lambda *x: None)
            dev, ct = asr._load()
            load = time.time() - t0
            t1 = time.time()
            asr._transcribe(np.zeros(SR * 3, dtype=np.float32))
            line(OK, f"音声認識モデル {a.asr_model}", f"{dev}/{ct} 読込 {load:.0f}秒・3秒の音声の認識 {time.time() - t1:.1f}秒")
        except Exception as e:  # noqa: BLE001
            line(NG, f"音声認識モデル {a.asr_model}", str(e)[:200])

    if a.slack:
        from server.slack_source import SlackClient, SlackError, load_token

        try:
            c = SlackClient(load_token())
            r = c.call("auth.test")
            line(OK, "Slackトークン", f"{r.get('team')} / {r.get('user')}")
        except (SystemExit, SlackError) as e:
            line(NG, "Slackトークン", str(e)[:200])

    print("\nOKなら: start.bat（Mac/Linux: ./start.sh）。デモ: demo.bat。詳細: README.md / docs/GUIDE.md")


if __name__ == "__main__":
    main()
