"""手元資料（製品資料・FAQ・過去の議事録・価格表など）のローカル検索。

  python run.py --kb ./my_kb      # フォルダ内の .md / .txt を読み込む

相手の発言に関係する記述を BM25（文字2-gram、追加ライブラリ不要）で探し、
コパイロットの回答案の根拠としてLLMに渡す＋画面に「手元資料から」として表示する。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path


def _grams(text: str) -> list[str]:
    t = re.sub(r"[\s、。,.!！?？「」『』（）()・:：\-]", "", text.lower())
    # 英数字は単語、それ以外は文字2-gram
    words = re.findall(r"[a-z0-9]{2,}", t)
    jp = re.sub(r"[a-z0-9]+", " ", t)
    grams = [jp[i : i + 2] for i in range(len(jp) - 1) if " " not in jp[i : i + 2]]
    return words + grams


class KnowledgeBase:
    def __init__(self, chunk_chars: int = 400):
        self.chunk_chars = chunk_chars
        self.chunks: list[dict] = []
        self.df: Counter = Counter()
        self.avgdl = 1.0

    def load_dir(self, path: str) -> int:
        root = Path(path)
        files = [p for p in sorted(root.rglob("*")) if p.suffix.lower() in (".md", ".txt") and p.is_file()]
        for f in files:
            try:
                self.add_text(f.read_text(encoding="utf-8", errors="replace"), f.stem)
            except OSError:
                continue
        self._index()
        return len(self.chunks)

    def add_text(self, text: str, title: str):
        heading = title
        buf = ""
        for para in re.split(r"\n\s*\n", text):
            para = para.strip()
            if not para:
                continue
            m = re.match(r"^#{1,6}\s+(.+)", para)
            if m:
                if buf:
                    self.chunks.append({"title": heading, "text": buf.strip()})
                    buf = ""
                heading = f"{title} / {m.group(1).strip()}"
                para = para[m.end():].strip()
                if not para:
                    continue
            if len(buf) + len(para) > self.chunk_chars and buf:
                self.chunks.append({"title": heading, "text": buf.strip()})
                buf = ""
            buf += para + "\n"
        if buf.strip():
            self.chunks.append({"title": heading, "text": buf.strip()})

    def _index(self):
        self.df = Counter()
        total = 0
        for c in self.chunks:
            g = _grams(c["title"] + " " + c["text"])
            c["tf"] = Counter(g)
            c["len"] = len(g)
            total += len(g)
            self.df.update(set(g))
        self.avgdl = total / max(1, len(self.chunks))

    def search(self, query: str, k: int = 3, min_score: float = 3.0) -> list[dict]:
        if not self.chunks or not query.strip():
            return []
        q = set(_grams(query))
        n = len(self.chunks)
        scored = []
        for c in self.chunks:
            s = 0.0
            for g in q:
                f = c["tf"].get(g, 0)
                if not f:
                    continue
                idf = math.log(1 + (n - self.df[g] + 0.5) / (self.df[g] + 0.5))
                s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * c["len"] / self.avgdl))
            if s >= min_score:
                scored.append((s, c))
        scored.sort(key=lambda x: -x[0])
        return [{"title": c["title"], "text": c["text"][:300], "score": round(s, 1)} for s, c in scored[:k]]


def hotwords_from_context(context: str, limit: int = 40) -> str:
    """会議前情報から固有名詞っぽい語を抜き出して音声認識のヒントにする。"""
    words: list[str] = []
    for w in re.findall(r"[ァ-ヴー]{3,}|[A-Za-z][A-Za-z0-9\-\.]{1,}|[一-龥]{2,6}(?:様|さん)|株式会社[一-龥ァ-ヴーA-Za-z]+", context):
        if w not in words:
            words.append(w)
    return " ".join(words[:limit])
