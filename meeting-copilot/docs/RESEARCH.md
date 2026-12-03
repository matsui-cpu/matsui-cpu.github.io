# 調査メモ：完全ローカルなリアルタイム会議アシスタント（2026-12 時点）

## 1. 日本語ASR
| 名前 | 要点 |
|---|---|
| faster-whisper (SYSTRAN, MIT) | CTranslate2。CPU int8 / GPU float16。日本語は `kotoba-tech/kotoba-whisper-v2.0-faster` が直接使える |
| whisper.cpp (MIT) | Apple Silicon (Metal/CoreML) 最速。`kotoba-tech/kotoba-whisper-v2.0-ggml`。`whisper-stream` でマイク逐次認識 |
| kotoba-whisper v2.x | large-v3 蒸留。公称 6.3倍速。日本語の精度/速度バランス最良 |
| ReazonSpeech k2 v2 (Apache-2.0) | Zipformer 159M、sherpa-onnx で CPU でも超高速。非ストリーミング→VADで区切って擬似ストリーミング |
| NVIDIA Parakeet TDT-CTC 0.6B ja (CC-BY-4.0) | 句読点付き出力。NVIDIA GPU なら有力 |
| WhisperLiveKit / WhisperLive / RealtimeSTT | 既製のリアルタイム文字起こしサーバ。RealtimeSTT が Python で最速に組める |
| silero-vad (MIT) | 必須。無音500〜800msで区切ってASRへ |
| Windows 11 ライブキャプション | OS標準（日本語対応・ローカル）。LiveCaptions-Translator のように UI Automation でテキスト取得可 |

**推奨**: NVIDIA GPU → faster-whisper + kotoba-whisper-v2.0 (float16) / Mac → whisper.cpp + kotoba ggml / CPUのみ → sherpa-onnx + reazonspeech-k2-v2。

## 2. 音声取得（自分＋相手）
- Windows: PyAudioWPatch（WASAPI loopback）または SoundCard (`include_loopback=True`)
- macOS: BlackHole（複数出力装置）/ 14.2+ は Core Audio Process Tap（`catap`, `audiotee` 等、ドライバ不要）
- **マイク=自分、ループバック=相手** と別ストリームにすると簡易話者分離になる（本ツールで採用）

## 3. ローカルLLM
- Qwen3 (8B/14B/30B-A3B) が日本語で最有力。Gemma 3 (4B/12B/27B)。日本語特化: Qwen3-Swallow, ELYZA, LLM-jp
- 目安(Q4_K_M): 8GB VRAM/16GB RAM → qwen3:8b / 12〜16GB → qwen3:14b / 24GB+ or Mac32GB+ → qwen3:30b-a3b
- Ollama v0.5+ は `format` に JSON Schema を渡すと構造が強制される。Qwen3 は `think:false` で高速化

## 4. 参考OSS
Meetily (MIT, Whisper+Ollama, 構成が最も近い) / Hyprnote / Glass (GPL-3.0, 画面+音声でリアルタイム支援) / cheating-daddy・pluely 等（回答提案UIの参考、クラウド依存）/ Scriberr・Whishper（ファイル文字起こし）/ obs-localvocal

## 5. 長時間会議の要約
1. **ローリング状態JSON + 差分更新**（id付き add/update/close）→ 一貫性が保てる
2. **階層化**：発話 → トピック島 → 全体テーマ。プロンプトには全文を入れず直近の生テキスト+state のみ
3. **トピック分割は固定フェーズにしない**：LLMの新トピック判定 or 埋め込み類似度の落ち込み
4. 会議後の清書は map-reduce
5. ASR暫定結果は表示のみ、LLMには確定テキストのみ

## 6. グラレコ表現
中央テーマ＋周囲にトピック島（時系列/放射状）、矢印で因果、吹き出し、数字を大きく。決定=緑、TODO=青(担当/期限)、懸念=赤/黄、疑問=?。
描画は「state JSON → テンプレート描画」（LLMにSVGを書かせない）。Rough.js / Excalidraw / markmap / Mermaid mindmap も選択肢。

## 7. コパイロット
回答案（結論→根拠）2〜3個 / 想定質問 / 反論対応 / 懸念検出（曖昧な合意・担当なしTODO・数値矛盾）/ 抜け漏れ（5W1H, BANT, MEDDIC）。
要約（重い・30〜60秒周期）と提案（軽い・質問検出で起動）の LLM 呼び出しを分ける。

## 推奨構成（本ツールの採用）
音声: soundcard (mic + loopback) → VAD → faster-whisper(kotoba-whisper) / 代替: ブラウザ音声認識・Windowsライブキャプション
LLM: Ollama qwen3:8b（JSON Schema強制, think off）/ LLMなしでもルールベースで動作
サーバ: FastAPI + WebSocket、画面: 単一HTMLのグラレコボード
