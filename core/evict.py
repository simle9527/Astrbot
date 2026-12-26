# -*- coding: utf-8 -*-
"""驱逐：按 token 水位把最旧的整轮从上下文视图移出（不删归档行）。

顺序即硬约束：
    水位判断 -> 闸门/写探测 -> 逐轮挑选(最旧端，整轮) -> 全量校验可驱逐性
    -> (dry_run 则停) -> 逐段事务改 evicted_at / context_view.state -> 标签 + evict_log

校验阶段是"全有或全无"：任一轮不是 verified，整次驱逐放弃。
应用阶段按段事务；跨段失败记 alarm(EVICT_PARTIAL) 供 /arch repair 处理（跨文件无分布式事务）。

未运行，待本地验证（tests/test_p1.py 覆盖）。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from . import catalog as cat
from . import view as view_mod
from .config import resolve_tz
from .store import estimate_tokens, is_group_key, require_session_key

_LABEL_RE = re.compile(
    r"^\[(?P<first>[0-9a-f]{32})(?:~(?P<last>[0-9a-f]{32}))? \| "
    r"(?P<ts1>[0-9\-: ]+) ~ (?P<ts2>[0-9\-: ]+) \| "
    r"(?P<topic>.*) \| (?P<count>\d+)条\]$")


def _tokens_of(turn: dict) -> int:
    value = turn.get("tokens")
    if isinstance(value, int):
        return value
    return estimate_tokens(turn.get("content", ""))


def _cst(ts_utc: Any, tz) -> str:
    return cat.parse_utc(ts_utc).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def _topic(turns: list[dict], limit: int = 24) -> str:
    for t in turns:
        text = (t.get("content") or "").strip().replace("\n", " ")
        if text:
            return text[:limit] + ("…" if len(text) > limit else "")
    return "未标注"


def build_label(turns: list[dict], tz) -> str:
    """[archive_id | 时间范围 | 主题 | 条数] —— 多轮时 archive_id 记 首~尾。"""
    turns = sorted(turns, key=lambda t: str(t["ts_utc"]))
    first, last = turns[0], turns[-1]
    aid = str(first["archive_id"])
    aid_part = aid if len(turns) == 1 else f"{aid}~{last['archive_id']}"
    return "[%s | %s ~ %s | %s | %d条]" % (
        aid_part, _cst(first["ts_utc"], tz), _cst(last["ts_utc"], tz),
        _topic(turns), len(turns))


def eviction_limits(cfg, session_key: str) -> tuple[int, int]:
    """私聊用上方水位，群会话用底部独立的群聊驱逐/保留水位。"""
    if is_group_key(session_key):
        return int(cfg.group_evict_trigger_tokens), int(cfg.group_retain_tokens)
    return int(cfg.evict_trigger_tokens), int(cfg.retain_tokens)


def evict_if_needed(cfg, session_key: str, history: Iterable[dict] | None = None,
                    usage: dict | None = None) -> dict:
    """返回驱逐计划/结果。history 为空时从 context_view 的 live 部分读取。"""
    require_session_key(session_key)
    tz, _tz_warn = resolve_tz(cfg.tz_name)
    now = cat.now_utc()
    now_iso = cat.iso_utc(now)
    trigger, retain = eviction_limits(cfg, session_key)
    if not (0 < retain < trigger):
        kind = "群聊" if is_group_key(session_key) else "私聊"
        raise ValueError(f"{kind}配置非法：需 0 < retain < trigger")

    if history is None:
        history = view_mod.load_view(cfg, session_key)["live"]
    turns: list[dict] = [dict(t) for t in history]

    alarms: list[dict] = []
    usage = usage or {}
    fixed_inject = usage.get("fixed_inject_tokens")
    turn_delta = usage.get("turn_delta_tokens")

    # 1) token 计数：逐轮 usage 优先；任一轴退化则整体标 estimate
    total = 0
    all_usage = bool(turns)
    for t in turns:
        total += _tokens_of(t)
        all_usage = all_usage and (t.get("token_source") == "usage"
                                   and isinstance(t.get("tokens"), int))
    token_source = "usage" if all_usage else "estimate"

    result: dict[str, Any] = {
        "session_key": session_key, "evicted": False, "dry_run": bool(cfg.dry_run),
        "tokens_before": total, "tokens_after": total, "trigger": trigger,
        "retain_target": retain, "token_source": token_source, "retained_over_target": False,
        "picked": [], "labels": [], "alarms": alarms, "context_view": None,
    }

    _record_metrics(cfg, session_key, turns, total, token_source, fixed_inject, turn_delta,
                    trigger, now_iso)

    # 2) 未达水位
    if total < trigger:
        result["context_view"] = view_mod.render_messages(cfg, view_mod.load_view(cfg, session_key))
        return result

    # 3) 闸门与磁盘
    gates = cat.gate_state(cfg, session_key)
    if gates:
        alarms.append({"code": "EVICTION_BLOCKED_BY_GATE", "detail": str(gates)})
        return result
    ok_write, detail = cat.write_probe(cfg.root_dir)
    if not ok_write:
        alarms.append({"code": "ROOT_NOT_WRITABLE", "detail": detail})
        cat.set_gate(cfg, "GLOBAL", True, "root_not_writable:" + detail)
        cat.log_alarm(cfg, "ROOT_NOT_WRITABLE", detail, session_key)
        return result
    free = cat.disk_free(cfg.root_dir)
    if cfg.disk_warn_free_bytes > 0 and 0 <= free < cfg.disk_warn_free_bytes:
        alarms.append({"code": "DISK_LOW",
                       "detail": f"free={free} warn={cfg.disk_warn_free_bytes}"})
        cat.log_alarm(cfg, "DISK_LOW", f"free={free}", session_key)

    # 4) 逐轮挑选（最旧端，整轮，最新一轮永不驱逐）
    ordered = sorted(turns, key=lambda t: (str(t["ts_utc"]), str(t["turn_id"])))
    remaining = list(ordered)
    picked: list[dict] = []
    tokens_left = total
    while tokens_left > retain and len(remaining) > 1:
        head = remaining.pop(0)
        picked.append(head)
        tokens_left -= _tokens_of(head)

    if tokens_left > retain:
        alarms.append({"code": "SINGLE_TURN_EXCEEDS_RETAIN",
                       "detail": f"最新一轮 {tokens_left} tokens > retain {retain}，保留不切断"})
        cat.log_alarm(cfg, "SINGLE_TURN_EXCEEDS_RETAIN",
                      f"tokens={tokens_left} retain={retain}", session_key, token_source)

    result.update({"picked": [t["turn_id"] for t in picked],
                   "tokens_after": tokens_left,
                   "retained_over_target": tokens_left > retain})
    if not picked:
        return result

    # 5) 全量校验：任一轮不可驱逐 -> 整次放弃
    locator = _locate(cfg, session_key, picked)
    bad = [item for item in locator if not item["ok"]]
    if bad:
        alarms.append({"code": "EVICTION_ABORTED_UNVERIFIED", "detail": str(bad[:5])})
        cat.log_alarm(cfg, "EVICTION_ABORTED_UNVERIFIED", str(bad[:5]), session_key)
        result["picked"] = []
        return result

    # 6) 生成标签（按段分组）
    labels = _make_labels(cfg, picked, locator, tz, now)
    result["labels"] = [{"label_id": lb["label_id"], "text": lb["text"],
                         "segment": lb["segment"], "count": lb["count"]} for lb in labels]

    if cfg.dry_run:
        alarms.append({"code": "EVICTION_DRY_RUN",
                       "detail": f"plan={len(picked)} 轮 -> {tokens_left} tokens"})
        result["context_view"] = view_mod.render_messages(
            cfg, _preview_view(cfg, session_key, picked, labels))
        return result

    # 7) 应用：逐段事务 + context_view + evict_log
    if not _apply(cfg, session_key, picked, locator, labels, now_iso, alarms,
                  tokens_left, token_source, total, retain):
        result["picked"] = []
        return result

    result["evicted"] = True
    result["context_view"] = view_mod.render_messages(cfg, view_mod.load_view(cfg, session_key))
    return result


# ---------------------------------------------------------------- 内部
def _record_metrics(cfg, session_key, turns, total, token_source, fixed_inject,
                    turn_delta, trigger, now_iso) -> None:
    conn = cat.open_catalog(cfg)
    try:
        conn.execute(
            "INSERT INTO usage_metrics(event_utc, session_key, turn_id, fixed_inject_tokens,"
            " history_tokens, turn_delta_tokens, peak_total_tokens, token_source, note)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (now_iso, session_key, turns[-1].get("turn_id") if turns else None,
             fixed_inject, total, turn_delta, total + (fixed_inject or 0), token_source,
             "trigger_not_reached" if total < trigger else "trigger_reached"))
    finally:
        conn.close()


def _locate(cfg, session_key: str, picked: list[dict]) -> list[dict]:
    """archive_id -> 分段 + write_status 校验（只读）。

    群聊的每条消息属于不同用户键，必须用**该行自己的** session_key 查询，
    不能用请求者那把键（否则群里别人的话永远校验不过）。
    """
    conn = cat.open_catalog(cfg)
    try:
        out = []
        for turn in picked:
            aid = turn.get("archive_id")
            owner = turn.get("session_key") or session_key
            item = {"archive_id": aid, "turn_id": turn.get("turn_id"),
                    "session_key": owner, "ok": False, "segment": None, "reason": None}
            if not aid:
                item["reason"] = "missing_archive_id"
                out.append(item)
                continue
            row = conn.execute(
                "SELECT segment_name FROM archive_locator"
                " WHERE archive_id=? AND session_key=?", (aid, owner)).fetchone()
            if row is None:
                item["reason"] = "locator_miss"
                out.append(item)
                continue
            segment_name = row[0]
            item["segment"] = segment_name
            path = cfg.root_dir / segment_name
            if not path.exists():
                item["reason"] = "segment_missing"
                out.append(item)
                continue
            ro = cat.connect(path, cfg.sqlite_busy_timeout_ms, readonly=True)
            try:
                st = ro.execute(
                    "SELECT write_status FROM turns WHERE archive_id=? AND session_key=?",
                    (aid, owner)).fetchone()
            finally:
                ro.close()
            if not st or st[0] != "verified":
                item["reason"] = "not_verified"
                out.append(item)
                continue
            item["ok"] = True
            out.append(item)
        return out
    finally:
        conn.close()


def _make_labels(cfg, picked, locator, tz, now) -> list[dict]:
    import uuid

    seg_of = {item["archive_id"]: item["segment"] for item in locator if item["ok"]}
    grouped: dict[str, list[dict]] = {}
    for turn in picked:
        grouped.setdefault(seg_of[turn["archive_id"]], []).append(turn)
    labels = []
    for segment_name, turns_in_seg in grouped.items():
        turns_in_seg = sorted(turns_in_seg, key=lambda t: str(t["ts_utc"]))
        labels.append({
            "label_id": uuid.uuid4().hex, "segment": segment_name,
            "text": build_label(turns_in_seg, tz),
            "count": len(turns_in_seg),
            "archive_ids": [t["archive_id"] for t in turns_in_seg],
            "ts_start_utc": str(turns_in_seg[0]["ts_utc"]),
            "ts_end_utc": str(turns_in_seg[-1]["ts_utc"]),
        })
    labels.sort(key=lambda lb: lb["ts_start_utc"])
    return labels


def _preview_view(cfg, session_key: str, picked: list[dict], labels: list[dict]) -> dict:
    """dry_run 用：不改库，仅内存里算"驱逐后会是什么样"。"""
    gone = {t["turn_id"] for t in picked}
    live = [t for t in view_mod.load_view(cfg, session_key)["live"] if t["turn_id"] not in gone]
    return {"session_key": session_key, "live": live,
            "labels": [lb["text"] for lb in labels], "live_tokens": sum(t["tokens"] for t in live),
            "evicted_tokens": 0}


def _apply(cfg, session_key, picked, locator, labels, now_iso, alarms,
           tokens_after: int, token_source: str, tokens_before_total: int,
           retain_target: int) -> bool:
    from .store import scoped_evict_log_key

    seg_of = {item["archive_id"]: item["segment"] for item in locator if item["ok"]}
    by_seg: dict[str, list[dict]] = {}
    for turn in picked:
        by_seg.setdefault(seg_of[turn["archive_id"]], []).append(turn)

    def _owner(turn: dict) -> str:
        return turn.get("session_key") or session_key

    # 7.1 归档段：仅改 evicted_at（视图状态），内容列由触发器保护
    for segment_name, seg_turns in by_seg.items():
        conn = cat.connect(cfg.root_dir / segment_name, cfg.sqlite_busy_timeout_ms)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for turn in seg_turns:
                conn.execute(
                    "UPDATE turns SET evicted_at=? WHERE archive_id=? AND session_key=?",
                    (now_iso, turn["archive_id"], _owner(turn)))
            conn.execute("COMMIT")
        except Exception as exc:
            conn.execute("ROLLBACK")
            alarms.append({"code": "EVICT_UPDATE_FAILED",
                           "detail": f"{segment_name}: {exc!r}"})
            cat.log_alarm(cfg, "EVICT_UPDATE_FAILED", f"{segment_name}: {exc!r}", session_key)
            return False
        finally:
            conn.close()

    # 7.2 视图 + 驱逐日志
    label_of = {}
    for lb in labels:
        for aid in lb["archive_ids"]:
            label_of[aid] = lb
    conn = cat.open_catalog(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for turn in picked:
                lb = label_of[turn["archive_id"]]
                conn.execute(
                    "UPDATE context_view SET state='evicted', label_id=?, updated_utc=?"
                    " WHERE session_key=? AND turn_id=? AND seq=?",
                    (lb["label_id"], now_iso, _owner(turn), str(turn["turn_id"]),
                     int(turn.get("seq", 0) or 0)))
            tokens_evicted = sum(_tokens_of(t) for t in picked)
            for lb in labels:
                turns_in = [t for t in picked if t["archive_id"] in lb["archive_ids"]]
                conn.execute(
                    "INSERT OR REPLACE INTO evict_log(label_id, session_key, segment_name,"
                    " archive_id_start, archive_id_end, ts_start_utc, ts_end_utc, ts_start_cst,"
                    " ts_end_cst, topic, turn_count, label_text, tokens_before, tokens_evicted,"
                    " tokens_after, retain_target, evicted_utc, token_source)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (lb["label_id"], scoped_evict_log_key(session_key), lb["segment"],
                     lb["archive_ids"][0], lb["archive_ids"][-1],
                     lb["ts_start_utc"], lb["ts_end_utc"],
                     _cst(lb["ts_start_utc"], resolve_tz(cfg.tz_name)[0]),
                     _cst(lb["ts_end_utc"], resolve_tz(cfg.tz_name)[0]),
                     _topic(turns_in), lb["count"], lb["text"],
                     tokens_before_total,        # 驱逐前整个视图的总量
                     tokens_evicted,             # 本次移出的部分
                     tokens_after, int(retain_target), now_iso, token_source))
            conn.execute("COMMIT")
        except Exception as exc:
            conn.execute("ROLLBACK")
            alarms.append({"code": "EVICT_PARTIAL", "detail": repr(exc)})
            cat.log_alarm(cfg, "EVICT_PARTIAL", repr(exc), session_key)
            return False
    finally:
        conn.close()
    return True
