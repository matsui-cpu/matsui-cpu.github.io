"""LLMなしでも動くルールベース解析（フォールバック／LLM待ち時間中の即時表示用）。

LLMと同じ「差分(delta)」形式を返すので engine 側は区別せずに扱える。
"""
from __future__ import annotations

import re
from collections import Counter

QUESTION_RE = re.compile(
    r"(？|\?|ですか|ますか|でしょうか|ませんか|かな[。、]?$|どう(?:です|でしょう|なって|します|考え)|なぜ|何故|いつ(?:まで|頃|から)?|いくら|どれくらい|どのくらい|誰が|どこで|どちら|教えて(?:ください|いただけ))"
)
CONCERN_RE = re.compile(r"(懸念|心配|リスク|難しい|厳しい|問題|課題|不安|危な|足りな|間に合わ|遅れ|オーバー|超え|反対|微妙|ネック|障害|トラブル|気になる)")
DECISION_RE = re.compile(r"(決定|決まり|決めましょう|にしましょう|で行きましょう|でいきましょう|で進めましょう|で進めます|合意|確定|承認|それでいきます|それで行きます|で決まり|でお願いします|方針とします)")
ACTION_RE = re.compile(r"(やります|やっておきます|対応します|確認します|調べます|送ります|共有します|準備します|作成します|手配します|連絡します|までに|宿題|TODO|お願いします|お願いできますか|持ち帰)")
SHIFT_RE = re.compile(r"^(?:えー、?|あの、?|では、?|じゃあ、?)?(次に|次は|続いて|では次|それでは|さて|ところで|話は変わ|別件|もう一点|もう一つ|議題|最後に|続きまして)|(の話|について)(に移り|に入り|をさせて|を伺い|お聞きし|確認させ)")
DUE_RE = re.compile(r"((?:今日|明日|明後日|今週|来週|再来週|今月|来月|月末|週末|週明け|年内|年度内)(?:の?[月火水木金土日]曜日?)?(?:中|まで)?|\d{1,2}月\d{1,2}日(?:まで)?|\d{1,2}/\d{1,2}|[月火水木金土日]曜日?(?:まで)?)")
OWNER_RE = re.compile(r"([一-龥ァ-ヴーA-Za-z]{1,8})(?:さん|様|くん|部長|課長|チーム)(?:が|に|から|の方で)")

STOP = set(
    "こと もの ところ ため よう それ これ あれ どれ ここ そこ 感じ 方 形 話 件 今回 今日 皆さん 私 僕 自分 我々 弊社 御社 はい ええ うん そう 本当 一応 ちょっと 少し あと まあ 結構 全然 大丈夫 ありがとう お願い 確認 対応 部分 意味 場合 以上 以下 必要 可能 状況 状態 関係 予定 時間 ちなみに 基本 実際 なるほど 本日 一時間 最後 次回 次 前回 よろしく 失礼 お時間 ご確認 お伺い いただき 御座 現在 一つ 二つ 皆様 様 当社 そちら こちら 内容 イメージ 検討 理解 認識 お話 説明 ポイント 辺り 程度 先週 来週 今週 明日 昨日 先方 先日 今後 以前 最近 全体 一旦 一度 方向 方式 具体 個人 二割 ミーティング 定例 来週水曜 お疲れ".split()
)
WORD_RE = re.compile(r"[一-龥々]{2,8}|[ァ-ヴー]{3,12}|[A-Za-z][A-Za-z0-9\-\.]{1,15}|\d+(?:\.\d+)?(?:万|億|千|円|%|％|人|件|社|ヶ月|か月|日|週間|年)")

ICON_HINTS = [
    ("💰", "予算 費用 金額 価格 見積 コスト 円 万 億 単価 値段"),
    ("📅", "スケジュール 期限 納期 日程 リリース 締切 来週 来月 月末 期間"),
    ("👥", "体制 人員 担当 チーム メンバー 採用 役割 組織"),
    ("⚙️", "システム 技術 開発 実装 API サーバ 仕様 設計 機能 データ"),
    ("📈", "売上 数字 目標 KPI 成果 実績 利益 伸び"),
    ("⚠️", "課題 問題 リスク 懸念 トラブル 障害"),
    ("🤝", "契約 合意 提携 発注 導入 承認"),
    ("📦", "製品 商品 サービス プラン オプション"),
    ("🎯", "目的 ゴール 狙い 方針 戦略"),
    ("💡", "アイデア 提案 案 改善 工夫"),
    ("📣", "広告 マーケ 集客 宣伝 キャンペーン 営業"),
]

MISSING_CHECKS = [
    ("予算・金額", r"(予算|円|万|億|費用|金額|価格|コスト|見積)"),
    ("期限・スケジュール", r"(いつ|期限|納期|まで|日程|スケジュール|月|週|リリース)"),
    ("担当者・体制", r"(担当|さん|チーム|体制|誰)"),
    ("決裁者・承認フロー", r"(決裁|承認|上長|稟議|部長|社長|役員)"),
    ("目的・ゴール・成功基準", r"(目的|ゴール|目標|KPI|成功|狙い|基準)"),
    ("前提条件・制約", r"(前提|条件|制約|範囲|スコープ)"),
    ("次のアクション", r"(次回|次のステップ|宿題|TODO|までに|進め)"),
]


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?\?])\s*|\n+", text)
    return [p.strip() for p in parts if p and p.strip()]


def keywords(texts: list[str], top: int = 6) -> list[str]:
    c: Counter[str] = Counter()
    for t in texts:
        for w in WORD_RE.findall(t):
            if w in STOP or len(w) < 2:
                continue
            c[w] += 1
    return [w for w, _ in c.most_common(top)]


def pick_icon(text: str) -> str:
    best, score = "💬", 0
    for icon, words in ICON_HINTS:
        s = sum(text.count(w) for w in words.split())
        if s > score:
            best, score = icon, s
    return best


def _short(s: str, n: int = 40) -> str:
    s = s.strip().rstrip("。")
    return s if len(s) <= n else s[: n - 1] + "…"


QUESTION_END_RE = re.compile(r"(か[？?]?|[？?]|ですかね|でしょうか|ませんか|ますか|ですか|かね|教えてください|教えていただけますか|いかがですか|いかがでしょう)[。]?$")


def is_question(sent: str) -> bool:
    return bool(QUESTION_END_RE.search(sent.strip())) and len(sent) >= 6


def _kwset(text: str) -> set[str]:
    return {w for w in WORD_RE.findall(text) if w not in STOP and len(w) >= 2}


def _title(sents: list[str]) -> str:
    kws = keywords(sents, 6)
    # 数値は見出しに向かないので後回し
    kws = [k for k in kws if not re.match(r"^\d", k)] + [k for k in kws if re.match(r"^\d", k)]
    return "・".join(kws[:2]) if kws else _short(sents[0], 16)


SRC_PREFIX = re.compile(r"^\[#[^\]]{1,40}\]\s*")


def _strip_src(segs: list[dict]) -> list[dict]:
    """Slack等の「[#チャンネル] 」接頭辞を解析対象から外す。"""
    return [{**s, "text": SRC_PREFIX.sub("", s.get("text", ""))} for s in segs]


def board_delta(new_segments: list[dict], active_topic: dict | None) -> dict:
    """新しい発言からボードの差分を作る（ルールベース）。

    話題の区切り: (1) 転換語（次に/続いて/別件…）で始まる文、または
                  (2) 直近の語彙が現トピックの語彙とほとんど重ならなくなった時（TextTiling風）。
    """
    new_segments = _strip_src(new_segments)
    sentences: list[tuple[str, str, float]] = []
    for s in new_segments:
        for sent in split_sentences(s["text"]):
            sentences.append((s.get("speaker", ""), sent, float(s.get("t", 0))))

    topics: list[dict] = []  # {"new":bool, "sents":[...], "kw":Counter, "start":t}
    if active_topic is not None:
        base = Counter()
        for x in [active_topic.get("title", "")] + list(active_topic.get("points", [])):
            base.update(_kwset(x))
        cur = {"new": False, "sents": [], "kw": base, "start": float(active_topic.get("start", 0)), "n_prev": len(active_topic.get("points", []))}
    else:
        cur = {"new": True, "sents": [], "kw": Counter(), "start": sentences[0][2] if sentences else 0, "n_prev": 0}
    topics.append(cur)
    window: list[set[str]] = []
    for spk, sent, t in sentences:
        body_len = len(cur["sents"]) + cur["n_prev"] * 2
        shift_marker = bool(SHIFT_RE.search(sent))
        ks = _kwset(sent)
        window = (window + [ks])[-6:]
        drift = False
        if body_len >= 10 and t - cur["start"] >= 240 and len(window) >= 6:
            wk = set().union(*window)
            top = {w for w, _ in cur["kw"].most_common(15)}
            if wk and len(wk & top) / max(1, len(wk)) < 0.12:
                drift = True
        if (shift_marker and body_len >= 3) or drift:
            cur = {"new": True, "sents": [], "kw": Counter(), "start": t, "n_prev": 0}
            topics.append(cur)
            if drift:  # 直近の文を新トピック側に寄せる
                prev = topics[-2]
                moved = prev["sents"][-3:]
                prev["sents"] = prev["sents"][:-3]
                cur["sents"].extend(moved)
                for m in moved:
                    cur["kw"].update(_kwset(m))
        cur["sents"].append(sent)
        cur["kw"].update(ks)

    updates: list[dict] = []
    for i, tp in enumerate(topics):
        if not tp["sents"]:
            continue
        sents = tp["sents"]
        content = [x for x in sents if len(x) >= 10 and not re.match(r"^(はい|ええ|そうですね|なるほど|ありがとう)", x)]
        if tp["new"] or active_topic is None:
            title = _title(sents)
            prev_points: list[str] = []
        else:
            title = active_topic.get("title") or _title(sents)
            prev_points = list(active_topic.get("points", []))
        # 要点: 数字・決定・懸念・要望を含む文を優先
        scored = sorted(
            content,
            key=lambda x: -(2 * bool(re.search(r"\d", x)) + 2 * bool(DECISION_RE.search(x)) + bool(CONCERN_RE.search(x)) + bool(re.search(r"(したい|欲しい|必要|課題)", x))),
        )
        pts = prev_points + [_short(x) for x in scored[:4]]
        updates.append(
            {
                "action": "new" if (tp["new"] or active_topic is None) else "update",
                "title": title,
                "icon": pick_icon("".join(sents)),
                "summary": _short(scored[0] if scored else sents[0], 60),
                "points": pts[-6:],
                "relation_label": "次に" if (tp["new"] and (i > 0 or active_topic is not None)) else "",
            }
        )

    decisions, actions, concerns, questions = [], [], [], []
    for spk, sent, _t in sentences:
        if DECISION_RE.search(sent) and not is_question(sent):
            decisions.append(_short(sent))
        elif ACTION_RE.search(sent) and not is_question(sent) and re.search(r"(ます|ください|までに|宿題|TODO)", sent):
            due = DUE_RE.search(sent)
            owner = OWNER_RE.search(sent)
            actions.append({"text": _short(sent), "owner": owner.group(1) if owner else (spk or ""), "due": due.group(1) if due else ""})
        if CONCERN_RE.search(sent) and len(sent) >= 8:
            concerns.append({"text": _short(sent), "severity": "high" if re.search(r"(間に合わ|無理|できない|致命|大きな問題|厳しい)", sent) else "mid"})
        if is_question(sent) and spk not in ("自分", "me") and len(sent) >= 12 and not re.search(r"(よろしいですか|大丈夫ですか|いかがですか)[？?]?$", sent):
            questions.append({"text": _short(sent), "asked_by": spk})

    return {
        "topic_updates": updates,
        "new_decisions": decisions,
        "new_actions": actions,
        "new_concerns": concerns[-4:],
        "new_questions": questions,
        "answered_question_ids": [],
        "keywords": keywords([s["text"] for s in new_segments]),
    }


def copilot(recent: list[dict], all_text: str, context: str = "", checklist: list | None = None, anticipate_tpl: list | None = None) -> dict:
    """直近発言から回答案・質問・懸念・不足情報をテンプレートで生成。"""
    recent = _strip_src(recent)
    others = [s for s in recent if s.get("speaker") not in ("自分", "me")]
    last_q = ""
    for s in reversed(others or recent):
        for sent in reversed(split_sentences(s["text"])):
            if is_question(sent):
                last_q = sent
                break
        if last_q:
            break
    last = (others or recent)[-1]["text"] if (others or recent) else ""
    focus = f"質問: {_short(last_q, 60)}" if last_q else (f"直近の話題: {_short(last, 60)}" if last else "発言待ち")
    kw = keywords([s["text"] for s in recent], 3)
    k = kw[0] if kw else "その点"
    replies = []
    if last_q:
        replies = [
            {"text": f"結論から申し上げると、{k}については〇〇です。理由は△△で、具体的には□□です。", "intent": "回答"},
            {"text": f"確認させてください。「{_short(last_q, 30)}」は、〇〇という理解で合っていますか？", "intent": "確認"},
            {"text": f"{k}は正確にお答えしたいので、一度持ち帰り◯日までにご回答します。", "intent": "保留"},
        ]
    else:
        replies = [
            {"text": f"ここまでを整理すると、{('・'.join(kw) if kw else '論点')}が論点という認識で合っていますか？", "intent": "確認"},
            {"text": f"{k}について、こちらからは〇〇をご提案できます。", "intent": "提案"},
        ]
    concerns = [_short(s["text"]) for s in recent if CONCERN_RE.search(s["text"])][-3:]
    missing = [name for name, pat in (checklist or MISSING_CHECKS) if not re.search(pat, all_text)][:6]
    ask = []
    if any(m.startswith("予算") for m in missing):
        ask.append("ご予算感（上限・確保状況）はどのくらいでしょうか？")
    if any(m.startswith(("期限", "導入時期")) for m in missing):
        ask.append("いつまでに実現・判断が必要でしょうか？")
    if any(m.startswith("決裁") for m in missing):
        ask.append("最終的なご判断はどなたが、どのような流れでされますか？")
    if any(m.startswith("目的") for m in missing):
        ask.append("今回の取り組みで、何が達成できれば成功と言えますか？")
    if not ask:
        ask.append(f"{k}について、もう少し具体的に伺えますか？")
    anticipate = [{"q": q.format(k=k), "a": a} for q, a in (anticipate_tpl or [
        ("{k}の費用・工数はどのくらいかかりますか？", "幅を持たせた概算＋前提条件を添えて回答"),
        ("他社・他案と比べて何が違いますか？", "相手の課題に直結する差別化ポイントを1つに絞る"),
    ])]
    return {
        "focus": focus,
        "replies": replies,
        "ask": ask[:3],
        "anticipate": anticipate,
        "risks": concerns or ["（ルールベース）懸念ワードは未検出"],
        "missing": missing,
    }
