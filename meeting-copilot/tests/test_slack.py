"""モックSlack APIで SlackSource の差分取得（新着・スレッド返信・名前解決）を検証。"""
import asyncio
import json
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server.engine import Engine, EngineConfig  # noqa: E402
from server.llm import LLM, LLMConfig  # noqa: E402
from server.slack_source import SlackClient, SlackSource  # noqa: E402

NOW = time.time()
DB = {
    "users": {"U1": "松井", "U2": "佐藤", "U3": "田中"},
    "channels": [{"id": "C1", "name": "proj-x"}, {"id": "C2", "name": "random"}],
    "history": {"C1": [], "C2": []},
    "replies": {},
}


def ts(off):
    return f"{NOW - off:.6f}"


def reset_db():
    DB["history"]["C1"] = [
        {"ts": ts(3000), "user": "U2", "text": "<@U1> 見積の件、金曜までに送ってもらえますか？", "reply_count": 1, "latest_reply": ts(2900)},
        {"ts": ts(2000), "user": "U3", "text": "リリースは4月で確定しました。<https://example.com|議事録>"},
        {"ts": ts(1000), "subtype": "channel_join", "user": "U3", "text": "joined"},
    ]
    DB["replies"] = {("C1", ts(3000)): [
        {"ts": ts(3000), "user": "U2", "text": "parent"},
        {"ts": ts(2900), "user": "U1", "text": "承知しました、金曜までに送ります。"},
    ]}


class Mock(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        m = u.path.rsplit("/", 1)[-1]
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        Mock.calls.append((m, q))
        assert self.headers["Authorization"] == "Bearer xoxp-test"
        if m == "auth.test":
            out = {"user_id": "U1"}
        elif m == "conversations.list":
            out = {"channels": DB["channels"]}
        elif m == "conversations.history":
            oldest = float(q.get("oldest", 0))
            msgs = [x for x in DB["history"][q["channel"]] if float(x["ts"]) > oldest]
            out = {"messages": list(reversed(msgs))}
        elif m == "conversations.replies":
            oldest = float(q.get("oldest", 0))
            rs = DB["replies"].get((q["channel"], q["ts"]), [])
            out = {"messages": [x for x in rs if float(x["ts"]) >= oldest]}
        elif m == "users.info":
            out = {"user": {"name": q["user"], "profile": {"display_name": DB["users"].get(q["user"], "")}}}
        else:
            out = {"ok": False, "error": "unknown_method"}
        out.setdefault("ok", True)
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def make(got, status):
    srv = HTTPServer(("127.0.0.1", 0), Mock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    client = SlackClient("xoxp-test", base=f"http://127.0.0.1:{srv.server_port}/api/")
    src = SlackSource(client, ["#proj-x"], lambda *x: got.append(x), lambda s, d: status.append((s, d)), poll=0.2, since_hours=2)
    return srv, src


def test_slack_poll_incremental():
    reset_db()
    got, status = [], []
    srv, src = make(got, status)
    src.me_id = "U1"
    assert src.resolve_channels() == {"C1": "proj-x"}
    n = src.poll_once(backfill=True)
    texts = [g[0] for g in got]
    assert n == 3, texts  # 親・返信・確定（joinは除外）
    assert texts[0] == "[#proj-x] @松井 見積の件、金曜までに送ってもらえますか？" and got[0][1] == "佐藤"
    assert texts[1].startswith("[#proj-x (スレッド)] 承知しました") and got[1][1] == "自分"
    assert "議事録(https://example.com)" in texts[2]
    # 2回目: 新着1件とスレッド新返信1件だけ
    DB["history"]["C1"].append({"ts": ts(10), "user": "U2", "text": "追加で質問です。サーバ費用は含まれますか？"})
    DB["history"]["C1"][0]["latest_reply"] = ts(5)
    DB["replies"][("C1", ts(3000))].append({"ts": ts(5), "user": "U3", "text": "私もレビューします"})
    got.clear()
    assert src.poll_once() == 2
    assert {g[1] for g in got} == {"佐藤", "田中"}
    got.clear()
    assert src.poll_once() == 0
    srv.shutdown()


def test_slack_into_engine(tmp_path):
    reset_db()
    e = Engine(LLM(LLMConfig(backend="none")), EngineConfig(log_dir=str(tmp_path), mode="chat"))
    e.started_at = NOW - 2 * 3600
    got, status = [], []
    srv, src = make(got, status)
    src.on_segment = lambda text, who, s, a, b: e.add_segment(text, who, s, a - e.started_at, b - e.started_at)
    src.start()
    for _ in range(50):
        if any(s == "on" for s, _ in status):
            break
        time.sleep(0.1)
    src.stop(2)
    srv.shutdown()
    assert len(e.segments) == 3 and all(s["t"] > 0 for s in e.segments)
    asyncio.run(e.update_board())
    asyncio.run(e.update_copilot())
    st = e.snapshot()
    assert st["topics"] and st["copilot"]["focus"]
    assert any("確定" in d["text"] for d in st["decisions"])


def test_slack_export_cli(tmp_path):
    import os
    import subprocess
    reset_db()
    srv = HTTPServer(("127.0.0.1", 0), Mock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = Path(__file__).resolve().parent.parent
    out = tmp_path / "s.jsonl"
    env = {**os.environ, "SLACK_TOKEN": "xoxp-test"}
    r = subprocess.run([sys.executable, str(root / "slack_export.py"), "proj-x", "--hours", "2", "--out", str(out),
                        "--api", f"http://127.0.0.1:{srv.server_port}/api/"], env=env, capture_output=True, text=True, timeout=30)
    srv.shutdown()
    assert r.returncode == 0, r.stderr
    rows = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3 and rows[0]["t"] > 0
    r2 = subprocess.run([sys.executable, str(root / "offline.py"), str(out), "--llm", "none", "--mode", "chat", "--out", str(tmp_path / "o")],
                        capture_output=True, text=True, timeout=30)
    assert r2.returncode == 0 and "決定 1" in r2.stdout, r2.stdout + r2.stderr
