"""ローカル音声認識：マイク(=自分) と PC再生音(=相手, ループバック) を別々に取り込み、
発話区切り(VAD)ごとに faster-whisper で文字起こしする。

依存（任意インストール）: numpy, soundcard, faster-whisper
  pip install -r requirements-asr.txt

- Windows : PC再生音は WASAPI ループバック（追加ソフト不要）
- macOS   : BlackHole 等の仮想デバイスを「複数出力装置」に含め、--loopback "BlackHole" を指定
- Linux   : PulseAudio/PipeWire の monitor デバイス
"""
from __future__ import annotations

import queue
import re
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
    import soundcard as sc

    if name is None:
        return None
    if loopback:
        if name == "":
            spk = sc.default_speaker()
            return sc.get_microphone(id=str(spk.name), include_loopback=True)
        return sc.get_microphone(id=name, include_loopback=True)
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
        self.buf: list = []
        self.in_speech = False
        self.silence = 0
        self.t_start = 0.0

    def feed(self, block, t: float):
        np = self.np
        rms = float(np.sqrt(np.mean(block * block)) + 1e-9)
        if not self.in_speech:
            self.floor = 0.95 * self.floor + 0.05 * min(rms, self.floor * 2)
        is_voice = rms > max(self.floor * self.cfg.energy_ratio, 0.004)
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
        self.q: queue.Queue = queue.Queue()
        self.stop_ev = threading.Event()
        self.threads: list[threading.Thread] = []
        self.model = None
        self.t0 = time.time()

    def _load(self):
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
        self.model = WhisperModel(self.cfg.model, device=dev, compute_type=ct)
        return dev, ct

    def start(self, t0: float):
        self.t0 = t0
        self.stop_ev.clear()
        th = threading.Thread(target=self._run, daemon=True)
        th.start()
        self.threads = [th]

    def stop(self):
        self.stop_ev.set()

    def _capture(self, mic, label: str, source: str):
        import numpy as np

        seg = Segmenter(self.cfg)
        try:
            with mic.recorder(samplerate=SR, channels=1, blocksize=BLOCK) as rec:
                while not self.stop_ev.is_set():
                    data = rec.record(numframes=BLOCK * 10)  # 300ms
                    block = np.asarray(data, dtype=np.float32).reshape(-1)
                    now = time.time() - self.t0
                    out = seg.feed(block, now)
                    if out:
                        self.q.put((out[0], out[1], out[2], label, source))
        except Exception as e:  # noqa: BLE001
            self.on_status("error", f"{label}の録音エラー: {e}")

    def _run(self):
        try:
            dev, ct = self._load()
        except Exception as e:  # noqa: BLE001
            self.on_status("error", f"faster-whisper を読み込めません: {e}  → pip install -r requirements-asr.txt")
            return
        caps = []
        for name, label, src, lb in (
            (self.cfg.mic, self.cfg.mic_label, "mic", False),
            (self.cfg.loopback, self.cfg.loopback_label, "loopback", True),
        ):
            if name is None:
                continue
            try:
                mic = _find_mic(name, lb)
            except Exception as e:  # noqa: BLE001
                self.on_status("error", f"{label}のデバイスが見つかりません({name or '既定'}): {e}")
                continue
            t = threading.Thread(target=self._capture, args=(mic, label, src), daemon=True)
            t.start()
            caps.append(f"{label}={mic.name}")
        if not caps:
            self.on_status("error", "録音デバイスがありません（--list-devices で確認）")
            return
        self.on_status("on", f"{self.cfg.model} ({dev}/{ct}) / " + ", ".join(caps))
        while not self.stop_ev.is_set():
            try:
                audio, ts, te, label, src = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                segments, _ = self.model.transcribe(
                    audio,
                    language=self.cfg.language,
                    beam_size=self.cfg.beam_size,
                    vad_filter=True,
                    condition_on_previous_text=False,
                    initial_prompt=self.cfg.initial_prompt or None,
                    no_speech_threshold=0.6,
                )
                text = "".join(s.text for s in segments).strip()
            except Exception as e:  # noqa: BLE001
                self.on_status("error", f"認識エラー: {e}")
                continue
            text = clean_text(text)
            if text:
                self.on_segment(text, label, src, ts, te)
        self.on_status("off", "停止")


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
