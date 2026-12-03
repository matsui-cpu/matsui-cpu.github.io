"""FastAPI アプリ：WebSocket で画面と状態を同期し、音声認識・リプレイ・手入力を受け付ける。"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from .engine import Engine

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def parse_replay(path: str) -> list[dict]:
    """リプレイ用テキストを読み込む。
    形式（どれでも可）:
      [00:12] 相手: こんにちは      ← 時刻つき
      相手: こんにちは               ← 時刻なし（自動で間隔をあける）
      {"t":12,"speaker":"相手","text":"..."}  ← JSONL（本ツールの transcript.jsonl もそのまま可）
    """
    out = []
    t = 0.0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            o = json.loads(line)
            out.append({"t": float(o.get("t", t)), "speaker": o.get("speaker", ""), "text": o.get("text", "")})
            t = out[-1]["t"] + 3
            continue
        m = re.match(r"^\[?(\d{1,2}):(\d{2})(?::(\d{2}))?\]?\s*(.*)$", line)
        if m:
            if m.group(3):
                t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            else:
                t = int(m.group(1)) * 60 + int(m.group(2))
            line = m.group(4)
        sm = re.match(r"^([^:：]{1,12})[:：]\s*(.+)$", line)
        spk, text = (sm.group(1), sm.group(2)) if sm else ("", line)
        out.append({"t": t, "speaker": spk.strip(), "text": text.strip()})
        t += max(2.0, len(text) / 7)
    return out


def create_app(engine: Engine, asr_factory=None, replay: dict | None = None) -> FastAPI:
    app = FastAPI(title="Meeting Copilot")
    holder = {"asr": None}

    def asr_status(state: str, detail: str):
        loop.call_soon_threadsafe(lambda: engine.set_status(asr=state, asr_detail=detail))

    def asr_partial(text, speaker):
        loop.call_soon_threadsafe(lambda: engine.broadcast({"type": "partial", "text": text, "speaker": speaker}))

    def asr_segment(text, speaker, source, ts, te):
        loop.call_soon_threadsafe(lambda: engine.add_segment(text, speaker, source, ts, te))

    loop: asyncio.AbstractEventLoop

    async def start_asr():
        if asr_factory is None:
            engine.set_status(asr="error", asr_detail="音声認識は無効（--no-asr）。ブラウザ音声認識か手入力を使ってください")
            return
        if holder["asr"] is not None:
            return
        try:
            a = asr_factory(asr_segment, asr_status, asr_partial)
        except Exception as e:  # noqa: BLE001
            engine.set_status(asr="error", asr_detail=str(e))
            return
        holder["asr"] = a
        a.start(engine.started_at)

    def stop_asr():
        a = holder["asr"]
        if a is not None:
            a.stop()
            holder["asr"] = None
            engine.set_status(asr="off", asr_detail="停止")

    async def run_replay(items: list[dict], speed: float):
        prev = items[0]["t"] if items else 0
        engine.started_at -= prev  # 経過時間をリプレイ時刻に合わせる
        for it in items:
            wait = (it["t"] - prev) / max(speed, 0.01)
            prev = it["t"]
            if wait > 0:
                await asyncio.sleep(min(wait, 30))
            engine.add_segment(it["text"], it["speaker"], "replay", it["t"])
        await engine.refresh()

    @app.on_event("startup")
    async def _startup():
        nonlocal loop
        loop = asyncio.get_running_loop()
        engine.start()
        await engine._llm_ready()
        if replay:
            asyncio.create_task(run_replay(replay["items"], replay["speed"]))
        if replay is None and asr_factory is not None and getattr(asr_factory, "autostart", False):
            await start_asr()

    @app.get("/")
    async def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/api/state")
    async def api_state():
        return JSONResponse(engine.snapshot())

    @app.get("/api/export.json")
    async def export_json():
        return JSONResponse({"state": engine.snapshot(), "segments": engine.segments})

    @app.get("/api/export.md")
    async def export_md():
        return PlainTextResponse(
            engine.export_markdown(),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="minutes.md"'},
        )

    @app.get("/api/final.md")
    async def final_md():
        md = await engine.final_minutes()
        return PlainTextResponse(
            md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="minutes_final.md"'},
        )

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        q = engine.subscribe()
        await sock.send_json({"type": "hello", "state": engine.snapshot(), "status": engine.status, "context": engine.context})

        async def sender():
            while True:
                msg = await q.get()
                await sock.send_json(msg)

        st = asyncio.create_task(sender())
        try:
            while True:
                msg = await sock.receive_json()
                typ = msg.get("type")
                if typ == "ingest":
                    engine.add_segment(msg.get("text", ""), msg.get("speaker", ""), msg.get("source", "browser"))
                elif typ == "context":
                    engine.context = str(msg.get("text", ""))[:8000]
                    engine.set_status()
                elif typ == "pin":
                    engine.pin(msg.get("kind", ""), msg.get("text", ""))
                elif typ == "control":
                    act = msg.get("action")
                    if act == "start_asr":
                        await start_asr()
                    elif act == "stop_asr":
                        stop_asr()
                    elif act == "refresh":
                        asyncio.create_task(engine.refresh())
                    elif act == "reset":
                        engine.reset()
                        engine.push_state()
                elif typ == "toggle_action":
                    for a in engine.state["actions"]:
                        if a["id"] == msg.get("id"):
                            a["done"] = bool(msg["done"]) if "done" in msg else not a.get("done")
                    engine.push_state()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            st.cancel()
            engine.unsubscribe(q)

    return app
