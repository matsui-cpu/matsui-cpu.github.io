"""ローカルLLMクライアント（標準ライブラリのみ）。

対応:
  - Ollama            : http://localhost:11434  (/api/chat, format=JSONスキーマ)
  - OpenAI互換サーバ   : LM Studio / llama.cpp server / vLLM 等 (/v1/chat/completions)
どちらも PC 内で完結し、クラウドの課金APIは使わない。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


class LLMError(RuntimeError):
    pass


@dataclass
class LLMConfig:
    backend: str = "ollama"          # ollama | openai | none
    base_url: str = "http://localhost:11434"
    model: str = "qwen3:8b"
    temperature: float = 0.2
    num_ctx: int = 8192
    timeout: float = 300.0   # CPU推論だと長いプロンプトの処理に数分かかることがある
    keep_alive: str = "30m"


def _post(url: str, payload: dict, timeout: float) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:  # pragma: no cover - network
        body = e.read().decode("utf-8", "replace")[:500]
        raise LLMError(f"HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:  # pragma: no cover
        raise LLMError(f"接続できません ({url}): {e}") from e


def extract_json(text: str) -> dict:
    """LLM出力からJSONオブジェクトを頑健に取り出す。"""
    text = text.strip()
    # <think>...</think> (Qwen3 等の思考トークン) を除去
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        chunk = text[start : end + 1]
        try:
            return json.loads(chunk)
        except json.JSONDecodeError:
            # 末尾カンマ等の軽微な崩れを修正
            chunk = re.sub(r",\s*([}\]])", r"\1", chunk)
            return json.loads(chunk)
    raise LLMError("JSONを解析できませんでした: " + text[:200])


class LLM:
    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg
        self.calls = 0
        self.last_latency = 0.0
        self._no_think = False  # think パラメータ非対応モデルなら以後送らない
        self.last_meta: dict = {}
        self.last_text = ""

    @property
    def label(self) -> str:
        if self.cfg.backend == "none":
            return "rules"
        return f"{self.cfg.backend}:{self.cfg.model}"

    def available(self) -> tuple[bool, str]:
        if self.cfg.backend == "none":
            return False, "LLM未使用（ルールベース）"
        try:
            if self.cfg.backend == "ollama":
                url = self.cfg.base_url.rstrip("/") + "/api/tags"
                with urllib.request.urlopen(url, timeout=3) as r:
                    tags = json.loads(r.read().decode())
                names = [m.get("name", "") for m in tags.get("models", [])]
                if not any(n == self.cfg.model or n.split(":")[0] == self.cfg.model for n in names):
                    return False, f"モデル {self.cfg.model} が未取得です → `ollama pull {self.cfg.model}`  (取得済: {', '.join(names) or 'なし'})"
                return True, "ok"
            url = self.cfg.base_url.rstrip("/") + "/v1/models"
            with urllib.request.urlopen(url, timeout=3) as r:
                r.read()
            return True, "ok"
        except Exception as e:  # pragma: no cover - network
            hint = "Ollamaアプリを起動（または `ollama serve`）" if self.cfg.backend == "ollama" else "LM Studio等のサーバを起動"
            return False, f"LLMサーバに接続できません: {e} → {hint}"

    def chat_json(self, system: str, user: str, schema: dict | None = None, max_tokens: int = 1500, temperature: float | None = None) -> dict:
        t0 = time.time()
        cfg = self.cfg
        temp = cfg.temperature if temperature is None else temperature
        if cfg.backend == "ollama":
            payload = {
                "model": cfg.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "stream": False,
                "format": schema if schema else "json",
                "keep_alive": cfg.keep_alive,
                "options": {"temperature": temp, "num_ctx": cfg.num_ctx, "num_predict": max_tokens},
            }
            # Qwen3 等の思考モードを抑制（対応モデルのみ有効）
            if not self._no_think:
                payload["think"] = False
            try:
                res = _post(cfg.base_url.rstrip("/") + "/api/chat", payload, cfg.timeout)
            except LLMError as e:
                if "think" in str(e) and "think" in payload:
                    self._no_think = True
                    payload.pop("think", None)
                    res = _post(cfg.base_url.rstrip("/") + "/api/chat", payload, cfg.timeout)
                else:
                    raise
            text = res.get("message", {}).get("content", "")
            self.last_meta = {
                "done_reason": res.get("done_reason", ""),
                "out_tokens": res.get("eval_count", 0),
                "in_tokens": res.get("prompt_eval_count", 0),
                "tok_s": round(res.get("eval_count", 0) / max(1e-9, res.get("eval_duration", 0) / 1e9), 1) if res.get("eval_duration") else 0,
            }
            self.last_text = text
        elif cfg.backend == "openai":
            payload = {
                "model": cfg.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": temp,
                "max_tokens": max_tokens,
            }
            if schema:
                payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "schema": schema}}
            try:
                res = _post(cfg.base_url.rstrip("/") + "/v1/chat/completions", payload, cfg.timeout)
            except LLMError as e:
                if not str(e).startswith("HTTP 4") or "response_format" not in payload:
                    raise
                payload.pop("response_format", None)
                res = _post(cfg.base_url.rstrip("/") + "/v1/chat/completions", payload, cfg.timeout)
            text = res["choices"][0]["message"]["content"]
        else:
            raise LLMError("LLM backend is none")
        self.calls += 1
        self.last_latency = time.time() - t0
        return extract_json(text)
