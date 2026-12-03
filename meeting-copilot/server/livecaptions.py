"""Windows 11「ライブキャプション」の字幕を取り込む音声認識ソース（GPU不要・PC内で処理・日本語対応）。

使い方:
  1) Windows 11 22H2 以降で「設定 > アクセシビリティ > キャプション」から日本語の音声認識を有効化
     （初回に言語ファイルのダウンロードあり）
  2) ライブキャプションの設定で「マイクのオーディオを含める」をON/OFF（自分の声も拾うか）
  3) pip install uiautomation
  4) python run.py --asr livecaptions

注意: ライブキャプションは話者を区別しないため、話者名は --them（既定「相手」）になる。
      字幕は随時書き換わるので、句点等で確定した文だけを取り込む。
"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from collections import deque
from typing import Callable

SENT_END = re.compile(r"(?<=[。．！？!?\?])")


def _norm(s: str) -> str:
    return re.sub(r"[\s、。．,.!！?？]", "", s)


class CaptionDiffer:
    """字幕全文のスナップショット列から『新しく確定した文』を取り出す。"""

    def __init__(self, history: int = 80):
        self.emitted: deque[str] = deque(maxlen=history)

    def feed(self, text: str) -> tuple[list[str], str]:
        text = (text or "").replace("\r", "\n")
        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
        joined = "".join(lines)
        parts = [p.strip() for p in SENT_END.split(joined) if p.strip()]
        if not parts:
            return [], ""
        partial = ""
        if not re.search(r"[。．！？!?\?]$", parts[-1]):
            partial = parts.pop()
        new = []
        for p in parts:
            n = _norm(p)
            if len(n) < 2:
                continue
            if any(n == e or (len(n) > 6 and (n in e or e in n)) for e in self.emitted):
                continue
            self.emitted.append(n)
            new.append(p)
        return new, partial


class LiveCaptionsSource:
    def __init__(
        self,
        on_segment: Callable[[str, str, str, float, float], None],
        on_status: Callable[[str, str], None],
        speaker: str = "相手",
        poll: float = 0.4,
        on_partial: Callable[[str, str], None] | None = None,
    ):
        self.on_segment = on_segment
        self.on_status = on_status
        self.on_partial = on_partial
        self.speaker = speaker
        self.poll = poll
        self.stop_ev = threading.Event()
        self.t0 = time.time()

    def start(self, t0: float):
        self.t0 = t0
        self.stop_ev.clear()
        self._th = threading.Thread(target=self._run, daemon=True)
        self._th.start()

    def stop(self, wait: float = 0.0):
        self.stop_ev.set()
        if wait and getattr(self, "_th", None):
            self._th.join(timeout=wait)

    def _find(self, auto):
        win = auto.WindowControl(searchDepth=1, ClassName="LiveCaptionsDesktopWindow")
        if not win.Exists(1, 0.5):
            return None
        el = win.TextControl(searchDepth=10, AutomationId="CaptionsTextBlock")
        return el if el.Exists(1, 0.5) else None

    def _run(self):
        try:
            import uiautomation as auto  # Windows専用
        except Exception as e:  # noqa: BLE001
            self.on_status("error", f"uiautomation を読み込めません（Windows専用）: {e} → pip install uiautomation")
            return
        with auto.UIAutomationInitializerInThread():
            el = self._find(auto)
            if el is None:
                try:
                    subprocess.Popen(["LiveCaptions.exe"])  # 起動を試みる
                except OSError:
                    pass
                for _ in range(20):
                    time.sleep(0.5)
                    el = self._find(auto)
                    if el is not None:
                        break
            if el is None:
                self.on_status("error", "ライブキャプションが見つかりません（Win+Ctrl+L で起動してください）")
                return
            self.on_status("on", "Windows ライブキャプションから取り込み中")
            differ = CaptionDiffer()
            last_partial = ""
            while not self.stop_ev.is_set():
                try:
                    text = el.Name
                except Exception:  # noqa: BLE001 - ウィンドウが閉じられた等
                    el = self._find(auto)
                    if el is None:
                        time.sleep(1)
                    continue
                new, partial = differ.feed(text)
                now = time.time() - self.t0
                for s in new:
                    self.on_segment(s, self.speaker, "livecaptions", max(0.0, now - len(s) / 7), now)
                if self.on_partial and partial != last_partial:
                    self.on_partial(partial, self.speaker)
                    last_partial = partial
                time.sleep(self.poll)
        self.on_status("off", "停止")
