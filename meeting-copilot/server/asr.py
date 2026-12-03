"""ローカル音声認識：マイク(=自分) と PC再生音(=相手, ループバック) を別々に取り込み、
発話区切り(VAD)ごとに faster-whisper で文字起こしする。

依存（任意インストール）: numpy, soundcard, faster-whisper
  pip install -r requirements-asr.txt

- Windows : PC再生音は WASAPI ループバック（追加ソフト不要）
- macOS   : BlackHole 等の仮想デバイスを「複数出力装置」に含め、--loopback "BlackHole" を指定
- Linux   : PulseAudio/PipeWire の monitor デバイス
"""
from __future__ import annotations

import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

SR = 16000
BLOCK = 480  # 30ms

# Whisper がよく出す幻聴（無音・BGM時）
HALLUCINATIONS = [
    "ご視聴ありがとうございました",
    "チャンネル登録",
    "ご清聴ありがとうございました",
    "最後までご視聴",
    "おやすみなさい",
    "字幕",
    "Thank you for watching",
]


@dataclass
class ASRConfig:
    model: str = "kotoba-tech/kotoba-whisper-v2.0-faster"  # 速さ重視: "small" / "large-v3-turbo"
    device: str = "auto"          # auto | cuda | cpu
    compute_type: str = "default"  # float16(GPU) / int8(CPU) / default
    language: str = "ja"
    beam_size: int = 1
    mic: str | None = ""          # "" = 既定マイク, None = 使わない, それ以外 = 名前の一部
    loopback: str | None = ""     # "" = 既定スピーカーのループバック, None = 使わない
    mic_label: str = "自分"
    loopback_label: str = "相手"
    silence_ms: int = 600         # これだけ無音が続いたら発話終了
    max_segment_s: float = 15.0   # 長すぎる発話は強制的に区切る
    min_segment_s: float = 0.5
    energy_ratio: float = 3.0     # ノイズフロアの何倍で発話とみなすか
    initial_prompt: str = ""      # 固有名詞・専門用語のヒント（会議前情報から自動設定も可）
    extra: dict = field(default_factory=dict)


def list_devices() -> str:
    import soundcard as sc

    lines = ["[マイク]"]
    for m in sc.all_microphones(include_loopback=False):
        lines.append(f"  - {m.name}")
    lines.append("[ループバック（PC再生音）]")
    for m in sc.all_microphones(include_loopback=True):
        if getattr(m, "isloopback", False):
            lines.append(f"  - {m.name}")
    lines.append("[スピーカー]")
    for s in sc.all_speakers():
        lines.append(f"  - {s.name}")
    return "\n".join(lines)


def _find_mic(name: str | None, loopback: bool):
    """録音デバイスを選ぶ。ループバックは必ず isloopback のデバイスから選ぶ
    （ヘッドセット等でマイクとスピーカーが同名でもマイクを掴まないように）。"""
    import soundcard as sc

    if name is None:
        return None
    if loopback:
        if sys.platform == "darwin":
            # macOS はループバック非対応。BlackHole 等の仮想入力デバイスを名前で指定する
            if name == "":
                # 既定: BlackHole 等の仮想デバイスが入っていれば自動で使う
                for m in sc.all_microphones(include_loopback=False):
                    if any(k in m.name.lower() for k in ("blackhole", "loopback audio", "soundflower")):
                        return m
                return None
            return sc.get_microphone(id=name, include_loopback=False)
        cands = [m for m in sc.all_microphones(include_loopback=True) if getattr(m, "isloopback", False)]
        if name == "":
            spk = sc.default_speaker()
            for m in cands:
                if m.id == spk.id or m.name == spk.name:
                    return m
            raise RuntimeError(f"既定スピーカー({spk.name})のループバックが見つかりません")
        for m in cands:
            if name.lower() in m.name.lower():
                return m
        raise RuntimeError(f"ループバックデバイス '{name}' が見つかりません")
    if name == "":
        return sc.default_microphone()
    return sc.get_microphone(id=name, include_loopback=False)


class Segmenter:
    """シンプルなエネルギーベースの発話区切り（適応ノイズフロア）。"""

    def __init__(self, cfg: ASRConfig):
        import numpy as np

        self.np = np
        self.cfg = cfg
        self.floor = 0.003
        self.recent: list[float] = []   # 直近約6秒のブロック音量
        self.buf: list = []
        self.in_speech = False
        self.silence = 0
        self.t_start = 0.0

    def feed(self, block, t: float):
        np = self.np
        rms = float(np.sqrt(np.mean(block * block)) + 1e-9)
        # ノイズフロア = 直近約6秒の最小音量に追従する。
        # 発話には必ず息継ぎ・語間の小さい区間があるので最小値は雑音の大きさになる。
        # 下がる時はすぐ、上がる時はゆっくり（一定ノイズ下では数秒で追いつき15秒チャンクが続かない）。
        # 旧実装は発話中にフロアが少しずつ上がり、話し続けると数分で発話を拾えなくなっていた（2026-12-03 実機）。
        win = max(4, int(6.0 * SR / max(1, len(block))))
        self.recent.append(rms)
        if len(self.recent) > win:
            del self.recent[: len(self.recent) - win]
        target = min(self.recent)
        if target < self.floor:
            self.floor = target
        else:
            self.floor += 0.05 * (target - self.floor)
        is_voice = rms > max(self.floor * self.cfg.energy_ratio, 0.0015)
        out = None
        if is_voice:
            if not self.in_speech:
                self.in_speech = True
                self.t_start = t
                self.buf = []
            self.silence = 0
        if self.in_speech:
            self.buf.append(block)
            if not is_voice:
                self.silence += len(block)
            dur = sum(len(b) for b in self.buf) / SR
            if self.silence >= SR * self.cfg.silence_ms / 1000 or dur >= self.cfg.max_segment_s:
                audio = np.concatenate(self.buf)
                if dur >= self.cfg.min_segment_s:
                    out = (audio, self.t_start, t)
                self.in_speech = False
                self.buf = []
                self.silence = 0
        return out


class ASR:
    def __init__(self, cfg: ASRConfig, on_segment: Callable[[str, str, str, float, float], None], on_status: Callable[[str, str], None]):
        self.cfg = cfg
        self.on_segment = on_segment
        self.on_status = on_status
        self.q: queue.Queue = queue.Queue(maxsize=20)
        self.stop_ev = threading.Event()
        self.threads: list[threading.Thread] = []
        self.model = None
        self.t0 = time.time()

    def _load(self):
        self.backend = "faster-whisper"
        if self.cfg.model.startswith("mlx-community/") or self.cfg.device == "mlx":
            # Apple Silicon: mlx-whisper（Metal/GPUを使うので faster-whisper より大幅に速い）
            import mlx_whisper  # noqa: F401

            self.backend = "mlx"
            self.mlx_repo = self.cfg.model if "/" in self.cfg.model else "mlx-community/whisper-large-v3-turbo"
            self.on_status("loading", f"モデル読込中: {self.mlx_repo} (mlx) 初回はダウンロードに数分")
            import numpy as np

            self._mlx_transcribe(np.zeros(SR, dtype=np.float32))  # ウォームアップ（ダウンロード含む）
            return "mlx", "float16"
        from faster_whisper import WhisperModel

        dev = self.cfg.device
        if dev == "auto":
            try:
                import ctranslate2

                dev = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
            except Exception:  # noqa: BLE001
                dev = "cpu"
        ct = self.cfg.compute_type
        if ct == "default":
            ct = "float16" if dev == "cuda" else "int8"
        self.on_status("loading", f"モデル読込中: {self.cfg.model} ({dev}/{ct}) 初回はダウンロードに数分")
        self.model = WhisperModel(self.cfg.model, device=dev, compute_type=ct, cpu_threads=max(2, (os.cpu_count() or 4) // 2))
        return dev, ct

    def _mlx_transcribe(self, audio) -> str:
        import mlx_whisper

        r = mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=self.mlx_repo,
            language=self.cfg.language,
            condition_on_previous_text=False,
            initial_prompt=self.cfg.initial_prompt or None,
            no_speech_threshold=0.6,
        )
        return str(r.get("text", "")).strip()

    def _transcribe(self, audio) -> str:
        if self.backend == "mlx":
            return self._mlx_transcribe(audio)
        segments, _ = self.model.transcribe(
            audio,
            language=self.cfg.language,
            beam_size=self.cfg.beam_size,
            vad_filter=True,
            condition_on_previous_text=False,
            initial_prompt=self.cfg.initial_prompt or None,
            no_speech_threshold=0.6,
        )
        return "".join(s.text for s in segments).strip()

    def start(self, t0: float):
        self.t0 = t0
        self.stop_ev.clear()
        th = threading.Thread(target=self._run, daemon=True)
        th.start()
        self.threads = [th]

    def stop(self, wait: float = 0.0):
        self.stop_ev.set()
        if wait:
            for t in list(self.threads):
                t.join(timeout=wait)

    def _enqueue(self, item):
        try:
            self.q.put_nowait(item)
        except queue.Full:  # 認識が追いつかない時は古い発話を捨てて最新を優先
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
            self.on_status("on", "認識が追いついていません（--asr-model small 等の軽いモデルを推奨）")
            self.q.put_nowait(item)

    def _capture(self, mic, label: str, source: str, name: str | None, loopback: bool):
        import numpy as np

        seg = Segmenter(self.cfg)
        fails = 0
        zero_blocks = 0
        while not self.stop_ev.is_set():
            try:
                # blocksize を大きめ(0.5秒)にして、処理の揺らぎで音が欠けないようにする
                with mic.recorder(samplerate=SR, channels=1, blocksize=SR // 2) as rec:
                    fails = 0
                    while not self.stop_ev.is_set():
                        data = rec.record(numframes=BLOCK * 10)  # 300ms
                        block = np.asarray(data, dtype=np.float32).reshape(-1)
                        # 完全な0が続く＝OSが録音を許可していない（macOS のマイク許可が無いと黙って0が返る。2026-12-03 実機）
                        if not block.any():
                            zero_blocks += 1
                            if zero_blocks == 20:  # 約6秒
                                self.on_status("error", silent_input_hint(label, mic.name))
                        else:
                            if zero_blocks >= 20:
                                self.on_status("on", f"{label}の音声を受信しました")
                            zero_blocks = 0
                        out = seg.feed(block, time.time() - self.t0)
                        if out:
                            self._enqueue((out[0], out[1], out[2], label, source))
            except Exception as e:  # noqa: BLE001 - デバイス切替(Bluetooth接続等)からの自動復帰
                fails += 1
                self.on_status("on" if fails < 3 else "error", f"{label}の録音を再接続中: {e}")
                time.sleep(2)
                try:
                    mic = _find_mic(name, loopback) or mic
                except Exception:  # noqa: BLE001
                    pass

    def _run(self):
        # 1) 先に録音デバイスを確認（モデルの大きなダウンロード前に分かるように）
        devices, errors = [], []
        for name, label, src, lb in (
            (self.cfg.mic, self.cfg.mic_label, "mic", False),
            (self.cfg.loopback, self.cfg.loopback_label, "loopback", True),
        ):
            if name is None:
                continue
            try:
                mic = _find_mic(name, lb)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{label}({name or '既定'}): {type(e).__name__} {e}".strip())
                continue
            if mic is None:  # macOS で --loopback 未指定
                errors.append(f"{label}: macOSで相手の声を録るには BlackHole 2ch を入れて「複数出力装置」を出力先に（入れると自動で使います。README参照）")
                continue
            devices.append((mic, label, src, name, lb))
        if not devices:
            self.on_status("error", "録音デバイスがありません: " + " / ".join(errors) + "（--list-devices で確認、または --asr livecaptions / --no-asr）")
            return
        # 2) モデル読込（未インストールとダウンロード失敗を区別）
        try:
            dev, ct = self._load()
        except ImportError as e:
            hint = "pip install mlx-whisper" if self.cfg.model.startswith("mlx-community/") else "pip install -r requirements-asr.txt"
            self.on_status("error", f"音声認識ライブラリが未インストールです: {e} → {hint}")
            return
        except Exception as e:  # noqa: BLE001
            self.on_status(
                "error",
                f"音声認識モデルを取得/読込できません: {type(e).__name__} {e} → ネットワーク(HuggingFace)接続を確認、"
                "またはダウンロード済みモデルのフォルダを --asr-model に指定",
            )
            return
        caps = []
        for mic, label, src, name, lb in devices:
            t = threading.Thread(target=self._capture, args=(mic, label, src, name, lb), daemon=True)
            t.start()
            self.threads.append(t)
            caps.append(f"{label}={mic.name}")
        if errors:
            caps.append("⚠ " + " / ".join(errors))
        self.on_status("on", f"{self.cfg.model} ({dev}/{ct}) / " + ", ".join(caps))
        while not self.stop_ev.is_set():
            try:
                audio, ts, te, label, src = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                text = self._transcribe(audio)
            except Exception as e:  # noqa: BLE001
                self.on_status("error", f"認識エラー: {e}")
                continue
            text = clean_text(text)
            if text:
                self.on_segment(text, label, src, ts, te)
        self.on_status("off", "停止")


def silent_input_hint(label: str, name: str) -> str:
    if sys.platform == "darwin":
        how = (
            "macOS のマイク許可がありません → システム設定 > プライバシーとセキュリティ > マイク で、"
            "このツールを起動したアプリ（ターミナル / VS Code など）をオンにして、そのアプリを再起動"
        )
        if "blackhole" in name.lower():
            how = "BlackHole に音が流れていません → Audio MIDI設定の「複数出力装置」を出力先にしているか確認（" + how + "）"
    else:
        how = "OSの設定でマイクが無効・ミュートになっていないか確認（Windows: 設定 > プライバシー > マイク）"
    return f"{label}（{name}）の音声がずっと無音（0）です: {how}"


def clean_text(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    for h in HALLUCINATIONS:
        if h in text and len(text) < len(h) + 8:
            return ""
    # 同じフレーズの異常な繰り返しを圧縮
    text = re.sub(r"(.{2,12}?)\1{3,}", r"\1", text)
    return text
