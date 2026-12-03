# Meeting Copilot — 内部仕様（サーバ⇔画面の契約）

完全ローカルで動く「リアルタイム文字起こし → グラレコ風ボード → 回答/質問/懸念のリアルタイム提案」ツール。

## 構成

```
[マイク/PC音声] --(faster-whisper + VAD)--> server/asr.py ─┐
[ブラウザ音声認識(Chrome Web Speech)] --WS ingest-------------┤
[テキスト再生 samples/*.txt (デモ/テスト)] -------------------┤
                                                              v
                                server/engine.py  (状態 MeetingState を保持)
                                   ├─ fast loop:  copilot（直近60〜90秒）  ~10-20秒毎
                                   ├─ slow loop:  board（トピック/決定/TODO/懸念…） ~30-60秒毎
                                   └─ compaction: 古いトピックを要約に圧縮（長時間会議対策）
                                LLM: Ollama (localhost:11434)／LLMなし時は rules.py（ルールベース）
                                                              v
                                server/app.py (FastAPI + WebSocket /ws) ──> web/index.html（グラレコボード）
```

## WebSocket `/ws`

### server → client
- `{"type":"hello","state":<State>,"status":<Status>}` 接続直後
- `{"type":"state","state":<State>}` ボード/コパイロット更新時（全量）
- `{"type":"segment","segment":<Segment>}` 文字起こし1区間確定ごと
- `{"type":"partial","text":"...","speaker":"..."}` 認識途中（任意）
- `{"type":"status","status":<Status>}`

### client → server
- `{"type":"ingest","text":"...","speaker":"相手|自分|..."}` ブラウザ音声認識/手入力の確定文
- `{"type":"control","action":"start_asr"|"stop_asr"|"reset"|"refresh"}`
- `{"type":"context","text":"..."}` 会議前情報（目的・自分の立場・相手・想定論点）
- `{"type":"toggle_action","id":"a1","done":true}` TODOのチェック
- `{"type":"pin","kind":"decision|action|concern|question","text":"..."}` 手動で付箋追加

## HTTP
- `GET /` → web/index.html, `GET /api/state`, `GET /api/export.md`（議事録Markdown）, `GET /api/export.json`

## State

```jsonc
{
  "meeting": {
    "title": "会議タイトル",
    "theme": "中心テーマ（一行・ボード中央に大きく）",
    "summary": "全体要約（3〜5文）",
    "started_at": 1733200000.0,
    "elapsed": 1234.5,          // 秒
    "mood": "前向き|慎重|対立|停滞|..." // 場の空気（任意）
  },
  "topics": [                    // ＝グラレコの「島」。フェーズ数固定ではなく話題転換で動的に増える
    {
      "id": "t1", "title": "短い見出し", "icon": "💰",
      "summary": "1〜2文", "points": ["要点", "..."],
      "start": 0, "end": 300, "status": "active|closed",
      "speakers": ["A", "B"]
    }
  ],
  "decisions":     [{"id":"d1","text":"...","topic_id":"t1","t":120}],
  "actions":       [{"id":"a1","text":"...","owner":"誰","due":"いつ","topic_id":"t1","t":130}],
  "concerns":      [{"id":"c1","text":"...","severity":"high|mid|low","topic_id":"t1","t":140}],
  "questions":     [{"id":"q1","text":"...","asked_by":"誰","answered":false,"topic_id":"t1","t":150}],
  "keywords":      [{"word":"予算","count":5}],
  "relations":     [{"from":"t1","to":"t2","label":"だから"}],
  "copilot": {
    "updated_at": 1733200100.0,
    "focus": "直近の発言の要旨（いま何が問われているか）",
    "replies":   [{"text":"こう答えると良い（そのまま話せる文）","intent":"回答|確認|保留|切り返し"}],
    "ask":       ["こちらから聞くべき質問"],
    "anticipate":[{"q":"次に来そうな質問","a":"答え方のヒント"}],
    "risks":     ["今の流れの懸念・地雷"],
    "missing":   ["まだ決まっていない/聞けていない情報（5W1H・予算・期限・担当・決裁者…）"]
  },
  "transcript": [<Segment>],     // 直近のみ（最大300件）。全量はサーバ保存
  "stats": {"segments": 120, "chars": 15000, "llm_calls": 30}
}
```

Segment: `{"id":"s12","t":123.4,"end":127.0,"speaker":"相手","text":"...","source":"mic|loopback|browser|replay|manual"}`

Status: `{"asr":"off|loading|on|error","asr_detail":"","llm":"ollama:qwen2.5:7b|rules|error","llm_detail":"","busy":false}`

## グラレコボード（web/index.html）表示ルール
- 中央にテーマ（大きな雲/円）、周囲にトピックの島（カード）を時間順に時計回り or グリッド配置、島同士を矢印（relations / 時系列）。
- 各島：アイコン（絵文字）・見出し・手書き風の要点（箇条書き）・発言者。active な島は強調。
- 決定事項＝★スタンプ枠、TODO＝チェックボックス付き付箋（担当/期限）、懸念＝⚠赤枠、未解決の問い＝？吹き出し。
- キーワードは文字サイズで頻度表現。
- 右ペイン「コパイロット」：いま問われていること → 回答案（ワンクリックでコピー）→ 聞くべき質問 → 想定質問と答え方 → 懸念 → 不足情報チェックリスト。
- 下部：ライブ字幕（発言者色分け）、手動入力欄、ブラウザ音声認識ボタン。
- 長時間会議：closed の島は縮小表示、クリックで展開。全体要約を上部帯に。
- エクスポート：Markdown 議事録、PNG/印刷（print CSS）。
