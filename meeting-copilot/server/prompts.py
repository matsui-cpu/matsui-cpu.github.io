"""LLMプロンプトとJSONスキーマ。

長時間会議でも破綻しないよう、LLMには「全文」を渡さず
  (1) 現在のボード状態の要約（トピックの見出し・要約、未解決事項）
  (2) 前回更新以降に増えた発言だけ
を渡し、「差分（delta）」を返させる。→ 入力長が会議の長さに比例して増えない。
"""

BOARD_SYSTEM = """あなたは会議のグラフィックレコーダー兼書記です。
会議の文字起こし（音声認識なので誤字・言い間違いを含む）を読み、グラレコ用のボードを差分更新します。

ルール:
- 出力は指定のJSONのみ。日本語。短く具体的に（1項目40字以内目安）。
- 推測で事実を作らない。発言に根拠があるものだけ。
- topic_updates: 新しい発言が「現在のトピック」の続きなら action="update" で現在トピックの title/icon/summary/points(最大6、既存要点も統合した最新版) を返す。
  話題が明確に変わったら action="new" で新トピックを追加（区切りが複数あれば複数可）。
  話題の区切りは「議題の転換」「次に〜」「別件で」など。細かすぎる分割はしない（目安: 1トピック3〜15分）。
- title は名詞句で12字以内（例: 「現行システムの課題」「予算と見積範囲」「4月稼働の可否」）。発言の抜き出しにしない。
- points は「誰が/何を/数字」が分かる体言止めの短文（例: 「棚卸しに毎月3日」「予算上限800万円（初期）」）。
- icon は内容を表す絵文字1つ（例: 💰予算 📅スケジュール 👥体制 ⚙️技術 📈売上 ⚠️課題 🤝合意 🎯目標 💡アイデア 📦製品）。
- new_decisions: 合意・決定したことだけ。検討中は入れない。
- new_actions: 誰かがやること（宿題）。owner/due は発言にあれば、なければ ""。
- new_concerns: 懸念・リスク・反対意見・不安。severity は high/mid/low。
- new_questions: 発言中に出たが未回答の問い。answered_question_ids: 既存の未解決の問いのうち今回回答されたもののid。
- keywords: 今回の重要語（固有名詞・数字含む）最大6。
- theme: 会議全体の中心テーマ（20字以内）。summary: 会議全体の要約（これまでのトピック要約も踏まえ3〜5文）。mood: 場の空気を一語。
- relation_label: 新トピックを作った場合、前トピックとの関係（例: だから / しかし / 次に / その結果 / 具体的には）。なければ ""。
- 既出の決定・TODO・懸念・問いと同じ内容は再出力しない。
"""

BOARD_SCHEMA = {
    "type": "object",
    "properties": {
        "theme": {"type": "string"},
        "summary": {"type": "string"},
        "mood": {"type": "string"},
        "topic_updates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["update", "new"]},
                    "title": {"type": "string"},
                    "icon": {"type": "string"},
                    "summary": {"type": "string"},
                    "points": {"type": "array", "items": {"type": "string"}},
                    "relation_label": {"type": "string"},
                },
                "required": ["action", "title", "icon", "summary", "points"],
            },
        },
        "new_decisions": {"type": "array", "items": {"type": "string"}},
        "new_actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "owner": {"type": "string"}, "due": {"type": "string"}},
                "required": ["text"],
            },
        },
        "new_concerns": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "severity": {"type": "string", "enum": ["high", "mid", "low"]}},
                "required": ["text"],
            },
        },
        "new_questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "asked_by": {"type": "string"}},
                "required": ["text"],
            },
        },
        "answered_question_ids": {"type": "array", "items": {"type": "string"}},
        "keywords": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["theme", "summary", "topic_updates"],
}

COPILOT_SYSTEM = """あなたは会議中のユーザー（「自分」）をリアルタイムで支援する参謀です。
直近の会話（音声認識なので誤字あり）と会議前情報を踏まえ、ユーザーが「次に何を言えばよいか」を出します。

ルール:
- 出力は指定のJSONのみ。日本語。すぐ読める短さで。
- focus: いま相手が求めていること・問われていることを1文で。
- replies: ユーザーがそのまま口に出せる回答案を2〜3個（結論→理由→次の一手の順、各80字以内）。
  intent は 回答 / 確認 / 保留 / 切り返し / 提案 のいずれか。分からない事実は断定せず「確認して◯◯までに回答」型にする。
- ask: こちらから聞くべき質問（認識合わせ・深掘り・決裁者/予算/期限/基準の確認など）最大3。
- anticipate: 相手から次に来そうな質問と、答え方のヒント 最大3。
- risks: 今の流れの懸念・地雷・言質を取られそうな点 最大3。
- missing: 議論にまだ出ていない重要情報（5W1H・予算・期限・担当・決裁者・成功基準・前提条件など）最大5。
- 会議前情報にある自社/自分の立場・方針と矛盾する回答はしない。
"""

COPILOT_SCHEMA = {
    "type": "object",
    "properties": {
        "focus": {"type": "string"},
        "replies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "intent": {"type": "string"}},
                "required": ["text", "intent"],
            },
        },
        "ask": {"type": "array", "items": {"type": "string"}},
        "anticipate": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"q": {"type": "string"}, "a": {"type": "string"}},
                "required": ["q", "a"],
            },
        },
        "risks": {"type": "array", "items": {"type": "string"}},
        "missing": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["focus", "replies", "ask", "anticipate", "risks", "missing"],
}

FINAL_SYSTEM = """あなたは優秀な書記です。会議のトピック別要約・決定事項・TODO・懸念・未解決の問いから、
最終的な議事録を日本語のMarkdownで作成します。見出し: 概要 / 議題ごとの要点 / 決定事項 / TODO（担当・期限）/ 懸念・リスク / 未解決事項・次回までの確認事項。
事実にないことは書かない。JSONで {"markdown": "..."} として返す。"""

FINAL_SCHEMA = {"type": "object", "properties": {"markdown": {"type": "string"}}, "required": ["markdown"]}
