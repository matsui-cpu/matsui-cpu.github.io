# Meeting Copilot（完全ローカル会議フォロー）

会議の音声を **PC内だけで** リアルタイム文字起こしして、
- **グラレコ風ボード**（中央テーマ／話題の島／矢印／★決定・TODO付箋・⚠懸念・？問い／キーワード）
- **コパイロット**（いま問われていること → そのまま話せる回答案 → こちらから聞くべき質問 → 次に来そうな質問と答え方 → 懸念 → 不足情報チェック）
- **議事録Markdown**

を自動で作り続けるツールです。Claude 等のクラウドAIは使いません（使用量ゼロ）。

![board](docs/screenshot-board.png)

## しくみ

```
マイク(=自分) ─┐                     ┌─ ボード更新 (30秒毎, 差分だけLLMへ)  → グラレコ
PC再生音(=相手)┼─ faster-whisper ──→ ├─ コパイロット (15秒毎 / 相手の質問で即時) → 回答案
Chrome音声認識 ┘   (kotoba-whisper)   └─ 議事録・ログ保存 (logs/日時/)
                                      LLM = Ollama(qwen3:8b) ／ 無ければルールベースで動作
```

- **長時間会議でも崩れない**：毎回全文をAIに渡すのではなく「現在のボード（要約済み）＋新しい発言だけ」を渡して差分更新。
  話題は「12フェーズ固定」ではなく **話題が変わったら島が増える** 方式。古い島は自動で折りたたみ、全体要約は島の要約から作り直す（階層要約）。
- **話者の区別**：マイク＝自分、PCの再生音（Zoom/Teams/Meetの相手の声）＝相手 として別々に録るので、話者分離AIなしで「誰が言ったか」が分かる。

> **Slack もまとめ続けられます**：`python run.py --slack general,proj-x` → [docs/SLACK.md](docs/SLACK.md)（トークンを置くだけ・Claude使用量ゼロ）

> 使い方の詳細・ユースケース別のコツ・会議前情報テンプレート・トラブルシュートは **[docs/GUIDE.md](docs/GUIDE.md)**、技術調査は [docs/RESEARCH.md](docs/RESEARCH.md)。

## セットアップ（初回のみ）

### 1. Python 3.10〜3.14（3.12 推奨）をインストール
（3.15 は音声認識ライブラリ ctranslate2 が未対応で入りません。2026-12 時点）
https://www.python.org/ （Windowsは「Add python.exe to PATH」にチェック）

### 2. Ollama（ローカルLLM）をインストールしてモデルを取得
https://ollama.com/download
```
ollama pull qwen3:8b
```
| PCのメモリ | おすすめモデル |
|---|---|
| メモリ16GB / GPU 8GB | `qwen3:8b`（標準）、軽くしたいなら `qwen3:4b` / `gemma3:4b` |
| GPU 12〜16GB | `qwen3:14b` / `gemma3:12b` |
| GPU 24GB以上 / Mac 32GB以上 | `qwen3:30b-a3b`（速くて賢い。Apple M5・32GB の実測でボード更新 約9秒・回答案 約13秒、qwen3:8b の約2倍速） |

`--llm-model` を省略すると（auto）、メモリ30GB以上で `qwen3:30b-a3b` が取得済みならそれを、そうでなければ `qwen3:8b` を自動で使います。

### 3. このツールを入れる
```
git clone -b claude/meeting-transcription-graphic-recording-zepb35 https://github.com/matsui-cpu/matsui-cpu.github.io.git
cd matsui-cpu.github.io/meeting-copilot
```
- **Windows**：`setup.bat` をダブルクリック → 以後は `start.bat`
- **Mac/Linux**：`./setup.sh` → 以後は `./start.sh`

（手動の場合）
```
python -m venv .venv
.venv\Scripts\activate        # Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt -r requirements-asr.txt
```
インストール後 `python doctor.py` で環境チェック（Ollama接続・LLMの応答速度・音声デバイス・GPU）。
初回起動時に音声認識モデル（kotoba-whisper、約1.5GB）が自動ダウンロードされます。
Apple Silicon の Mac は `./setup.sh` が mlx-whisper も入れ、起動時に自動で `whisper-large-v3-turbo`（GPU）を使います（実測: 1発話の認識 約0.8秒。CPU版 kotoba は約5秒）。

### 4. 相手の声（PCの再生音）を録れるようにする
- **Windows**：設定不要（WASAPIループバックで既定スピーカーの音を録音）
- **Mac**：[BlackHole 2ch](https://existential.audio/blackhole/) を入れ（インストールに管理者パスワードが要ります）、「Audio MIDI設定」で *複数出力装置*（スピーカー＋BlackHole）を作って出力先に。BlackHole が入っていれば起動時に自動で使います（名前で指定するなら `--loopback "BlackHole"`）
- **Mac のマイク許可**：初回はターミナル（または VS Code など起動元のアプリ）にマイクの許可が要ります。許可が無いと音声が全部0（無音）になり、画面に「音声がずっと無音（0）です」と出ます → システム設定 > プライバシーとセキュリティ > マイク でオンにして、そのアプリを再起動
- デバイス確認：`python run.py --list-devices`／録れているかは `python doctor.py`（マイクを1秒録音して確認）

## 使い方

```
python run.py --title "A社 要件ヒアリング" --context my_context.md
```
ブラウザで http://127.0.0.1:8765/ が開きます。

| やりたいこと | コマンド |
|---|---|
| 会議タイプを指定（コパイロットの着眼点と不足情報チェックが変わる） | `--mode sales`（営業/BANT）`internal`（定例）`1on1` `interview`（STAR）`brainstorm` `support`（クレーム）`decision`（DACI） |
| GPUなしPCで文字起こし（Windows 11） | `--asr livecaptions`（OS標準ライブキャプションを取込、`pip install uiautomation`） |
| **手元資料を根拠に回答案を出す** | `--kb ./my_kb`（製品資料・FAQ・価格表・過去議事録の .md/.txt を入れたフォルダ。例: `samples/kb/`） |
| 回答案だけ速いモデルで | `--copilot-model qwen3:4b`（ボードは `--llm-model` の大きいモデル）。※Mac（ユニファイドメモリ）では2つのモデルの入れ替えで両方遅くなったので非推奨（実測: 回答案 15→24秒） |
| まず動きを見る（録音なしデモ） | `python run.py --replay samples/sales_meeting.txt --speed 20 --context samples/context_sample.md` |
| LLMなしで試す | `python run.py --llm none` |
| 文字起こしはChromeに任せる（GPU無しPC向け） | `python run.py --no-asr` → 画面の「ブラウザ音声認識」 |
| Apple Silicon Mac で高速に | `pip install mlx-whisper`（setup.sh で自動）→ 起動時に自動で `mlx-community/whisper-large-v3-turbo` を使用 |
| 精度より速度（CPUのみ） | `--asr-model small` または `--asr-model large-v3-turbo --compute-type int8` |
| 固有名詞を認識させたい | `--hotwords "株式会社〇〇 SAP kintone 稟議"` |
| LM Studio / llama.cpp を使う | `--llm openai --llm-url http://localhost:1234 --llm-model <モデル名>` |
| 会議後にテキストから一括整理＋清書 | `python offline.py logs/日時/transcript.jsonl --llm-model qwen3:14b --final` |
| 自分の声を録らない | `--mic none` ／ 相手の声を録らない `--loopback none` |

### 手元資料（`--kb`）
相手の質問に関係する記述を手元の資料から自動で探し、回答案の根拠としてLLMに渡します（画面の「📚 手元資料から」にも表示）。
価格表・FAQ・導入事例・過去の議事録（`logs/*/minutes.md` をコピー）などを `.md`/`.txt` で1フォルダに。見出し（`## `）ごとに区切って検索されます。
社外秘資料も PC 内で完結しますが、公開リポジトリには置かないでください（`my_kb/` は `.gitignore` 済み）。

### 会議前情報（`--context`、`my_context.md` を置けば start で自動読込、または画面の「会議前情報」ボタン）
コパイロットの回答案の質がここで大きく変わります。`samples/context_sample.md` を参考に、
**会議の目的・ゴール／自分の立場・自社の強み・価格帯・実績／相手の情報／想定論点／言ってはいけないこと・譲れない条件** を書いてください。
（`context*.md` は `.gitignore` 済み。公開リポジトリに上げないこと）

### 画面
- 上部：経過時間・場の空気・全体要約、中央テーマ、キーワード（大きいほど頻出）
- 話題の流れ：話題の島が時系列で並び矢印でつながる。「いまココ！」が現在の話題、終わった島はクリックで展開
- 各島に★決定・TODO・⚠懸念・？問いの数。下段に決定スタンプ／TODO付箋（チェック可）／懸念／未解決の問い。各欄の＋で手動追加
- 右：コパイロット（回答案はクリックでコピー）
- 下：ライブ字幕、手入力欄、ブラウザ音声認識
- 「議事録DL」で Markdown、「✨清書議事録」でローカルLLMが整えた議事録、「📸グラレコ保存」でボードを1枚のHTMLに（サーバ不要で開けるので共有に便利）、「印刷」でボードを PDF 化。ログは `logs/日時/`（transcript.jsonl, state.json, minutes.md）に自動保存

## 精度・速度のチューニング
- 文字起こしが遅い：`--asr-model large-v3-turbo` か `small`、GPUがあれば自動でCUDA使用
- ボード更新が遅い/重い：`--board-interval 60`、モデルを小さく（`qwen3:4b`）
- 回答案をもっと速く：`--copilot-interval 8`（相手の質問を検出した時は自動で即更新）
- 話題が細かく分かれすぎる/まとまりすぎる：`server/prompts.py` の BOARD_SYSTEM の「目安: 1トピック3〜15分」を調整

## ファイル構成
```
run.py              起動（ライブ）
doctor.py           動作環境チェック
offline.py          会議後の一括処理
server/engine.py    状態管理・差分更新・階層要約・ループ
server/prompts.py   LLMプロンプトとJSONスキーマ（ここを編集すれば出力の型を変えられる）
server/rules.py     LLMなし時のルールベース解析
server/asr.py       録音（マイク/ループバック）+ VAD + faster-whisper
server/livecaptions.py  Windows 11 ライブキャプション取込
server/profiles.py  会議タイプ別の着眼点・チェックリスト
server/kb.py        手元資料のローカル検索（BM25・追加ライブラリ不要）
server/slack_source.py  Slack の新着・スレッド返信の定期取得
slack_export.py     Slack を一括取得して JSONL に（日次ダイジェスト用）
server/llm.py       Ollama / OpenAI互換クライアント
web/index.html      グラレコボード画面（単一HTML・オフライン可）
docs/               SPEC(内部仕様)・GUIDE(使い方)・SLACK・RESEARCH(調査)・PROGRESS(進捗)
samples/            デモ用の会議テキストと会議前情報の例
```

## プライバシー
音声・文字起こし・要約はすべてPC内（`logs/`）に保存され、外部送信しません。
例外：「ブラウザ音声認識」ボタンは Chrome の仕様で音声が Google に送られます（PC内認識を使う場合は使わないでください）。
