"""FastAPI + WebSocket の結合テスト（LLMなし・ASRなし）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fastapi.testclient import TestClient  # noqa: E402

from server.app import create_app, parse_replay  # noqa: E402
from server.engine import Engine, EngineConfig  # noqa: E402
from server.llm import LLM, LLMConfig  # noqa: E402

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def test_ws_flow(tmp_path):
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path)))
    app = create_app(e)
    with TestClient(app) as c:
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "hello"
            ws.send_text("not json")
            ws.send_text("[1,2]")
            ws.send_json({"type": "context", "text": "営業の打合せ"})
            ws.send_json({"type": "ingest", "text": "予算は800万円で足りますか？", "speaker": "相手"})
            seen = set()
            for _ in range(10):
                m = ws.receive_json()
                seen.add(m["type"])
                if m["type"] == "segment":
                    break
            assert "segment" in seen
            ws.send_json({"type": "pin", "kind": "decision", "text": "PoCで進める"})
            ws.send_json({"type": "control", "action": "start_asr"})  # ASR無効でもエラーにならない
        assert e.context == "営業の打合せ"
        st = c.get("/api/state").json()
        assert st["decisions"][0]["text"] == "PoCで進める"
        assert "PoCで進める" in c.get("/api/export.md").text
        assert c.get("/").status_code == 200


def test_parse_replay_formats(tmp_path):
    items = parse_replay(str(SAMPLES / "sales_meeting.txt"))
    assert len(items) > 100 and items[0]["speaker"] == "自分"
    assert all(b["t"] >= a["t"] for a, b in zip(items, items[1:]))
    p = tmp_path / "x.txt"
    p.write_text('相手：こんにちは\n{"t": 30, "speaker": "自分", "text": "どうも"}\n[01:05] 相手: 次に予算です\n', encoding="utf-8")
    it = parse_replay(str(p))
    assert [x["speaker"] for x in it] == ["相手", "自分", "相手"] and it[2]["t"] == 65
