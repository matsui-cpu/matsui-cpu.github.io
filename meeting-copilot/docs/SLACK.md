# Slack をまとめ続ける（Claude等の使用量ゼロ）

会議と同じ仕組みで、Slack の指定チャンネルを **PC から直接** 定期取得し、ローカルLLM（Ollama）で
グラレコボード（話題・決定・TODO・懸念・未解決の問い）とコパイロット（自分宛の依頼への返信案・未対応事項）を更新し続けます。

```
Slack Web API ──(45秒毎にポーリング・新着とスレッド返信だけ)──> engine（会議と同じ差分更新）──> グラレコ画面
                トークンはPC内(.slack_token)                     LLM = Ollama / なければルールベース
```

## 1. Slack アプリとトークンを用意（初回のみ・5分）
1. https://api.slack.com/apps → **Create New App** → *From scratch* → 名前（例: `my-digest`）とワークスペースを選ぶ
2. **OAuth & Permissions** → *User Token Scopes* に追加（自分が見えるチャンネルをそのまま読む場合）
   - `channels:history` `channels:read`（公開チャンネル）
   - `groups:history` `groups:read`（参加している非公開チャンネル）
   - `users:read`（名前表示）
   - 任意: `im:history` `mpim:history`（DM・グループDM）
3. **Install to Workspace** → 表示された `xoxp-...`（User OAuth Token）をコピー
4. `meeting-copilot/.slack_token` というファイルに貼り付けて保存（`.gitignore` 済み。**絶対にコミット/共有しない**）
   - または環境変数 `SLACK_TOKEN`

> ワークスペースによってはアプリのインストールに **管理者の承認** が必要です。
> ボットトークン（`xoxb-`、Bot Token Scopes に同じ権限）でも動きますが、その場合はボットを招待したチャンネルしか読めません。
> 書き込み権限は不要です（このツールは読むだけ。返信案はコピーして自分で投稿）。

## 2. 使い方

### ずっと監視してまとめ続ける
```
python run.py --slack general,proj-x,営業チーム      （Windows: slack.bat general,proj-x）
```
- 起動時に過去24時間分（`--slack-since 48` で変更）を読み込み、その後 45秒毎（`--slack-poll 30`）に新着だけ取得
- `--mode chat` が自動で適用：**自分宛のメンション・依頼・質問を最優先**に「いま対応すべきこと」と返信案を表示
- 手元資料と組み合わせ：`--kb my_kb`（FAQ・仕様書を根拠に返信案）
- 会議と別に動かすならポートを変える：`--port 8770`

### 1日1回のダイジェスト（会議後と同じ一括処理）
```
python slack_export.py general,proj-x --hours 24 --out slack_today.jsonl
python offline.py slack_today.jsonl --mode chat --final --llm-model qwen3:14b
```
→ `out/日時/graphic-recording.html`（グラレコ1枚）、`minutes_final.md`（清書ダイジェスト）

Windows のタスクスケジューラで毎朝実行する例（`slack_digest.bat`）：
```
cd /d "C:\path\to\meeting-copilot"
call .venv\Scripts\activate.bat
python slack_export.py general,proj-x --hours 24 --out slack_today.jsonl
python offline.py slack_today.jsonl --mode chat --final
```

## 3. 仕組みと制限
- 取得：`conversations.history`（新着）＋ `conversations.replies`（直近に動きのあるスレッドは毎回、古いスレッドは5回に1回、1回最大20スレッド）
- レート制限（429）は自動で待機・再試行。チャンネル数×スレッド数が多い場合は `--slack-poll` を長めに
- 表示：`[#チャンネル (スレッド)] 本文`、話者は表示名（自分の投稿は「自分」）
- メンション `<@U..>` は名前に、リンクは「表示名(URL)」に変換
- 未対応：リアクション、編集・削除の反映、Huddle、Canvas、添付ファイルの中身（ファイル名のみ）

## 4. 他のツールにも広げるには
同じ形（発言者＋本文＋時刻を engine に流す）にすれば何でも取り込めます。
- Teams/Google Chat：各APIで同様のポーリングを `server/slack_source.py` を参考に作成
- メール：IMAP で受信 → 件名＋本文を流す
- 既存ログ：`[HH:MM] 名前: 本文` 形式や JSONL を `offline.py` にそのまま渡せる
