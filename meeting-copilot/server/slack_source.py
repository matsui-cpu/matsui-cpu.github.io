"""Slack をポーリングして新着メッセージ（スレッド返信含む）を取り込むソース。

Claude 等は使わず、Slack Web API を PC から直接呼ぶだけ（標準ライブラリのみ）。
取り込んだ発言は会議と同じエンジンに流し込み、グラレコボード／コパイロットを更新し続ける。

必要なトークン（どちらか）:
  - ユーザートークン xoxp-...  : 自分が見えるチャンネルをそのまま読める（推奨）
  - ボットトークン   xoxb-...  : ボットを招待したチャンネルだけ読める
必要スコープ: channels:history, groups:history, im:history, mpim:history,
              channels:read, groups:read, users:read
トークンは環境変数 SLACK_TOKEN か `.slack_token` ファイルに置く（.gitignore 済み）。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

API = "https://slack.com/api/"


class SlackError(RuntimeError):
    pass


class SlackClient:
    def __init__(self, token: str, base: str = API, timeout: float = 20.0):
        self.token = token
        self.base = base.rstrip("/") + "/"
        self.timeout = timeout
        self.calls = 0

    def call(self, method: str, **params) -> dict:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        req = urllib.request.Request(self.base + method + ("?" + q if q else ""), headers={"Authorization": f"Bearer {self.token}"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.loads(r.read().decode("utf-8"))
                self.calls += 1
            except urllib.error.HTTPError as e:
                if e.code == 429:  # レート制限: Retry-After 秒待つ
                    time.sleep(float(e.headers.get("Retry-After", "5")) + 0.5)
                    continue
                raise SlackError(f"{method}: HTTP {e.code}") from e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt == 3:
                    raise SlackError(f"{method}: 接続できません: {e}") from e
                time.sleep(2 * (attempt + 1))
                continue
            if not data.get("ok"):
                if data.get("error") == "ratelimited":
                    time.sleep(5)
                    continue
                raise SlackError(f"{method}: {data.get('error')}")
            return data
        raise SlackError(f"{method}: リトライ上限")

    def paged(self, method: str, key: str, **params):
        cursor = None
        while True:
            d = self.call(method, cursor=cursor, **params)
            yield from d.get(key, [])
            cursor = (d.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break


class SlackText:
    """Slack の mrkdwn を読みやすいテキストに整える（ユーザー名解決つき）。"""

    def __init__(self, client: SlackClient):
        self.client = client
        self.users: dict[str, str] = {}
        self.channels: dict[str, str] = {}

    def user(self, uid: str) -> str:
        if not uid:
            return ""
        if uid not in self.users:
            try:
                u = self.client.call("users.info", user=uid)["user"]
                p = u.get("profile", {})
                self.users[uid] = p.get("display_name") or p.get("real_name") or u.get("name") or uid
            except SlackError:
                self.users[uid] = uid
        return self.users[uid]

    def clean(self, text: str) -> str:
        text = text or ""
        text = re.sub(r"<@([A-Z0-9]+)(?:\|[^>]*)?>", lambda m: "@" + self.user(m.group(1)), text)
        text = re.sub(r"<#([A-Z0-9]+)\|([^>]*)>", lambda m: "#" + (m.group(2) or self.channels.get(m.group(1), m.group(1))), text)
        text = re.sub(r"<!(here|channel|everyone)[^>]*>", r"@\1", text)
        text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2(\1)", text)
        text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
        text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        return text.strip()


class SlackSource:
    """指定チャンネルを定期ポーリングし、新着を on_segment(text, speaker, source, t_abs, t_abs) で渡す。
    t は UNIX 時刻（エンジン側で経過秒に変換）。"""

    def __init__(
        self,
        client: SlackClient,
        channels: list[str],
        on_segment: Callable[[str, str, str, float, float], None],
        on_status: Callable[[str, str], None],
        poll: float = 45.0,
        since_hours: float = 24.0,
        thread_window_hours: float = 72.0,
        me_label: str = "自分",
    ):
        self.client = client
        self.fmt = SlackText(client)
        self.channel_names = channels
        self.on_segment = on_segment
        self.on_status = on_status
        self.poll = poll
        self.since_hours = since_hours
        self.thread_window = thread_window_hours * 3600
        self.me_label = me_label
        self.stop_ev = threading.Event()
        self.me_id = ""
        self.cursor: dict[str, str] = {}        # channel -> 最新 ts
        self.threads: dict[tuple[str, str], str] = {}  # (channel, parent ts) -> 取り込み済み最新返信 ts
        self.chan_ids: dict[str, str] = {}      # id -> name
        self._th: threading.Thread | None = None
        self._tick = 0
        self.on_me: Callable[[str], None] | None = None  # 自分の表示名を通知

    # ------------------------------------------------------------------ setup
    def resolve_channels(self) -> dict[str, str]:
        wanted = [c.strip().lstrip("#") for c in self.channel_names if c.strip()]
        ids = {}
        need_lookup = [w for w in wanted if not re.fullmatch(r"[CGD][A-Z0-9]{6,}", w)]
        for w in wanted:
            if w not in need_lookup:
                ids[w] = w
        if need_lookup:
            for ch in self.client.paged("conversations.list", "channels", types="public_channel,private_channel", exclude_archived="true", limit=200):
                self.fmt.channels[ch["id"]] = ch.get("name", ch["id"])
                if ch.get("name") in need_lookup:
                    ids[ch["id"]] = ch["name"]
            missing = [w for w in need_lookup if w not in ids.values()]
            if missing:
                self.on_status("error", f"チャンネルが見つかりません（参加していない/名前違い）: {', '.join(missing)}")
        # id 指定のものは名前を引く
        for cid, name in list(ids.items()):
            if cid == name:
                try:
                    ids[cid] = self.client.call("conversations.info", channel=cid)["channel"].get("name", cid)
                except SlackError:
                    pass
        self.chan_ids = ids
        return ids

    # ------------------------------------------------------------------ poll
    def _emit(self, cid: str, m: dict, in_thread: bool) -> bool:
        if m.get("subtype") in ("channel_join", "channel_leave", "bot_add", "channel_topic", "channel_purpose"):
            return False
        text = self.fmt.clean(m.get("text", ""))
        for f in m.get("files", []) or []:
            text += f" [ファイル: {f.get('name') or f.get('title') or ''}]"
        if not text.strip():
            return False
        uid = m.get("user", "")
        who = self.me_label if uid and uid == self.me_id else (self.fmt.user(uid) if uid else (m.get("username") or "bot"))
        ch = self.chan_ids.get(cid, cid)
        prefix = f"#{ch}" + (" (スレッド)" if in_thread else "")
        ts = float(m.get("ts", time.time()))
        self.on_segment(f"[{prefix}] {text}", who, "slack", ts, ts)
        return True

    def poll_once(self, backfill: bool = False) -> int:
        n = 0
        now = time.time()
        self._tick += 1
        batch: list[tuple[float, str, dict, bool]] = []
        for cid in self.chan_ids:
            oldest = self.cursor.get(cid) or f"{now - self.since_hours * 3600:.6f}"
            msgs = list(self.client.paged("conversations.history", "messages", channel=cid, oldest=oldest, limit=200))
            for m in msgs:
                ts = m.get("ts", "0")
                if float(ts) > float(self.cursor.get(cid, "0")):
                    self.cursor[cid] = ts
                if ts == oldest:
                    continue
                batch.append((float(ts), cid, m, False))
                if m.get("reply_count"):
                    self.threads.setdefault((cid, ts), ts)
            if cid not in self.cursor:
                self.cursor[cid] = f"{now:.6f}"
            checked = 0
            # 既知スレッドの新着返信（直近 thread_window 以内の親のみ）
            for (tcid, parent), seen in list(self.threads.items()):
                if tcid != cid:
                    continue
                if now - float(parent) > self.thread_window:
                    del self.threads[(tcid, parent)]
                    continue
                latest_parent = next((m for m in msgs if m.get("ts") == parent), None)
                if latest_parent is not None and latest_parent.get("latest_reply", "0") <= seen:
                    continue
                if latest_parent is None and not backfill:
                    # 親が今回の取得範囲外: 直近6時間に動きのあるスレッドは毎回、それ以外は5回に1回確認
                    recent = now - float(seen) < 6 * 3600
                    if not recent and self._tick % 5:
                        continue
                    checked += 1
                    if checked > 20:  # レート制限対策（1回の確認で最大20スレッド）
                        continue
                replies = list(self.client.paged("conversations.replies", "messages", channel=cid, ts=parent, oldest=seen, limit=200))
                for r in replies:
                    rts = r.get("ts", "0")
                    if rts == parent or float(rts) <= float(seen):
                        continue
                    batch.append((float(rts), cid, r, True))
                    if float(rts) > float(self.threads[(tcid, parent)]):
                        self.threads[(tcid, parent)] = rts
        batch.sort(key=lambda x: x[0])
        for _, cid, m, th in batch:
            n += self._emit(cid, m, th)
        return n

    # --------------------------------------------------------------- thread
    def start(self, t0: float = 0.0):
        self.stop_ev.clear()
        self._th = threading.Thread(target=self._run, daemon=True)
        self._th.start()

    def stop(self, wait: float = 0.0):
        self.stop_ev.set()
        if wait and self._th:
            self._th.join(timeout=wait)

    def _run(self):
        try:
            auth = self.client.call("auth.test")
            self.me_id = auth.get("user_id", "")
            if self.on_me and self.me_id:
                self.on_me(self.fmt.user(self.me_id))
            ids = self.resolve_channels()
            if not ids:
                self.on_status("error", "読み込めるチャンネルがありません")
                return
            self.on_status("loading", f"過去{self.since_hours:g}時間分を取得中: " + ", ".join("#" + v for v in ids.values()))
            n = self.poll_once(backfill=True)
            self.on_status("on", f"Slack監視中（{self.poll:g}秒毎）: " + ", ".join("#" + v for v in ids.values()) + f" / 取込 {n}件")
        except SlackError as e:
            self.on_status("error", f"Slack接続エラー: {e}（トークン・スコープ・ネットワークを確認）")
            return
        total = n
        while not self.stop_ev.wait(self.poll):
            try:
                total += self.poll_once()
                self.on_status("on", f"Slack監視中: " + ", ".join("#" + v for v in self.chan_ids.values()) + f" / 取込 {total}件 / 最終確認 {time.strftime('%H:%M:%S')}")
            except SlackError as e:
                self.on_status("on", f"一時的なエラー（次回再試行）: {e}")
        self.on_status("off", "停止")


def load_token(path: str = ".slack_token") -> str:
    import os
    from pathlib import Path

    tok = os.environ.get("SLACK_TOKEN", "").strip()
    if not tok and Path(path).exists():
        tok = Path(path).read_text(encoding="utf-8").strip()
    if not tok:
        raise SystemExit("Slackトークンがありません。環境変数 SLACK_TOKEN か .slack_token ファイルに xoxp-/xoxb- トークンを置いてください（docs/SLACK.md）")
    return tok
