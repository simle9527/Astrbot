# -*- coding: utf-8 -*-
"""LivingMemory 外部记忆 API 异步客户端（aiohttp，零额外依赖）。

契约（LivingMemory 2.11.0+，源码 core/external_api.py）：
    GET  {base}/health      -> {"status":"ok","plugin_version":...}
    POST {base}/recall      body {"query":str,"k":int}  -> {"items":[{memory_id,content,
                                                                    score,importance,
                                                                    create_time,session_id,
                                                                    persona_id}], "total":n}

设计原则：
  * 使用 AstrBot 内置依赖 aiohttp 异步请求，绝不阻塞 AstrBot 事件循环；
  * 只用 HTTP + JSON，不 import 对方任何模块、不读它的数据库；
  * 任何异常都收敛成 LMError，由调用方降级到本地检索；
  * **key 绝不出现在日志、异常文本或归档里**。
"""
from __future__ import annotations

import asyncio
import json

import aiohttp

DEFAULT_BASE = "http://127.0.0.1:7801/page/external"


class LMError(RuntimeError):
    """LivingMemory 调用失败（网络/鉴权/结构不符），调用方应降级。"""


class LMClient:
    def __init__(self, cfg):
        self.base = (getattr(cfg, "lm_base_url", "") or DEFAULT_BASE).rstrip("/")
        self.key = getattr(cfg, "lm_api_key", "") or ""
        self.timeout = max(1, int(getattr(cfg, "lm_timeout_ms", 3000))) / 1000.0

    # ------------------------------------------------------------ 基础
    async def _call(self, method: str, path: str,
                    payload: dict | None = None) -> dict:
        if not self.key:
            raise LMError("未配置 lm_api_key")
        headers = {"Authorization": "Bearer " + self.key}
        kwargs: dict = {"headers": headers}
        if payload is not None:
            kwargs["json"] = payload

        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(method, self.base + path, **kwargs) as resp:
                    if resp.status >= 400:
                        # 只回报状态码，不回显请求头（避免 key 泄漏到日志）
                        raise LMError(f"HTTP {resp.status} on {path}")
                    body = await resp.text(encoding="utf-8", errors="replace")
        except LMError:
            raise
        except asyncio.TimeoutError:
            raise LMError(f"Timeout on {path}") from None
        except aiohttp.ClientError as exc:
            raise LMError(f"{type(exc).__name__} on {path}") from None
        except Exception as exc:
            raise LMError(f"{type(exc).__name__} on {path}") from None

        try:
            parsed = json.loads(body)
        except ValueError:
            raise LMError(f"响应不是 JSON（{path}）") from None
        if not isinstance(parsed, dict):
            raise LMError(f"响应结构异常（{path}）")
        return parsed

    # ------------------------------------------------------------ 接口
    async def health(self) -> dict:
        body = await self._call("GET", "/health")
        if body.get("status") != "ok":
            raise LMError("health 状态非 ok")
        return body

    async def recall(self, query: str, k: int = 5) -> list[dict]:
        """异步语义召回。返回规整后的条目列表；结构不符直接抛 LMError。"""
        if not (query or "").strip():
            return []
        body = await self._call(
            "POST", "/recall", {"query": query, "k": max(1, min(int(k), 20))})
        items = body.get("items")
        if not isinstance(items, list):
            raise LMError("recall 响应缺少 items 列表")
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            ct = item.get("create_time")
            out.append({
                "memory_id": item.get("memory_id"),
                "content": content,
                "score": float(item.get("score") or 0.0),
                "importance": float(item.get("importance") or 0.0),
                "create_time": float(ct) if isinstance(ct, (int, float)) else None,
                "session_id": item.get("session_id"),
                "persona_id": item.get("persona_id"),
            })
        return out
# -*- coding: utf-8 -*-
"""LivingMemory 外部记忆 API 客户端（HTTP，零 Python 耦合）。

契约（LivingMemory 2.11.0+，源码 core/external_api.py）：
    GET  {base}/health      -> {"status":"ok","plugin_version":...}
    POST {base}/recall      body {"query":str,"k":int}  -> {"items":[{memory_id,content,
                                                                    score,importance,
                                                                    create_time,session_id,
                                                                    persona_id}], "total":n}

设计原则：
  * 只用 HTTP + JSON，不 import 对方任何模块、不读它的数据库；
  * 任何异常都收敛成 LMError，由调用方降级到本地检索；
  * **key 绝不出现在日志、异常文本或归档里**。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:7801/page/external"


class LMError(RuntimeError):
    """LivingMemory 调用失败（网络/鉴权/结构不符），调用方应降级。"""


class LMClient:
    def __init__(self, cfg):
        self.base = (getattr(cfg, "lm_base_url", "") or DEFAULT_BASE).rstrip("/")
        self.key = getattr(cfg, "lm_api_key", "") or ""
        self.timeout = max(1, int(getattr(cfg, "lm_timeout_ms", 3000))) / 1000.0

    # ------------------------------------------------------------ 基础
    def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        if not self.key:
            raise LMError("未配置 lm_api_key")
        data = None
        headers = {"Authorization": "Bearer " + self.key}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            # 只回报状态码，不回显请求头（避免 key 泄漏到日志）
            raise LMError(f"HTTP {exc.code} on {path}") from None
        except Exception as exc:                      # URLError / timeout / 连接拒绝
            raise LMError(f"{type(exc).__name__} on {path}") from None
        try:
            parsed = json.loads(body)
        except ValueError:
            raise LMError(f"响应不是 JSON（{path}）") from None
        if not isinstance(parsed, dict):
            raise LMError(f"响应结构异常（{path}）")
        return parsed

    # ------------------------------------------------------------ 接口
    def health(self) -> dict:
        body = self._call("GET", "/health")
        if body.get("status") != "ok":
            raise LMError("health 状态非 ok")
        return body

    def recall(self, query: str, k: int = 5) -> list[dict]:
        """语义召回。返回规整后的条目列表；结构不符直接抛 LMError。"""
        if not (query or "").strip():
            return []
        body = self._call("POST", "/recall", {"query": query, "k": max(1, min(int(k), 20))})
        items = body.get("items")
        if not isinstance(items, list):
            raise LMError("recall 响应缺少 items 列表")
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            ct = item.get("create_time")
            out.append({
                "memory_id": item.get("memory_id"),
                "content": content,
                "score": float(item.get("score") or 0.0),
                "importance": float(item.get("importance") or 0.0),
                "create_time": float(ct) if isinstance(ct, (int, float)) else None,
                "session_id": item.get("session_id"),
                "persona_id": item.get("persona_id"),
            })
        return out
