"""会議状態の管理と、ボード更新／コパイロット更新のループ。"""
from __future__ import annotations

import asyncio
import difflib
import json
import re
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import profiles, prompts, rules
from .llm import LLM

MAX_TRANSCRIPT_IN_STATE = 300


@dataclass
class EngineConfig:
    board_interval: float = 30.0      # 秒: ボード更新の最短間隔
    board_min_chars: int = 200        # 新規文字数がこれ未満なら（間隔を過ぎても）待つ
    board_max_chars: int = 2000       # 1回のLLM呼び出しに渡す最大文字数（超過分は次回）。CPUのみなら1200程度に
    board_force_after: float = 90.0   # 文字数が少なくてもこの秒数経ったら更新
    copilot_interval: float = 15.0    # 秒: コパイロット更新の最短間隔
    copilot_window: float = 90.0      # 秒: コパイロットに渡す直近の範囲
    log_dir: str = "logs"
    title: str = "会議"
    mode: str = "general"           # server/profiles.py の会議タイプ


def _norm(s: str) -> str:
    return re.sub(r"[\s、。,.!！?？「」『』（）()・]", "", s or "")


def _similar(a: str, b: str, th: float = 0.72) -> bool:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na in nb or nb in na:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= th


def _bigrams(s: str) -> set[str]:
    s = _norm(s)
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _dup(a: str, b: str) -> bool:
    """付箋（決定・TODO・懸念・問い）の重複判定。語順が違う言い換え
    （「概算見積を三パターン作成」と「三パターンの概算見積作成」）も同じとみなす。"""
    if _similar(a, b):
        return True
    ba, bb = _bigrams(a), _bigrams(b)
    if len(ba) < 4 or len(bb) < 4:
        return False
    return len(ba & bb) / min(len(ba), len(bb)) >= 0.65


def _lst(v) -> list:
    """LLM出力の「リストのはずの値」を安全にリスト化（文字列が1文字ずつ分解される事故を防ぐ）。"""
    if isinstance(v, list):
        return v
    if isinstance(v, (str, dict)) and v:
        return [v]
    return []


def _txt(v, key: str = "text") -> str:
    if isinstance(v, dict):
        v = v.get(key) or next((x for x in v.values() if isinstance(x, str)), "")
    return str(v or "").strip()


def _coverage(short: str, long: str) -> float:
    """short の文字のうち long に順序どおり含まれる割合。"""
    ns, nl = _norm(short), _norm(long)
    if not ns or not nl:
        return 0.0
    m = difflib.SequenceMatcher(None, ns, nl, autojunk=False)
    return sum(b.size for b in m.get_matching_blocks()) / len(ns)


def _is_echo(mic_text: str, mic_t: float, lb_text: str, lb_t: float, lb_end: float) -> bool:
    """マイク側の断片が、相手側（ループバック）の発話の回り込みか。
    時間: 相手の発話の始まり〜終わりの間に始まっている（相手が話し終えた後の自分の返事は対象外）。"""
    if not (lb_t - 1.5 <= mic_t <= max(lb_t + 1.0, lb_end - 0.3)):
        return False
    return _similar(mic_text, lb_text, 0.6) or _coverage(mic_text, lb_text) >= 0.6


_TEMPLATE_RE = re.compile(r"^(質問|懸念|missing|回答案?|リスク)\s*\d+$|1文で|問われていること|結論→理由|答え方のヒント", re.I)


def _looks_like_template(out: dict) -> bool:
    """コパイロットの出力が、項目の説明や番号の雛形（「質問1」など）を写しただけか。"""
    texts = [str(out.get("focus", ""))]
    texts += [_txt(r) for r in _lst(out.get("replies"))]
    texts += [_txt(x, "q") for x in _lst(out.get("ask"))] + [_txt(x) for x in _lst(out.get("risks"))] + [_txt(x) for x in _lst(out.get("missing"))]
    hits = sum(1 for t in texts if t and _TEMPLATE_RE.search(t.strip()))
    return hits >= 2


def _fmt_t(sec: float) -> str:
    sec = int(max(0, sec))
    return f"{sec // 60:02d}:{sec % 60:02d}"


class Engine:
    def __init__(self, llm: LLM, cfg: EngineConfig | None = None, copilot_llm: LLM | None = None):
        self.llm = llm
        self.copilot_llm = copilot_llm or llm   # 回答案だけ小さく速いモデルにする場合
        self.cfg = cfg or EngineConfig()
        self.subscribers: set[asyncio.Queue] = set()
        self.status = {"asr": "off", "asr_detail": "", "llm": llm.label, "llm_detail": "", "busy": False}
        self.context = ""
        self.kb = None                     # server/kb.py KnowledgeBase（--kb 指定時）
        self._llm_ok: bool | None = None
        self._board_lock = asyncio.Lock()
        self._llm_lock = asyncio.Lock()   # Ollama はCPUだと1件ずつしか捌けないので直列化
        self._gen = 0                      # reset() 世代。reset 前に始まったLLM結果を捨てる
        self._last_persist = 0.0
        self._copilot_lock = asyncio.Lock()
        self._wake_board = asyncio.Event()
        self._wake_copilot = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self.reset()

    # ------------------------------------------------------------------ state
    def reset(self):
        now = time.time()
        self._gen = getattr(self, "_gen", 0) + 1
        self.started_at = now
        self.segments: list[dict] = []
        self.board_cursor = 0          # ボードに反映済みの segments の index
        self.last_board_at = now
        self.last_copilot_at = 0.0
        self.copilot_cursor = 0
        self.kw = Counter()
        self._ids = Counter()
        self._theme_auto = True     # テーマ・全体要約をルールで埋めてよいか（LLMが作ったら False）
        self._summary_auto = True
        self.state = {
            "meeting": {"title": self.cfg.title, "mode": profiles.get(self.cfg.mode)["name"], "theme": "", "summary": "", "started_at": now, "elapsed": 0.0, "mood": ""},
            "topics": [],
            "decisions": [],
            "actions": [],
            "concerns": [],
            "questions": [],
            "keywords": [],
            "relations": [],
            "copilot": {"updated_at": 0, "focus": "", "replies": [], "ask": [], "anticipate": [], "risks": [], "missing": []},
            "transcript": [],
            "stats": {"segments": 0, "chars": 0, "llm_calls": 0},
        }
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        self.log_path = Path(self.cfg.log_dir) / stamp
        self._log_ready = False

    def _id(self, prefix: str) -> str:
        self._ids[prefix] += 1
        return f"{prefix}{self._ids[prefix]}"

    def elapsed(self) -> float:
        return time.time() - self.started_at

    def snapshot(self) -> dict:
        self.state["meeting"]["elapsed"] = self.elapsed() if not self.segments else max(self.elapsed(), self.segments[-1].get("end", 0))
        self.state["stats"]["llm_calls"] = self.llm.calls + (self.copilot_llm.calls if self.copilot_llm is not self.llm else 0)
        return self.state

    @property
    def active_topic(self) -> dict | None:
        for t in reversed(self.state["topics"]):
            if t["status"] == "active":
                return t
        return None

    # ------------------------------------------------------------- pub/sub
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self.subscribers.discard(q)

    def broadcast(self, msg: dict):
        for q in list(self.subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def set_status(self, **kw):
        self.status.update(kw)
        self.broadcast({"type": "status", "status": dict(self.status)})

    def push_state(self, persist_now: bool = False):
        self.broadcast({"type": "state", "state": self.snapshot()})
        if persist_now or time.time() - self._last_persist > 5:
            self._last_persist = time.time()
            self._persist()

    # ------------------------------------------------------------- ingest
    def add_segment(self, text: str, speaker: str = "", source: str = "manual", t: float | None = None, end: float | None = None) -> dict | None:
        text = (text or "").strip()
        if not text:
            return None
        start = self.elapsed() if t is None else float(t)
        # エコー除去: スピーカーの音をマイクが拾った重複（ヘッドホン未使用時）を捨てる
        # エコー除去: スピーカーの音をマイクが拾った重複（ヘッドホン未使用時）を捨てる。
        # 相手の1発話がマイク側では2〜3個に分かれて届くので、相手の発話時間内に始まり
        # 文字の大部分が相手側の文に含まれるマイク断片はすべてエコーとみなす（2026-12-03 実機シミュレーション）。
        if source in ("mic", "loopback"):
            end_ = end if end is not None else start + max(1.0, len(text) / 7)
            if source == "mic":
                if any(p["source"] == "loopback" and _is_echo(text, start, p["text"], p["t"], p["end"]) for p in self.segments[-12:]):
                    return None
            else:
                echoes = [p for p in self.segments[-12:] if p["source"] == "mic" and _is_echo(p["text"], p["t"], text, start, end_)]
                if echoes:
                    # 相手側（ループバック）の文字起こしが正（マイク経由は音がこもり誤認識が多い）。先に入ったマイク側を置き換える
                    keep = echoes[0]
                    keep.update(text=text, speaker=speaker or keep["speaker"], source=source, end=round(end_, 1))
                    for p in echoes[1:]:
                        self._drop_segment(p)
                    self._append_log("transcript.jsonl", {**keep, "replaced_echo": True})
                    self.push_state()
                    return None
        seg = {
            "id": self._id("s"),
            "t": round(start, 1),
            "end": round(end if end is not None else start + max(1.0, len(text) / 7), 1),
            "speaker": speaker or "",
            "text": text,
            "source": source,
        }
        self.segments.append(seg)
        tr = self.state["transcript"]
        tr.append(seg)
        if len(tr) > MAX_TRANSCRIPT_IN_STATE:
            del tr[: len(tr) - MAX_TRANSCRIPT_IN_STATE]
        st = self.state["stats"]
        st["segments"] += 1
        st["chars"] += len(text)
        self.broadcast({"type": "segment", "segment": seg})
        self._append_log("transcript.jsonl", seg)
        # 相手からの質問はコパイロットを即起動
        if speaker not in ("自分", "me") and any(rules.is_question(x) for x in rules.split_sentences(text)):
            # LLMの回答案を待つ間も「いま問われていること」は即表示
            q = [x for x in rules.split_sentences(text) if rules.is_question(x)][-1]
            self.state["copilot"]["focus"] = f"❓{speaker or '相手'}: {q[:120]}（回答案を作成中…）"
            self.state["copilot"]["updated_at"] = time.time()
            self.broadcast({"type": "state", "state": self.snapshot()})
            self._wake_copilot.set()
        if self._pending_chars() >= self.cfg.board_max_chars:
            self._wake_board.set()
        return seg

    def _drop_segment(self, seg: dict):
        try:
            i = next(k for k, x in enumerate(self.segments) if x is seg)
        except StopIteration:
            return
        del self.segments[i]
        if i < self.board_cursor:
            self.board_cursor -= 1
        if i < self.copilot_cursor:
            self.copilot_cursor -= 1
        tr = self.state["transcript"]
        self.state["transcript"] = [x for x in tr if x is not seg]
        self.state["stats"]["segments"] -= 1
        self.state["stats"]["chars"] -= len(seg["text"])
        self._append_log("transcript.jsonl", {"id": seg["id"], "dropped": True})

    def _pending_chars(self) -> int:
        return sum(len(s["text"]) for s in self.segments[self.board_cursor :])

    # --------------------------------------------------------------- loops
    def start(self):
        loop = asyncio.get_event_loop()
        self._tasks = [loop.create_task(self._board_loop()), loop.create_task(self._copilot_loop())]

    async def stop(self):
        for t in self._tasks:
            t.cancel()

    async def _llm_ready(self) -> bool:
        if self.llm.cfg.backend == "none":
            return False
        if self._llm_ok is None or not self._llm_ok:
            ok, detail = await asyncio.to_thread(self.llm.available)
            self._llm_ok = ok
            self.set_status(llm=self.llm.label if ok else f"rules（{self.llm.label} 不可）", llm_detail="" if ok else detail)
        return bool(self._llm_ok)

    async def _board_loop(self):
        while True:
            try:
                await asyncio.wait_for(self._wake_board.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            forced = self._wake_board.is_set()
            self._wake_board.clear()
            pending = self._pending_chars()
            since = time.time() - self.last_board_at
            due = (since >= self.cfg.board_interval and pending >= self.cfg.board_min_chars) or (
                since >= self.cfg.board_force_after and pending > 0
            )
            # 相手の質問への回答案を優先（LLMを先に譲る）
            if pending and (forced or due) and not self._wake_copilot.is_set():
                try:
                    await self.update_board()
                except Exception as e:  # noqa: BLE001 - ループは絶対に止めない
                    self.set_status(llm_detail=f"board例外: {e}"[:200])
                    await asyncio.sleep(2)

    async def _copilot_loop(self):
        while True:
            try:
                await asyncio.wait_for(self._wake_copilot.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            forced = self._wake_copilot.is_set()
            has_new = self.copilot_cursor < len(self.segments)
            since = time.time() - self.last_copilot_at
            if has_new and (since >= self.cfg.copilot_interval or (forced and since >= 4)):
                self._wake_copilot.clear()
                try:
                    await self.update_copilot()
                except Exception as e:  # noqa: BLE001
                    self.set_status(llm_detail=f"copilot例外: {e}"[:200])
                    await asyncio.sleep(2)
            elif not has_new:
                self._wake_copilot.clear()

    # ---------------------------------------------------------- profiles
    @property
    def profile(self) -> dict:
        return profiles.get(self.cfg.mode)

    def _board_system(self) -> str:
        extra = self.profile.get("board")
        return prompts.BOARD_SYSTEM + (f"\n会議タイプ: {self.profile['name']}。{extra}\n" if extra else "")

    def _copilot_system(self) -> str:
        p = self.profile
        checks = "、".join(c[0] for c in p["checklist"])
        return prompts.COPILOT_SYSTEM + f"\n会議タイプ: {p['name']}\n着眼点: {p['copilot']}\nmissing は特に次の観点で判断: {checks}\n"

    # ---------------------------------------------------------- board update
    def _board_prompt(self, new_segs: list[dict]) -> str:
        st = self.state
        closed = [t for t in st["topics"] if t["status"] == "closed"]
        lines = []
        if self.context:
            lines.append(
                "## 会議前情報（用語・立場の理解にだけ使う。ここに書かれた目標や予定を、発言が無いのに決定・TODO・懸念・問いにしない）\n"
                + self.context[:1500]
            )
        lines.append(f"## 現在のボード\nテーマ: {st['meeting']['theme'] or '(未設定)'}\n全体要約: {st['meeting']['summary'] or '(未作成)'}")
        if closed:
            old = closed[:-8]
            if old:
                lines.append("過去トピック(古い): " + " / ".join(t["title"] for t in old))
            lines.append("終了トピック:\n" + "\n".join(f"- [{_fmt_t(t['start'])}] {t['title']}: {t['summary']}" for t in closed[-8:]))
        at = self.active_topic
        if at:
            dur = max(0.0, (new_segs[0]["t"] if new_segs else at["end"]) - at["start"])
            lines.append(
                f"現在のトピック: {at['title']} ({at['icon']}) — {_fmt_t(at['start'])}開始・{int(dur // 60)}分経過\n要約: {at['summary']}\n要点:\n"
                + "\n".join(f"- {p}" for p in at["points"])
            )
        else:
            lines.append("現在のトピック: なし（最初のトピックを action=new で作成）")
        def tail(items, key="text", n=8):
            return "\n".join(f"- {i[key]}" for i in items[-n:]) or "(なし)"
        lines.append("既出の決定:\n" + tail(st["decisions"]))
        lines.append("既出のTODO:\n" + tail(st["actions"]))
        lines.append("既出の懸念:\n" + tail(st["concerns"]))
        oq = [q for q in st["questions"] if not q["answered"]]
        lines.append("未解決の問い:\n" + ("\n".join(f"- {q['id']}: {q['text']}" for q in oq[-10:]) or "(なし)"))
        lines.append(
            "## 新しい発言（これを反映する）\n"
            + "\n".join(f"[{_fmt_t(s['t'])}] {s['speaker'] or '?'}: {s['text']}" for s in new_segs)
        )
        return "\n\n".join(lines)

    def _take_pending(self) -> tuple[list[dict], int]:
        segs, total = [], 0
        i = self.board_cursor
        while i < len(self.segments):
            s = self.segments[i]
            if segs and total + len(s["text"]) > self.cfg.board_max_chars:
                break
            segs.append(s)
            total += len(s["text"])
            i += 1
        return segs, i

    async def _call_llm(self, system: str, user: str, schema: dict, max_tokens: int, label: str, llm: LLM | None = None, temperature: float | None = None):
        """LLM呼び出し（直列化・失敗時None）。"""
        llm = llm or self.llm
        async with self._llm_lock:
            self.set_status(busy=True)
            try:
                out = await asyncio.to_thread(llm.chat_json, system, user, schema, max_tokens, temperature)
                self.set_status(llm_detail=f"{label} {llm.last_latency:.1f}s")
                return out if isinstance(out, dict) else None
            except Exception as e:  # noqa: BLE001
                self._llm_ok = None
                self.set_status(llm_detail=f"{label}失敗→ルール: {e}"[:200])
                return None
            finally:
                self.set_status(busy=False)

    async def update_board(self):
        async with self._board_lock:
            while self.board_cursor < len(self.segments):
                new_segs, next_cursor = self._take_pending()
                gen = self._gen
                delta = None
                if await self._llm_ready():
                    delta = await self._call_llm(self._board_system(), self._board_prompt(new_segs), prompts.BOARD_SCHEMA, 1800, "board")
                if gen != self._gen:  # 途中でリセットされた
                    return
                if delta is None:
                    delta = rules.board_delta(new_segs, self.active_topic)
                try:
                    self.apply_board_delta(delta, new_segs)
                except Exception as e:  # noqa: BLE001 - 壊れた出力はルールで代替
                    self.set_status(llm_detail=f"board出力不正→ルール: {e}"[:200])
                    self.apply_board_delta(rules.board_delta(new_segs, self.active_topic), new_segs)
                self.board_cursor = next_cursor
                self.last_board_at = time.time()
                self.push_state(persist_now=True)
                # 1回分を超えて溜まっている時だけ続けて処理（コパイロットを優先）
                if self._pending_chars() < self.cfg.board_max_chars or self._wake_copilot.is_set():
                    break

    def apply_board_delta(self, d: dict, new_segs: list[dict]):
        if not isinstance(d, dict):
            d = {}
        st = self.state
        m = st["meeting"]
        if d.get("theme"):
            m["theme"] = str(d["theme"])[:40]
        if d.get("summary"):
            m["summary"] = str(d["summary"])[:600]
        if d.get("mood"):
            m["mood"] = str(d["mood"])[:10]
        t0 = new_segs[0]["t"] if new_segs else self.elapsed()
        t1 = new_segs[-1].get("end", t0) if new_segs else self.elapsed()
        speakers = sorted({s["speaker"] for s in new_segs if s.get("speaker")})
        for u in _lst(d.get("topic_updates")):
            if not isinstance(u, dict):
                continue
            at = self.active_topic
            pts = [_txt(p)[:80] for p in _lst(u.get("points")) if _txt(p)]
            # 「update」なのに見出しが別の話題に変わっている＝話題転換（大きいモデルほど new を出さず見出しを書き換えがち。
            # 2026-12-03 実機: qwen3:30b-a3b で20分間ずっと島が1つのまま中身が入れ替わった）
            if (
                u.get("action") != "new"
                and at is not None
                and u.get("title")
                and t1 - at["start"] >= 180
                and not _similar(at["title"], str(u["title"]), 0.5)
            ):
                u = {**u, "action": "new"}
            if u.get("action") == "new" or at is None:
                # 直前とほぼ同じ見出しなら新規にしない
                if at is not None and _similar(at["title"], u.get("title", ""), 0.85):
                    u = {**u, "action": "update"}
                else:
                    if at is not None:
                        at["status"] = "closed"
                        at["end"] = t0
                    nt = {
                        "id": self._id("t"),
                        "title": str(u.get("title") or "話題")[:30],
                        "icon": str(u.get("icon") or "💬")[:4],
                        "summary": str(u.get("summary") or "")[:200],
                        "points": pts[:6],
                        "start": t0,
                        "end": t1,
                        "status": "active",
                        "speakers": speakers,
                    }
                    st["topics"].append(nt)
                    if at is not None:
                        st["relations"].append({"from": at["id"], "to": nt["id"], "label": str(u.get("relation_label") or "")[:12]})
                    continue
            at = self.active_topic
            if at is None:
                continue
            if u.get("title"):
                at["title"] = str(u["title"])[:30]
            if u.get("icon"):
                at["icon"] = str(u["icon"])[:4]
            if u.get("summary"):
                at["summary"] = str(u["summary"])[:200]
            if pts:
                merged = list(at["points"])
                for p in pts:
                    if not any(_similar(p, q) for q in merged):
                        merged.append(p)
                at["points"] = merged[-6:] if len(pts) < 6 else pts[:6]
            at["end"] = t1
            at["speakers"] = sorted(set(at["speakers"]) | set(speakers))
        at = self.active_topic
        tid = at["id"] if at else ""

        # 会議前情報の目標・予定が、まだ話に出ていないのに決定・TODOとして書かれるのを防ぐ（2026-12-04 実機:
        # 会議前情報の「概算見積(複数パターン)の提出約束を取り付ける」が開始5分でTODOに入った）
        ctx_lines = [ln for ln in (self.context or "").splitlines() if len(_norm(ln)) >= 4]
        i0 = next((k for k, x in enumerate(self.segments) if new_segs and x is new_segs[0]), len(self.segments))
        said = "".join(x["text"] for x in self.segments[max(0, i0 - 10) : i0] + list(new_segs))

        def from_context_only(text: str) -> bool:
            bi = _bigrams(text)
            if len(bi) < 3 or not ctx_lines:
                return False
            in_ctx = max(len(bi & _bigrams(ln)) / len(bi) for ln in ctx_lines)
            in_said = len(bi & _bigrams(said)) / len(bi)
            return in_ctx >= 0.5 and in_said < 0.5

        def add(kind: str, prefix: str, items, build):
            existing = st[kind]
            for it in _lst(items):
                obj = build(it)
                if not obj or not obj.get("text"):
                    continue
                if kind in ("decisions", "actions") and from_context_only(obj["text"]):
                    continue
                same = next((e for e in existing if _dup(obj["text"], e["text"])), None)
                if same is not None:
                    # 言い換えの重複は足さず、担当・期限が新しく分かったら既存の付箋に補う
                    for k in ("owner", "due"):
                        if obj.get(k) and not same.get(k):
                            same[k] = obj[k]
                    continue
                obj.update({"id": self._id(prefix), "topic_id": tid, "t": round(t1, 1)})
                existing.append(obj)

        add("decisions", "d", d.get("new_decisions"), lambda x: {"text": _txt(x)[:80]})
        add(
            "actions",
            "a",
            d.get("new_actions"),
            lambda x: {"text": str(x.get("text", ""))[:80], "owner": str(x.get("owner", ""))[:20], "due": str(x.get("due", ""))[:20], "done": False}
            if isinstance(x, dict)
            else {"text": str(x)[:80], "owner": "", "due": "", "done": False},
        )
        add(
            "concerns",
            "c",
            d.get("new_concerns"),
            lambda x: {"text": str(x.get("text", ""))[:80], "severity": x.get("severity") if x.get("severity") in ("high", "mid", "low") else "mid"}
            if isinstance(x, dict)
            else {"text": str(x)[:80], "severity": "mid"},
        )
        add(
            "questions",
            "q",
            d.get("new_questions"),
            lambda x: {"text": str(x.get("text", ""))[:80], "asked_by": str(x.get("asked_by", ""))[:20], "answered": False}
            if isinstance(x, dict)
            else {"text": str(x)[:80], "asked_by": "", "answered": False},
        )
        answered = {x for x in _lst(d.get("answered_question_ids")) if isinstance(x, str)}
        for q in st["questions"]:
            if q["id"] in answered:
                q["answered"] = True
        for w in _lst(d.get("keywords")):
            w = _txt(w, "word")[:20]
            if w:
                self.kw[w] += 1
        st["keywords"] = [{"word": w, "count": c} for w, c in self.kw.most_common(30)]
        # 全体要約がまだ無い（ルールベース等）場合は島の見出しから作る。
        # LLMが一度作ったテーマ・要約は、途中でルールに切り替わっても上書きしない。
        if d.get("theme"):
            self._theme_auto = False
        elif self._theme_auto and self.kw:
            top = [w for w, _ in self.kw.most_common(6) if not re.match(r"^\d", w)][:2]
            if top:
                m["theme"] = "・".join(top)
        if not m["theme"] and st["topics"]:
            m["theme"] = st["topics"][0]["title"]
        if d.get("summary"):
            self._summary_auto = False
        elif self._summary_auto and st["topics"]:
            m["summary"] = " → ".join(t["title"] for t in st["topics"][-12:])

    # -------------------------------------------------------- copilot update
    def _copilot_prompt(self, recent: list[dict]) -> str:
        st = self.state
        at = self.active_topic
        parts = []
        if self.context:
            parts.append("## 会議前情報（自分の立場・目的・相手・方針）\n" + self.context[:2500])
        parts.append(f"## 会議の状況\nテーマ: {st['meeting']['theme']}\n全体要約: {st['meeting']['summary']}")
        if at:
            parts.append(f"現在のトピック: {at['title']} — {at['summary']}")
        refs = getattr(self, "_refs", [])
        if refs:
            parts.append("## 手元資料（関連箇所。回答案の根拠に使う。書いていないことは断定しない）\n" + "\n".join(f"- [{r['title']}] {r['text']}" for r in refs))
        if st["decisions"]:
            parts.append("決定済み: " + " / ".join(x["text"] for x in st["decisions"][-6:]))
        oq = [q["text"] for q in st["questions"] if not q["answered"]]
        if oq:
            parts.append("未解決の問い: " + " / ".join(oq[-5:]))
        parts.append(
            "## 直近の会話（最後の発言が最重要）\n"
            + "\n".join(f"[{_fmt_t(s['t'])}] {s['speaker'] or '?'}: {s['text']}" for s in recent)
        )
        # 根拠の無い言い切りを抑える指示は最後に置く（先頭のルールだけでは「4月までに稼働可能です」と言い切った。2026-12-04 実機）
        parts.append(
            "## 注意\n可否・金額・納期・実績は、上の会議前情報・手元資料・会話に根拠があるときだけ言い切る。"
            + ("いまは会議前情報も手元資料も無いので、言い切らない。" if not self.context and not refs else "")
            + "\n×「4月までに稼働可能です」 ○「要件次第ですが、4月に一部だけ動かす段階リリースなら検討できます。確認して来週お返事します」"
        )
        return "\n\n".join(parts)

    async def update_copilot(self):
        async with self._copilot_lock:
            if not self.segments:
                return
            end_t = self.segments[-1]["t"]
            recent = [s for s in self.segments[-40:] if s["t"] >= end_t - self.cfg.copilot_window] or self.segments[-5:]
            cursor = len(self.segments)
            gen = self._gen
            self._refs = []
            if self.kb is not None:
                others = [s for s in recent if s.get("speaker") not in ("自分", "me")] or recent
                self._refs = self.kb.search(" ".join(s["text"] for s in others[-3:]), k=3)
            out = None
            if await self._llm_ready():
                out = await self._call_llm(self._copilot_system(), self._copilot_prompt(recent), prompts.COPILOT_SCHEMA, 900, "copilot", self.copilot_llm)
                if out is not None and _looks_like_template(out):
                    # 説明文を値に写しただけの出力（2026-12-03 実機: qwen3:30b-a3b）。温度を上げて1回だけやり直す
                    out = await self._call_llm(self._copilot_system(), self._copilot_prompt(recent), prompts.COPILOT_SCHEMA, 900, "copilot再試行", self.copilot_llm, 0.7)
                    if out is not None and _looks_like_template(out):
                        out = None
            if gen != self._gen:
                return
            if out is None:
                # 不足情報は「会議で実際に話されたか」で判定（会議前情報は含めない）
                all_text = "\n".join(s["text"] for s in self.segments[-600:])
                out = rules.copilot(recent, all_text, self.context, self.profile["checklist"], self.profile.get("anticipate"))
            cp = self.state["copilot"]
            cp["updated_at"] = time.time()
            cp["focus"] = str(out.get("focus", ""))[:160]
            cp["replies"] = [
                {"text": str(r.get("text", ""))[:200], "intent": str(r.get("intent", ""))[:8]}
                for r in _lst(out.get("replies"))
                if isinstance(r, dict) and r.get("text")
            ][:4]
            cp["ask"] = [_txt(x, "q")[:120] for x in _lst(out.get("ask")) if _txt(x, "q")][:4]
            cp["anticipate"] = [
                {"q": str(a.get("q", ""))[:120], "a": str(a.get("a", ""))[:160]} for a in _lst(out.get("anticipate")) if isinstance(a, dict)
            ][:4]
            cp["risks"] = [_txt(x)[:120] for x in _lst(out.get("risks")) if _txt(x)][:4]
            if (not cp["risks"] or cp["risks"][0].startswith("（ルールベース）")) and self.state["concerns"]:
                cp["risks"] = [c["text"] for c in self.state["concerns"][-3:]]
            cp["missing"] = [_txt(x)[:60] for x in _lst(out.get("missing")) if _txt(x)][:6]
            cp["refs"] = [{"title": r["title"], "text": r["text"]} for r in self._refs]
            self.copilot_cursor = cursor
            self.last_copilot_at = time.time()
            self.push_state()

    async def refresh(self):
        await self.update_board()
        self.copilot_cursor = min(self.copilot_cursor, max(0, len(self.segments) - 1))
        await self.update_copilot()

    # ------------------------------------------------------------- manual pin
    def pin(self, kind: str, text: str):
        text = (text or "").strip()[:120]
        if not text:
            return
        at = self.active_topic
        base = {"text": text, "topic_id": at["id"] if at else "", "t": round(self.elapsed(), 1), "manual": True}
        if kind == "decision":
            self.state["decisions"].append({"id": self._id("d"), **base})
        elif kind == "action":
            self.state["actions"].append({"id": self._id("a"), "owner": "", "due": "", "done": False, **base})
        elif kind == "concern":
            self.state["concerns"].append({"id": self._id("c"), "severity": "mid", **base})
        elif kind == "question":
            self.state["questions"].append({"id": self._id("q"), "asked_by": "", "answered": False, **base})
        else:
            return
        self.push_state()

    # ---------------------------------------------------------------- export
    def export_markdown(self) -> str:
        st = self.snapshot()
        m = st["meeting"]
        out = [f"# {m['title']}：{m['theme']}", "", f"- 日時: {time.strftime('%Y-%m-%d %H:%M', time.localtime(m['started_at']))}", f"- 経過: {_fmt_t(m['elapsed'])}", ""]
        out += ["## 概要", m["summary"] or "(なし)", ""]
        out.append("## 議題ごとの要点")
        for t in st["topics"]:
            out.append(f"### {t['icon']} {t['title']}（{_fmt_t(t['start'])}〜{_fmt_t(t['end'])}）")
            if t["summary"]:
                out.append(t["summary"])
            out += [f"- {p}" for p in t["points"]]
            for kind, label in (("decisions", "★決定"), ("actions", "☐TODO"), ("concerns", "⚠懸念"), ("questions", "？問い")):
                for x in st[kind]:
                    if x.get("topic_id") == t["id"]:
                        extra = ""
                        if kind == "actions":
                            extra = f"（担当: {x.get('owner') or '未定'} / 期限: {x.get('due') or '未定'}）"
                        out.append(f"  - {label}: {x['text']}{extra}")
            out.append("")
        out.append("## 決定事項")
        out += [f"- {x['text']}" for x in st["decisions"]] or ["- (なし)"]
        out += ["", "## TODO"]
        out += [f"- [{'x' if x.get('done') else ' '}] {x['text']}（担当: {x.get('owner') or '未定'} / 期限: {x.get('due') or '未定'}）" for x in st["actions"]] or ["- (なし)"]
        out += ["", "## 懸念・リスク"]
        out += [f"- [{x['severity']}] {x['text']}" for x in st["concerns"]] or ["- (なし)"]
        out += ["", "## 未解決の問い"]
        out += [f"- {x['text']}" for x in st["questions"] if not x["answered"]] or ["- (なし)"]
        out += ["", "## 文字起こし"]
        out += [f"- [{_fmt_t(s['t'])}] {s['speaker'] or '?'}: {s['text']}" for s in self.segments]
        return "\n".join(out) + "\n"

    async def final_minutes(self) -> str:
        """LLMで清書した議事録。ボード状態（要約済み）から作るので会議が長くても入力は一定量。"""
        base = self.export_markdown()
        if not await self._llm_ready():
            return base
        st = self.snapshot()
        compact = {
            "title": st["meeting"]["title"], "theme": st["meeting"]["theme"], "summary": st["meeting"]["summary"],
            "topics": [{"title": t["title"], "time": f"{_fmt_t(t['start'])}-{_fmt_t(t['end'])}", "summary": t["summary"], "points": t["points"]} for t in st["topics"]],
            "decisions": [d["text"] for d in st["decisions"]],
            "actions": [{"text": a["text"], "owner": a.get("owner", ""), "due": a.get("due", "")} for a in st["actions"]],
            "concerns": [c["text"] for c in st["concerns"]],
            "open_questions": [q["text"] for q in st["questions"] if not q["answered"]],
        }
        user = (("## 会議前情報\n" + self.context[:1500] + "\n\n") if self.context else "") + "## 会議ボード\n" + json.dumps(compact, ensure_ascii=False)
        out = await self._call_llm(prompts.FINAL_SYSTEM, user, prompts.FINAL_SCHEMA, 3000, "清書")
        md = str((out or {}).get("markdown", "")).strip()
        if not md:
            return base
        transcript = base[base.find("## 文字起こし"):] if "## 文字起こし" in base else ""
        md = md + "\n\n" + transcript
        try:
            self._ensure_log()
            (self.log_path / "minutes_final.md").write_text(md, encoding="utf-8")
        except OSError:
            pass
        return md

    # --------------------------------------------------------------- persist
    def _ensure_log(self):
        if not self._log_ready:
            self.log_path.mkdir(parents=True, exist_ok=True)
            self._log_ready = True

    def _append_log(self, name: str, obj: dict):
        try:
            self._ensure_log()
            with open(self.log_path / name, "a", encoding="utf-8") as f:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _persist(self):
        try:
            self._ensure_log()
            (self.log_path / "state.json").write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
            (self.log_path / "minutes.md").write_text(self.export_markdown(), encoding="utf-8")
        except OSError:
            pass
