"""発話区切り（Segmenter）の回帰テスト。

実機（Mac・2026-12-03）で、話し続けると数分でノイズフロアがせり上がり、
後半の発話がほとんど区切られなくなる（＝文字起こしされない）不具合があった。
"""
import numpy as np
import pytest

pytest.importorskip("numpy")
from server.asr import SR, ASRConfig, Segmenter  # noqa: E402

BLOCK = 4800  # 300ms（_capture と同じ）


def _speech(sec: float, rng, amp: float = 0.08) -> np.ndarray:
    """音声らしい信号: 音節ごと(約0.15秒)に強弱がつく帯域ノイズ。"""
    n = int(SR * sec)
    t = np.arange(n) / SR
    env = 0.55 + 0.45 * np.abs(np.sin(2 * np.pi * 3.3 * t))
    return (rng.normal(0, amp, n) * env).astype(np.float32)


def _run(audio: np.ndarray, cfg: ASRConfig | None = None):
    seg = Segmenter(cfg or ASRConfig())
    outs = []
    for k in range(0, len(audio), BLOCK):
        o = seg.feed(audio[k : k + BLOCK], k / SR)
        if o:
            outs.append(o)
    return outs


def _meeting(rng, n_utts=40, gap=0.9, noise=0.002, long_silence_at=None):
    parts, spans, t = [], [], 0.0
    for i in range(n_utts):
        d = 3.0 + (i % 5) * 1.5  # 3〜9秒の発話
        parts.append(_speech(d, rng))
        spans.append((t, t + d))
        t += d
        g = gap + (8.0 if long_silence_at == i else 0.0)
        parts.append(np.zeros(int(SR * g), np.float32))
        t += g
    audio = np.concatenate(parts)
    return audio + rng.normal(0, noise, len(audio)).astype(np.float32), spans


def _covered(outs, spans):
    """各発話のうち、いずれかの区切りに入った割合（秒数ベース）。"""
    tot = got = 0.0
    for s, e in spans:
        tot += e - s
        for a, ts, te in outs:
            got += max(0.0, min(e, te) - max(s, ts))
    return got / tot


def test_long_meeting_does_not_go_deaf():
    rng = np.random.default_rng(1)
    audio, spans = _meeting(rng, long_silence_at=20)
    outs = _run(audio)
    # 後半（最後の10発話）も拾えていること
    late = [o for o in outs if o[1] >= spans[30][0] - 0.5]
    assert _covered(outs, spans) > 0.9
    assert len(late) >= 8


def test_constant_noise_does_not_stick_in_speech():
    """大きめの一定ノイズ（空調など）だけが続いても、15秒チャンクを出し続けない。"""
    rng = np.random.default_rng(2)
    audio = rng.normal(0, 0.02, SR * 90).astype(np.float32)
    outs = _run(audio)
    late = [o for o in outs if o[1] > 30]
    assert len(late) <= 1


def test_speech_after_noise_is_detected():
    rng = np.random.default_rng(3)
    noise = rng.normal(0, 0.004, SR * 20).astype(np.float32)
    audio = np.concatenate([noise, noise[: SR * 5] + _speech(5, rng), noise[: SR * 3]])
    outs = _run(audio)
    assert any(ts >= 19 and te - ts >= 3 for _, ts, te in outs)


def test_silent_input_hint_mentions_fix():
    from server.asr import silent_input_hint

    msg = silent_input_hint("自分", "MacBook Proのマイク")
    assert "無音" in msg and ("マイク" in msg)
