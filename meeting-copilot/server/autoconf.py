"""PCに合うモデルを自動で選ぶ（--llm-model auto / --asr-model auto）。

実測（2026-12-04, MacBook Pro Apple M5 / メモリ32GB, Ollama 0.40.19）:
  LLM  qwen3:30b-a3b 約45トークン/秒・ボード更新 中央値9秒・回答案 中央値13秒・出力の崩れ0回
       qwen3:8b      約22トークン/秒・ボード更新 中央値14秒・回答案 中央値24秒
       qwen3:4b      約38トークン/秒だが回答案の出力が崩れることがある（9回中2回）
       → 30b-a3b は「30Bだが1回に動くのは3B」の構造で、メモリさえあれば 8b より速くて賢い
  音声認識 mlx-whisper large-v3-turbo 1発話 約0.8秒（実時間の0.07倍）
           faster-whisper kotoba（CPU int8）1発話 約5秒（実時間の0.5倍）
"""
from __future__ import annotations

import json
import os
import platform
import sys
import urllib.request

ASR_DEFAULT = "kotoba-tech/kotoba-whisper-v2.0-faster"
ASR_MLX = "mlx-community/whisper-large-v3-turbo"
LLM_DEFAULT = "qwen3:8b"
LLM_BIG = "qwen3:30b-a3b"   # 18GB。メモリ32GB以上で推奨


def total_memory_gb() -> float:
    try:
        if sys.platform == "win32":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]

            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return m.ullTotalPhys / 1024**3
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3
    except Exception:  # noqa: BLE001
        return 0.0


def pulled_models(base_url: str = "http://localhost:11434") -> list[str]:
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/api/tags", timeout=3) as r:
            return [m.get("name", "") for m in json.loads(r.read().decode()).get("models", [])]
    except Exception:  # noqa: BLE001
        return []


def pick_llm_model(base_url: str = "http://localhost:11434", mem_gb: float | None = None, models: list[str] | None = None) -> tuple[str, str]:
    """(モデル名, 理由)。取得済みのモデルからメモリに合うものを選ぶ。"""
    mem = total_memory_gb() if mem_gb is None else mem_gb
    have = pulled_models(base_url) if models is None else models
    if mem >= 30 and LLM_BIG in have:
        return LLM_BIG, f"メモリ{mem:.0f}GB・{LLM_BIG} 取得済み"
    if LLM_DEFAULT in have:
        return LLM_DEFAULT, f"メモリ{mem:.0f}GB" + (f"（{LLM_BIG} を ollama pull すると速く賢くなります）" if mem >= 30 else "")
    q = [m for m in have if m.startswith("qwen3")]
    if q:
        return q[0], "取得済みの qwen3"
    return LLM_DEFAULT, "既定（未取得なら ollama pull qwen3:8b）"


def pick_asr_model() -> tuple[str, str]:
    if sys.platform == "darwin" and platform.machine() == "arm64":
        try:
            import mlx_whisper  # noqa: F401

            return ASR_MLX, "Apple Silicon・mlx-whisper あり（GPUで高速）"
        except ImportError:
            return ASR_DEFAULT, "Apple Silicon: pip install mlx-whisper で約6倍速くなります"
    return ASR_DEFAULT, "既定"
