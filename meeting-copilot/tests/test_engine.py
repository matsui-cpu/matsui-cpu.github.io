"""LLMなし(ルール) と モックOllama の両方でエンジンを検証する。 python -m pytest tests -q"""
import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server.engine import Engine, EngineConfig  # noqa: E402
from server.llm import LLM, LLMConfig, extract_json  # noqa: E402

LINES = [
    ("相手", "本日はよろしくお願いします。まず現状の課題からお話しします。"),
    ("相手", "今の在庫管理システムが古くて、月末の棚卸しに3日かかっています。"),
    ("自分", "なるほど、手作業の部分が多いということですね。"),
    ("相手", "予算は800万円くらいで考えていますが、それで足りますか？"),
    ("自分", "要件次第ですが、まずは概算見積もりを来週金曜までにお送りします。"),
    ("相手", "4月の稼働に間に合うかが一番の懸念です。"),
    ("相手", "次にセキュリティの話をさせてください。クラウドでも大丈夫でしょうか？"),
    ("自分", "はい、ISMS取得済みの環境で運用しています。"),
    ("相手", "では、まずはPoCで進めましょう。"),
]


def run(engine):
    async def go():
        for spk, text in LINES:
            engine.add_segment(text, spk, "test")
        await engine.update_board()
        await engine.update_copilot()
        return engine.snapshot()
    return asyncio.run(go())


def test_rules_engine(tmp_path):
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    st = run(e)
    assert st["topics"], "トピックが作られる"
    assert len(st["topics"]) >= 2, "「次に」で話題転換"
    assert any("PoC" in d["text"] for d in st["decisions"])
    assert any("金曜" in a["due"] for a in st["actions"])
    assert st["concerns"] and st["questions"]
    assert st["copilot"]["replies"] and st["copilot"]["focus"]
    md = e.export_markdown()
    assert "決定事項" in md and "PoC" in md
    assert (Path(e.log_path) / "minutes.md").exists()


class MockOllama(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        self._send({"models": [{"name": "qwen3:8b"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        MockOllama.calls.append(body)
        props = body["format"]["properties"]
        if "markdown" in props:
            out = {"markdown": "# 清書議事録\n## 決定事項\n- PoCで進める"}
        elif "topic_updates" in props:
            out = {
                "theme": "在庫管理システム刷新", "summary": "現状課題と予算・セキュリティを確認しPoCで合意。", "mood": "前向き",
                "topic_updates": [
                    {"action": "new", "title": "現状課題", "icon": "⚠️", "summary": "棚卸しに3日", "points": ["月末棚卸し3日"]},
                    {"action": "new", "title": "セキュリティ", "icon": "🔒", "summary": "クラウド可否", "points": ["ISMS取得済"], "relation_label": "次に"},
                ],
                "new_decisions": ["PoCで進める"],
                "new_actions": [{"text": "概算見積もり送付", "owner": "自分", "due": "来週金曜"}],
                "new_concerns": [{"text": "4月稼働に間に合うか", "severity": "high"}],
                "new_questions": [{"text": "予算800万円で足りるか", "asked_by": "相手"}],
                "answered_question_ids": [], "keywords": ["在庫", "800万円", "PoC"],
            }
        else:
            out = {"focus": "クラウドの安全性", "replies": [{"text": "ISMS取得済みです", "intent": "回答"}],
                   "ask": ["必要な認証は？"], "anticipate": [{"q": "費用は？", "a": "概算で"}], "risks": ["納期"], "missing": ["決裁者"]}
        # Qwen3風に think タグ付きで返しても解析できること
        self._send({"message": {"content": "<think></think>" + json.dumps(out, ensure_ascii=False)}})

    def _send(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_ollama_engine(tmp_path):
    srv = HTTPServer(("127.0.0.1", 0), MockOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    e = Engine(LLM(LLMConfig(backend="ollama", base_url=url, model="qwen3:8b")), EngineConfig(log_dir=str(tmp_path)))
    st = run(e)
    assert st["meeting"]["theme"] == "在庫管理システム刷新"
    assert [t["title"] for t in st["topics"]] == ["現状課題", "セキュリティ"]
    assert st["topics"][0]["status"] == "closed" and st["relations"][0]["label"] == "次に"
    assert st["copilot"]["replies"][0]["text"] == "ISMS取得済みです"
    assert MockOllama.calls[0]["think"] is False and MockOllama.calls[0]["format"]["type"] == "object"
    # 2回目のボード更新では既出の決定が重複しない
    e.add_segment("PoCで進めることで合意です。", "相手", "test")
    asyncio.run(e.update_board())
    assert len(e.state["decisions"]) == 1
    md = asyncio.run(e.final_minutes())
    assert md.startswith("# 清書議事録") and "## 文字起こし" in md
    srv.shutdown()


def test_extract_json():
    assert extract_json('```json\n{"a": 1,}\n```') == {"a": 1}
    assert extract_json('前置き {"a": [1,2]} 後書き') == {"a": [1, 2]}


def test_profiles_change_checklist(tmp_path):
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path), mode="sales"))
    st = run(e)
    assert st["meeting"]["mode"].startswith("営業")
    assert "競合・比較対象" in st["copilot"]["missing"]
    assert "競合" in e._copilot_system()


def test_livecaptions_differ():
    from server.livecaptions import CaptionDiffer
    d = CaptionDiffer()
    new, part = d.feed("本日はよろしくお願いします。予算について")
    assert new == ["本日はよろしくお願いします。"] and part == "予算について"
    new, part = d.feed("本日はよろしくお願いします。予算については800万円です。次に")
    assert new == ["予算については800万円です。"] and part == "次に"
    new, _ = d.feed("予算については800万円です。次に")
    assert new == []


def test_echo_dedup_and_instant_focus(tmp_path):
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    e.add_segment("予算は800万円で足りますか？", "相手", "loopback", t=10)
    assert e.state["copilot"]["focus"].startswith("❓相手")
    assert e.add_segment("予算は800万円で足りますか", "自分", "mic", t=11) is None
    assert len(e.segments) == 1
    # マイクが先に拾っても、ループバック到着で相手に付け替え
    e.add_segment("来週の火曜日はいかがでしょうか", "自分", "mic", t=20)
    e.add_segment("来週の火曜日はいかがでしょうか。", "相手", "loopback", t=20.5)
    assert len(e.segments) == 2 and e.segments[-1]["speaker"] == "相手"


def test_malformed_llm_output_does_not_break(tmp_path):
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    segs = [e.add_segment("予算の話をします。", "相手", "test")]
    e.apply_board_delta(["not", "a", "dict"], segs)
    e.apply_board_delta({"topic_updates": {"action": "new", "title": "予算", "icon": "💰", "summary": "s", "points": "予算は800万円"},
                         "new_decisions": "予算は800万円で確定", "answered_question_ids": [{"id": "q1"}], "keywords": [{"word": "予算"}]}, segs)
    st = e.state
    assert st["topics"][0]["points"] == ["予算は800万円"]
    assert [d["text"] for d in st["decisions"]] == ["予算は800万円で確定"]
    assert st["keywords"][0]["word"] == "予算"


def test_kb_refs_in_copilot(tmp_path):
    from server.kb import KnowledgeBase
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    e.kb = KnowledgeBase()
    assert e.kb.load_dir(str(Path(__file__).resolve().parent.parent / "samples" / "kb")) > 3
    e.add_segment("クラウドだとセキュリティは大丈夫ですか？ログはどのくらい保管できますか？", "相手", "test")
    asyncio.run(e.update_copilot())
    assert e.state["copilot"]["refs"] and "セキュリティ" in e.state["copilot"]["refs"][0]["title"]
    assert "手元資料" in e._copilot_prompt(e.segments)


def test_snapshot_html(tmp_path):
    from server.app import build_snapshot
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    e.add_segment("</script><b>x</b> 予算の話です", "相手", "test")
    html = build_snapshot(e)
    assert "window.__SNAPSHOT__" in html and "</script><b>" not in html


def test_asr_pipeline_with_fake_model():
    """モデル・音声デバイスなしでASRの区切り→認識→コールバックの流れを検証。"""
    import numpy as np
    from server.asr import ASR, ASRConfig, SR

    got, status = [], []
    a = ASR(ASRConfig(), lambda *x: got.append(x), lambda s, d: status.append((s, d)))
    a.backend = "fake"
    a._transcribe = lambda audio: "ご視聴ありがとうございました" if len(audio) < SR else "予算は八百万円です"
    for i in range(25):  # キューは20件で古いものから捨てる
        a._enqueue((np.zeros(SR * 2, dtype=np.float32), i, i + 2, "相手", "loopback"))
    assert a.q.qsize() == 20 and any("追いついていません" in d for _, d in status)
    a._enqueue((np.zeros(SR // 2, dtype=np.float32), 30, 30.5, "相手", "loopback"))


def test_llm_summary_not_overwritten_by_rule_fallback(tmp_path):
    """LLMが作ったテーマ・全体要約は、途中の1回がルール代替になっても羅列で上書きされない（2026-12-03 実機）。"""
    from server import rules

    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    segs = [e.add_segment(t, s, "test") for s, t in LINES[:4]]
    e.apply_board_delta(
        {"theme": "在庫管理の刷新", "summary": "棚卸しに3日かかる課題と予算を確認した。", "topic_updates": [{"action": "new", "title": "現状の課題", "icon": "⚠️", "summary": "棚卸しに3日", "points": ["棚卸しに3日"]}]},
        segs,
    )
    segs2 = [e.add_segment(t, s, "test") for s, t in LINES[4:]]
    e.apply_board_delta(rules.board_delta(segs2, e.active_topic), segs2)
    m = e.snapshot()["meeting"]
    assert m["theme"] == "在庫管理の刷新"
    assert m["summary"] == "棚卸しに3日かかる課題と予算を確認した。"


def test_update_with_different_title_starts_new_topic(tmp_path):
    """LLMが action=update のまま見出しを別の話題に書き換えたら、3分以上続いた島は閉じて新しい島にする。"""
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    s1 = [e.add_segment("月末の集計に3日かかっています。", "相手", "test", t=10)]
    e.apply_board_delta({"topic_updates": [{"action": "new", "title": "現行業務の課題", "icon": "⚠️", "summary": "集計に3日", "points": ["集計に3日"]}]}, s1)
    s2 = [e.add_segment("現行の業務の課題をもう少し詳しく。", "自分", "test", t=60)]
    e.apply_board_delta({"topic_updates": [{"action": "update", "title": "現行業務の課題と原因", "icon": "⚠️", "summary": "集計に3日", "points": ["二重入力"]}]}, s2)
    assert len(e.state["topics"]) == 1, "似た見出しへの更新は同じ島"
    s3 = [e.add_segment("承認ルートは金額で分岐できますか？", "相手", "test", t=400)]
    e.apply_board_delta({"topic_updates": [{"action": "update", "title": "承認ルート設定", "icon": "✅", "summary": "金額で分岐", "points": ["金額で分岐"]}]}, s3)
    assert [t["title"] for t in e.state["topics"]] == ["現行業務の課題と原因", "承認ルート設定"]
    assert e.state["topics"][0]["status"] == "closed"


def test_paraphrased_todo_is_merged_and_due_filled(tmp_path):
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    s = [e.add_segment("三パターンの概算見積を来週金曜までにお送りします。", "自分", "test", t=10)]
    e.apply_board_delta({"new_actions": [{"text": "概算見積を三パターン作成", "owner": "自分"}]}, s)
    e.apply_board_delta({"new_actions": [{"text": "三パターンの概算見積作成", "owner": "自分", "due": "来週金曜"}, {"text": "見積の前提条件を確認", "owner": "相手"}]}, s)
    acts = e.state["actions"]
    assert [a["text"] for a in acts] == ["概算見積を三パターン作成", "見積の前提条件を確認"]
    assert acts[0]["due"] == "来週金曜"


def test_copilot_template_echo_is_detected():
    from server.engine import _looks_like_template

    bad = {"focus": "相手が求めていること・問われていることを1文で", "replies": [{"text": "結論→理由→次の一手", "intent": "回答"}], "ask": ["質問1", "質問2"], "risks": ["懸念1"], "missing": ["missing1"]}
    good = {"focus": "保守期限が来年9月で切れる点", "replies": [{"text": "9月までに切り替えられる計画をご提案します。", "intent": "提案"}], "ask": ["データ件数はどのくらいですか？"], "risks": [], "missing": ["決裁者"]}
    assert _looks_like_template(bad)
    assert not _looks_like_template(good)


def test_echo_split_into_several_mic_fragments(tmp_path):
    """相手の1発話がマイク側で2つに分かれて先に届いても、両方エコーとして相手の1発話にまとめる。
    相手が話し終えた後の自分の返事は残す。"""
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    e.add_segment("警備と営業管理で4人です。", "自分", "mic", t=136.5, end=139.0)
    e.add_segment("でも、その間、他の仕事がほぼ止まります。", "自分", "mic", t=139.5, end=143.0)
    e.add_segment("経理と営業管理で4人です。でも、その間、他の仕事がほぼ止まります。", "相手", "loopback", t=136.2, end=143.4)
    e.add_segment("なるほど、それは大変ですね。", "自分", "mic", t=144.2, end=146.0)
    assert [(s["speaker"], s["text"]) for s in e.segments] == [
        ("相手", "経理と営業管理で4人です。でも、その間、他の仕事がほぼ止まります。"),
        ("自分", "なるほど、それは大変ですね。"),
    ]
    assert len(e.state["transcript"]) == 2 and e.state["stats"]["segments"] == 2


def test_transcript_log_replays_without_echo_duplicates(tmp_path):
    from server.app import parse_replay

    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    e.add_segment("警備と営業管理で4人です。", "自分", "mic", t=136.5, end=139.0)
    e.add_segment("でも、その間、他の仕事がほぼ止まります。", "自分", "mic", t=139.5, end=143.0)
    e.add_segment("経理と営業管理で4人です。でも、その間、他の仕事がほぼ止まります。", "相手", "loopback", t=136.2, end=143.4)
    e.add_segment("なるほど、それは大変ですね。", "自分", "mic", t=144.2, end=146.0)
    items = parse_replay(str(e.log_path / "transcript.jsonl"))
    assert [(i["speaker"], i["text"]) for i in items] == [(s["speaker"], s["text"]) for s in e.segments]


def test_board_ignores_goals_from_context_until_said(tmp_path):
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    e.context = "## この会議のゴール\n- 概算見積(複数パターン)の提出約束を取り付ける。\n- 次回打ち合わせの日程を決める。"
    s1 = [e.add_segment("月末の集計に3日かかっています。", "相手", "test", t=10)]
    e.apply_board_delta({"new_actions": [{"text": "次回の概算見積提出", "owner": "自分"}, {"text": "集計の手順を確認", "owner": "自分"}]}, s1)
    assert [a["text"] for a in e.state["actions"]] == ["集計の手順を確認"]
    s2 = [e.add_segment("では概算見積を三パターン、来週金曜までに提出します。", "自分", "test", t=900)]
    e.apply_board_delta({"new_actions": [{"text": "概算見積を三パターン提出", "owner": "自分", "due": "来週金曜"}]}, s2)
    assert "概算見積を三パターン提出" in [a["text"] for a in e.state["actions"]]


def test_autoconf_picks_model_by_memory():
    from server import autoconf

    assert autoconf.pick_llm_model(mem_gb=32, models=["qwen3:8b", "qwen3:30b-a3b"])[0] == "qwen3:30b-a3b"
    assert autoconf.pick_llm_model(mem_gb=16, models=["qwen3:8b", "qwen3:30b-a3b"])[0] == "qwen3:8b"
    assert autoconf.pick_llm_model(mem_gb=32, models=["qwen3:8b"])[0] == "qwen3:8b"
    assert autoconf.pick_llm_model(mem_gb=16, models=[])[0] == "qwen3:8b"
