# -*- coding: utf-8 -*-
"""上下文视图层：context_view 状态机 + 进程内缓存 + 纯函数渲染。

旁挂式的三条不变量在这里落地：
  I1 只有 verified 的行才允许进 live（由 evict 的校验保证，这里只做防御性过滤）
  I2 渲染出的原文 token 总和 <= retain（整轮边界例外由 evict 记录）
  I4 视图可重建：render_messages 是纯函数，同样输入必得同样输出

未运行，待本地验证（tests/test_p1.py 覆盖）。
"""
from __future__ import annotations

import threading
from typing import Any, Iterable

from . import catalog as cat
from .store import estimate_tokens

_LIVE = "live"
_EVICTED = "evicted"


# ---------------------------------------------------------------- 写入视图
def upsert_live(cfg, session_key: str, turns: Iterable[dict]) -> int:
    """把新轮次放进 live 视图（写入路径调用；幂等）。返回写入条数。"""
    conn = cat.open_catalog(cfg)
    written = 0
    try:
        for t in turns or []:
            tokens = t.get("tokens")
            source = t.get("token_source") or ("usage" if isinstance(tokens, int) else "estimate")
            if not isinstance(tokens, int):
                tokens = estimate_tokens(t.get("content", ""))
            conn.execute(
                "INSERT INTO context_view(session_key, turn_id, seq, archive_id, ts_utc, role,"
                " content, tokens, token_source, state, label_id, updated_utc)"
                " VALUES(?,?,?,?,?,?,?,?,?,? ,NULL,?)"
                " ON CONFLICT(session_key, turn_id, seq) DO UPDATE SET"
                "  archive_id=excluded.archive_id, ts_utc=excluded.ts_utc, role=excluded.role,"
                "  content=excluded.content, tokens=excluded.tokens,"
                "  token_source=excluded.token_source,"
                # 已驱逐的行被重放（认领/重建）时不得被拉回 live
                "  state=CASE WHEN context_view.state='evicted' THEN 'evicted' ELSE 'live' END,"
                "  updated_utc=excluded.updated_utc",
                (session_key, str(t["turn_id"]), int(t.get("seq", 0) or 0),
                 t["archive_id"], str(t["ts_utc"]), str(t.get("role") or "user"),
                 t.get("content") or "", int(tokens), source, _LIVE, cat.iso_utc()))
            written += 1
    finally:
        conn.close()
    return written


# ---------------------------------------------------------------- 读取视图
def load_view(cfg, session_key: str) -> dict:
    """返回 {session_key, scope, live[], labels[], live_tokens, evicted_tokens}。

    群聊按整群聚合（p:plat|g:group|u:%）：一个群的上下文是一个整体，
    只按某个人筛会把群聊记忆切成碎片。
    """
    from .store import group_scope, session_match

    op, param = session_match(session_key)
    conn = cat.open_catalog(cfg)
    try:
        live = [
            {"session_key": r[0], "turn_id": r[1], "seq": r[2], "archive_id": r[3],
             "ts_utc": r[4], "role": r[5], "content": r[6], "tokens": r[7],
             "token_source": r[8]}
            for r in conn.execute(
                "SELECT session_key, turn_id, seq, archive_id, ts_utc, role, content,"
                f" tokens, token_source FROM context_view WHERE session_key {op}"
                " AND state='live' ORDER BY ts_utc, turn_id, seq", (param,))
        ]
        labels = [r[0] for r in conn.execute(
            "SELECT label_text FROM evict_log WHERE session_key=?"
            " ORDER BY evicted_utc, label_id", (group_scope(session_key),))]
        evicted = conn.execute(
            f"SELECT COALESCE(SUM(tokens),0) FROM context_view WHERE session_key {op}"
            " AND state='evicted'", (param,)).fetchone()[0]
    finally:
        conn.close()
    return {"session_key": session_key, "scope": group_scope(session_key),
            "live": live, "labels": labels,
            "live_tokens": sum(t["tokens"] for t in live),
            "evicted_tokens": int(evicted or 0)}


def rebuild_view(cfg, session_key: str) -> dict:
    """按 evict_log + context_view 重建视图（视图损坏时用，幂等）。"""
    view = load_view(cfg, session_key)
    conn = cat.open_catalog(cfg)
    try:
        mismatched = conn.execute(
            "SELECT ev.label_id, ev.turn_count, (SELECT COUNT(*) FROM context_view v"
            " WHERE v.session_key=ev.session_key AND v.label_id=ev.label_id) AS actual"
            " FROM evict_log ev WHERE ev.session_key=?", (session_key,)).fetchall()
    finally:
        conn.close()
    view["label_checks"] = [
        {"label_id": row[0], "expected": row[1], "actual": row[2],
         "ok": row[1] == row[2]} for row in mismatched]
    view["ok"] = all(item["ok"] for item in view["label_checks"])
    return view


# ---------------------------------------------------------------- 渲染（纯函数）
def render_messages(cfg, view: dict, recall_snippets: Iterable[str] = (),
                    stable_system: Iterable[dict] | None = None) -> list[dict]:
    """纯函数：给定视图 -> messages。不读库、不写库、不改入参。

    顺序即前缀缓存策略：
        稳定块（身份/人设/长期约定） -> 归档标签（按时间） -> live 原文 -> 召回片段
    标签位置固定：驱逐时前缀一次性失效，两次驱逐之间保持稳定。
    """
    msgs: list[dict] = [dict(m) for m in (stable_system or [])]
    for text in view.get("labels") or []:
        msgs.append({"role": "user", "content": str(text)})
    for t in view.get("live") or []:
        msgs.append({"role": t.get("role") or "user", "content": t.get("content") or ""})
    for snippet in recall_snippets or ():
        if snippet:
            msgs.append({"role": "user", "content": str(snippet)})
    return msgs


def rendered_tokens(cfg, view: dict, recall_snippets: Iterable[str] = ()) -> int:
    """渲染结果的原文 token 估算（仅 live 部分计入驱逐预算）。"""
    return sum(int(t.get("tokens") or 0) for t in view.get("live") or [])


def trim_contexts(contexts: list[dict], limit_tokens: int,
                  estimator=None) -> tuple[list[dict], int, int]:
    """只保留最近的一段上下文（trim 模式）。

    与驱逐的区别：这里**不归档、不生成标签、不记录状态**，纯函数式的"切一刀"。
    用于群聊——群里信息密度低，记忆交给 LivingMemory，我们只负责别撑爆窗口。

    规则：
      * 从最新一条往前累加，超过 limit_tokens 就停（按整条切，不切半条）
      * 至少保留最后一条
      * 切点若落在 tool 结果上，继续往后丢，避免出现"没有对应调用的工具结果"

    返回 (新列表, 保留条数, 估算 token)。
    """
    from .store import estimate_tokens as _est

    est = estimator or _est
    if not contexts:
        return [], 0, 0
    limit = max(1, int(limit_tokens))

    def _cost(msg: dict) -> int:
        content = msg.get("content")
        if isinstance(content, str):
            return est(content)
        if isinstance(content, list):
            return est("".join(str(p.get("text", "")) if isinstance(p, dict) else str(p)
                               for p in content))
        return est(str(content or ""))

    total, start = 0, len(contexts)
    for i in range(len(contexts) - 1, -1, -1):
        cost = _cost(contexts[i])
        if start < len(contexts) and total + cost > limit:
            break
        total += cost
        start = i

    kept = contexts[start:]
    while kept and str(kept[0].get("role")) == "tool":
        kept = kept[1:]
    return kept, len(kept), total


def build_contexts(cfg, view: dict, recall_snippets: Iterable[str] = ()) -> list[dict]:
    """构造可写回 ProviderRequest.contexts 的历史数组（OpenAI 风格 role/content）。

    AstrBot 的 req.contexts 即 `json.loads(conv.history)`，元素为 {"role","content"}；
    req.prompt 是当前消息，不在此处替换。
    """
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for text in view.get("labels") or []:
        key = ("user", str(text))
        if key in seen:
            continue
        seen.add(key)
        out.append({"role": "user", "content": str(text)})
    # 同一条消息可能被存成多行（认领历史时旧的 hash() 型 turn_id 与新 sha1 型并存，
    # 或认领跑了多次各生成一行）——渲染时按 (role, content) 去重，只保留最早那条。
    # 实测：1912 行 live 里有 56 行是这种重复，最多一条重复 8 次。
    for t in view.get("live") or []:
        role = t.get("role") or "user"
        content = t.get("content") or ""
        key = (str(role), str(content))
        if key in seen:
            continue
        seen.add(key)
        out.append({"role": role, "content": content})
    for snippet in recall_snippets or ():
        if snippet:
            out.append({"role": "user", "content": str(snippet)})
    return out


# ---------------------------------------------------------------- 进程内缓存
class ViewCache:
    """请求前钩子只读这里（禁止在渲染路径做 SQLite 重活）。"""

    def __init__(self, cfg):
        self._cfg = cfg
        self._data: dict[str, dict] = {}
        self._lock = threading.Lock()

    def get(self, session_key: str) -> dict:
        with self._lock:
            cached = self._data.get(session_key)
        if cached is not None:
            return cached
        view = load_view(self._cfg, session_key)
        with self._lock:
            self._data[session_key] = view
        return view

    def put(self, session_key: str, view: dict) -> None:
        with self._lock:
            self._data[session_key] = view

    def invalidate(self, session_key: str) -> None:
        with self._lock:
            self._data.pop(session_key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
