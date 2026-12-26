# -*- coding: utf-8 -*-
"""按需召回：候选 -> 定位分段 -> 去重 -> 优先级截断 -> 按 ts_utc 升序拼接。

原则：
  * 召回结果以归档原文为准；索引/摘要可能错，故每条都带 archive_id 与出处段。
  * 所有查询必须带完整 session_key；命中他人会话的行直接丢弃（第二道防线）。
  * 上限默认 5 条 / 2000 字符，头部也算字符，绝不越界；单条超限则硬截断 + 告警。
  * 中文分词效果待实测：FTS5 无命中时自动回落 LIKE。

未运行，待本地验证（tests/test_p3.py 覆盖）。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from . import catalog as cat
from .config import resolve_tz
from . import store
from .store import is_group_key, require_session_key, session_match

# 进程内缓存"哪些段已建好 FTS"，不是配置状态
_FTS_READY: set[str] = set()
# trigram：按 3 字符切片建索引，中文子串可检索。
# unicode61 会把一整串中文当成单个 token（实测 backend 永远回落 like）。
_FTS_TOKENIZE = "trigram"
_FTS_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS trg_turns_fts_ai AFTER INSERT ON turns BEGIN
  INSERT INTO turns_fts(rowid, content) VALUES (new.rowid, new.content);
END;
CREATE TRIGGER IF NOT EXISTS trg_turns_fts_ad AFTER DELETE ON turns BEGIN
  INSERT INTO turns_fts(turns_fts, rowid, content) VALUES ('delete', old.rowid, old.content);
END;
"""


def ensure_fts(cfg, path, force: bool = False) -> bool:
    """为段建立 FTS5 外部内容索引（幂等）。FTS5 不可用时返回 False 并沉默降级。

    分词器不是 trigram 时会自动 DROP + 重建（一次性迁移），因此老段无需手工处理。
    """
    key = str(path)
    if key in _FTS_READY and not force:
        return True
    conn = cat.connect(path, cfg.sqlite_busy_timeout_ms)
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='turns_fts'").fetchone()
        existing_sql = (row[0] or "") if row else None
        rebuild = False
        if existing_sql is not None and _FTS_TOKENIZE not in existing_sql.lower():
            conn.execute("DROP TABLE turns_fts")
            existing_sql = None
        if existing_sql is None:
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE turns_fts USING fts5("
                    f"content, content='turns', content_rowid='rowid', "
                    f"tokenize='{_FTS_TOKENIZE}')")
            except sqlite3.OperationalError:
                return False                      # 该 SQLite 未编译 FTS5/trigram
            rebuild = True
        conn.executescript(_FTS_TRIGGERS)
        if rebuild:
            conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('rebuild')")
        _FTS_READY.add(key)
        return True
    finally:
        conn.close()


def _fts_query(text: str) -> str | None:
    tokens = [t for t in re.split(r"\s+", (text or "").strip()) if t]
    if not tokens:
        return None
    return " ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _expand_terms(text: str, limit: int = 12) -> list[str]:
    """把查询拆成 2~3 字片段，按"越长越具体"排序，供整串无命中时重试。

    「群里清不清爽」-> [群里清, 里清不, 不清爽, 群里, 里清, 清不, 不清, 清爽]
    实测「清爽」能命中「清爽多了」，而整串匹配不到 —— 中文没有空格，
    整句 LIKE 几乎等价于"精确包含"，必须回到词一级。
    """
    raw = (text or "").strip()
    if not raw:
        return []
    chars = [c for c in raw if "\u4e00" <= c <= "\u9fa5" or c.isalnum()]
    out: list[str] = []
    for size in (3, 2):
        for i in range(len(chars) - size + 1):
            term = "".join(chars[i:i + size])
            if term not in out:
                out.append(term)
    return [t for t in out if len(t) >= 2][:limit]


def _like_pattern(text: str) -> str:
    escaped = (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _segments_for(cfg, conn, ts_from: str | None, ts_to: str | None) -> list[str]:
    names = []
    for name, path, start, end in conn.execute(
            "SELECT segment_name, path, ts_start_utc, ts_end_utc FROM manifest"):
        if not (cfg.root_dir / name).exists():
            continue
        if ts_to and start and start > ts_to:
            continue
        if ts_from and end and end < ts_from:
            continue
        names.append(name)
    return names


def _count_like(cfg, segment_name: str, session_key: str, text: str,
                ts_from: str | None = None, ts_to: str | None = None) -> int:
    """统计某个词在该段/该会话/该时间范围内的命中条数（用于挑最有区分度的词）。"""
    path = cfg.root_dir / segment_name
    if not path.exists():
        return 0
    sess_sql, sess_params = _session_where(cfg, session_key)
    conds = [sess_sql, "t.write_status='verified'",
             "t.source<>'quarantined'", "t.content LIKE ? ESCAPE '\\'"]
    params: list[Any] = list(sess_params) + [_like_pattern(text)]
    if ts_from:
        conds.append("t.ts_utc >= ?")
        params.append(ts_from)
    if ts_to:
        conds.append("t.ts_utc <= ?")
        params.append(ts_to)
    try:
        conn = cat.connect(path, cfg.sqlite_busy_timeout_ms, readonly=True)
    except Exception:
        return 0
    try:
        sql = "SELECT COUNT(*) FROM turns t WHERE " + " AND ".join(conds)
        return int(conn.execute(sql, params).fetchone()[0])
    except Exception:
        return 0
    finally:
        conn.close()


async def recall_segments(cfg, session_key: str, query: str | None = None,
                          ts_from: Any = None, ts_to: Any = None,
                          archive_ids: Iterable[str] | None = None,
                          use_lm: bool | None = None) -> dict:
    """返回 {text, items[], used_chars, truncated, skipped, backend, alarms[], lm_hits}。

    use_lm 默认取 cfg.lm_enabled；开启时在本地检索之后叠加 LivingMemory 语义召回
    （aiohttp 异步请求，不阻塞事件循环），失败只记告警并回落到本地结果，绝不影响调用方。
    """
    require_session_key(session_key)
    max_items, max_chars = int(cfg.recall_max_items), int(cfg.recall_max_chars)
    ts_from_iso = cat.iso_utc(cat.parse_utc(ts_from)) if ts_from else None
    ts_to_iso = cat.iso_utc(cat.parse_utc(ts_to)) if ts_to else None

    alarms: list[dict] = []
    rows: dict[tuple[str, int], dict] = {}
    backend = "none"
    lm_hits = 0

    conn = cat.open_catalog(cfg)
    try:
        ids = [str(a) for a in (archive_ids or []) if a]
        if ids:
            backend = "ids"
            seg_of: dict[str, str] = {}
            for aid in ids:
                hit = conn.execute(
                    "SELECT segment_name FROM archive_locator"
                    " WHERE archive_id=? AND session_key=?", (aid, session_key)).fetchone()
                if hit is None:
                    alarms.append({"code": "LOCATOR_MISS", "archive_id": aid})
                    continue
                seg_of[aid] = hit[0]
            by_seg: dict[str, list[str]] = {}
            for aid, seg in seg_of.items():
                by_seg.setdefault(seg, []).append(aid)
            for seg, aids in by_seg.items():
                _collect(cfg, seg, session_key, rows, ids=aids)
        elif query:
            segments = _segments_for(cfg, conn, ts_from_iso, ts_to_iso)
            used_fts = False
            for seg in segments:
                before = len(rows)
                if ensure_fts(cfg, cfg.root_dir / seg):
                    _collect(cfg, seg, session_key, rows, fts=query,
                             ts_from=ts_from_iso, ts_to=ts_to_iso, limit=max_items * 4)
                    if len(rows) > before:
                        used_fts = True
                if len(rows) == before:                      # 该段无命中 -> 该段 LIKE 兜底
                    _collect(cfg, seg, session_key, rows, like=query,
                             ts_from=ts_from_iso, ts_to=ts_to_iso, limit=max_items * 4)
            # backend 反映"是否有任一段走了 FTS"，不能因为某段无命中就整体标成 like
            backend = "fts" if used_fts else "like"
            # 字面检索全空 -> 拆成 2~3 字词重试，但要挑**最稀有**的那个词。
            # 实测：搜「群里说话脑子清不清爽」时先命中的是「群里」——今天满屏都是，
            # 于是返回一堆无关记录；真正有区分度的是「清爽」。
            if not rows:
                scored: list[tuple[int, str]] = []
                for term in _expand_terms(query, limit=12):
                    total = 0
                    for seg in segments:
                        total += _count_like(cfg, seg, session_key, term,
                                             ts_from_iso, ts_to_iso)
                    if total:
                        scored.append((total, term))
                if scored:
                    rare = min(scored)          # 命中数最少的词 = 最有区分度
                    for seg in segments:
                        _collect(cfg, seg, session_key, rows, like=rare[1],
                                 ts_from=ts_from_iso, ts_to=ts_to_iso,
                                 limit=max_items * 4)
                    backend = "expand"
                    logger.debug("[recall] 收敛为最稀有词 %r（%d 条）后命中",
                                 rare[1], rare[0])
            # 叠加 LivingMemory 语义召回（可选，失败自动降级）
            want_lm = cfg.lm_enabled if use_lm is None else bool(use_lm)
            lm_hits = 0
            if want_lm:
                lm_hits = await _augment_from_lm(cfg, session_key, query, rows, segments, alarms)
                if lm_hits:
                    backend = ("lm+fts" if rows else "lm")
            else:
                lm_hits = 0
        else:
            backend = "range"
            for seg in _segments_for(cfg, conn, ts_from_iso, ts_to_iso):
                _collect(cfg, seg, session_key, rows, ts_from=ts_from_iso, ts_to=ts_to_iso,
                         limit=max_items * 4)
    finally:
        conn.close()

    picked = sorted(rows.values(),
                    key=lambda r: (-(r.get("importance") or 0.0), str(r["ts_utc"])))

    # 截断：头部也算字符；放不下的整条跳过
    items: list[dict] = []
    used = 0
    skipped = 0
    for row in picked:
        _cross = (row.get("session_key") and "|g:" in str(row["session_key"])
                  and "|g:" not in session_key)
        block = "[%s | %s%s]\n%s" % (row["ts_cst"], "群 " if _cross else "",
                                     row["archive_id"], row["content"])
        sep = 1 if items else 0
        if len(items) < max_items and used + len(block) + sep <= max_chars:
            items.append({"archive_id": row["archive_id"], "ts_utc": row["ts_utc"],
                          "ts_cst": row["ts_cst"], "segment": row["segment"],
                          "block": block})
            used += len(block) + sep
        else:
            skipped += 1

    if not items and picked:                                  # 首条即超限：硬截断，绝不越界
        row = picked[0]
        head = "[%s | %s]\n" % (row["ts_cst"], row["archive_id"])
        keep = max(0, max_chars - len(head) - len("…[已截断]"))
        block = (head + row["content"][:keep] + "…[已截断]")[:max_chars]
        items.append({"archive_id": row["archive_id"], "ts_utc": row["ts_utc"],
                      "ts_cst": row["ts_cst"], "segment": row["segment"], "block": block})
        used = len(block)
        skipped = len(picked) - 1
        alarms.append({"code": "RECALL_SINGLE_ITEM_TRUNCATED",
                       "archive_id": row["archive_id"]})

    items.sort(key=lambda i: str(i["ts_utc"]))

    if items:
        _record_hits(cfg, session_key, [i["archive_id"] for i in items], alarms)

    return {"text": "\n".join(i["block"] for i in items),
            "items": [{k: v for k, v in i.items() if k != "block"} for i in items],
            "used_chars": used, "truncated": skipped > 0, "skipped": skipped,
            "backend": backend, "alarms": alarms, "lm_hits": lm_hits}


# ---------------------------------------------------------------- LivingMemory 增强
_KW_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{2,}|\d{4,}|[\u4e00-\u9fff]{3,6}")


def _lm_keywords(text: str, n: int = 3) -> list[str]:
    """从 LM 的摘要里抽较长的实体词，用于回源原文。"""
    seen, out = set(), []
    for tok in _KW_RE.findall(text or ""):
        if tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
    out.sort(key=len, reverse=True)
    return out[:n]


async def _augment_from_lm(cfg, session_key: str, query: str, sink: dict,
                           segments: list[str], alarms: list[dict]) -> int:
    """用 LivingMemory 的语义命中，反查我们归档里的逐字原文。

    LM 返回的是摘要（不是原话），且 session_id 恒为 livingmemory:global，
    因此不能靠会话映射，只能：
      ① 用 create_time ± 窗口在**本会话**归档里取原话；
      ② 用摘要里的实体词做本会话 FTS 回源。
    任何失败都只记录告警，不影响本地检索结果。
    """
    try:
        from .lm import LMClient, LMError
    except Exception:                                    # pragma: no cover
        return 0
    try:
        hits = await LMClient(cfg).recall(query, k=int(cfg.lm_top_k))
    except LMError as exc:
        alarms.append({"code": "LM_RECALL_FAILED", "detail": str(exc)})
        return 0
    except Exception as exc:                             # 兜底：绝不因 LM 崩掉召回
        alarms.append({"code": "LM_RECALL_FAILED", "detail": type(exc).__name__})
        return 0
    if not hits:
        alarms.append({"code": "LM_RECALL_EMPTY", "detail": "语义无命中"})
        return 0

    tz, _ = resolve_tz(cfg.tz_name)
    added = 0
    for hit in hits:
        ct = hit.get("create_time")
        if isinstance(ct, (int, float)) and ct > 0:
            t = datetime.fromtimestamp(float(ct), tz)
            lo = (t - timedelta(minutes=int(cfg.lm_time_window_min))).astimezone(timezone.utc)
            hi = (t + timedelta(minutes=int(cfg.lm_time_window_min))).astimezone(timezone.utc)
            for seg in segments:
                before = len(sink)
                _collect(cfg, seg, session_key, sink,
                         ts_from=cat.iso_utc(lo), ts_to=cat.iso_utc(hi), limit=8)
                added += len(sink) - before
        for kw in _lm_keywords(hit.get("content", ""), 2):
            for seg in segments:
                before = len(sink)
                _collect(cfg, seg, session_key, sink, fts=kw, limit=6)
                added += len(sink) - before
    if added:
        alarms.append({"code": "LM_RECALL_USED", "detail": f"语义命中 {len(hits)} 条，"
                                                           f"回源新增 {added} 条原文"})
    else:
        alarms.append({"code": "LM_RECALL_NO_BRIDGE",
                       "detail": f"语义命中 {len(hits)} 条，但本会话归档无对应原文"})
    return added


# ---------------------------------------------------------------- 内部
def _session_where(cfg, session_key: str) -> tuple[str, list[Any]]:
    """召回用的会话过滤条件；开跨会话后私聊会连带匹配自己在群里的发言。"""
    if getattr(cfg, "cross_session_recall", False) and not is_group_key(session_key):
        return store.session_match_cross(session_key)
    op, param = session_match(session_key)
    return f"t.session_key {op}", [param]


def _collect(cfg, segment_name: str, session_key: str, sink: dict, *,
             ids=None, fts: str | None = None, like: str | None = None,
             ts_from: str | None = None, ts_to: str | None = None,
             limit: int = 20) -> None:
    path = cfg.root_dir / segment_name
    if not path.exists():
        return
    conn = cat.connect(path, cfg.sqlite_busy_timeout_ms, readonly=True)
    cols = ("t.archive_id, t.turn_id, t.seq, t.ts_utc, t.ts_cst, t.role, t.content,"
            " t.importance, t.session_key")
    # source='quarantined' 是"已隔离"标记：原件保留但不再参与召回
    # （不能用 write_status='failed'，启动恢复会把 failed 重新校验回 verified）
    sess_sql, sess_params = _session_where(cfg, session_key)
    conds = [sess_sql, "t.write_status='verified'", "t.source<>'quarantined'"]
    params: list[Any] = list(sess_params)
    if ids:
        conds.append("t.archive_id IN (%s)" % ",".join("?" * len(ids)))
        params.extend(ids)
    if ts_from:
        conds.append("t.ts_utc >= ?")
        params.append(ts_from)
    if ts_to:
        conds.append("t.ts_utc <= ?")
        params.append(ts_to)
    where = " AND ".join(conds)
    try:
        if fts:
            fts_q = _fts_query(fts)
            if not fts_q:
                return
            sql = ("SELECT %s FROM turns t JOIN turns_fts f ON f.rowid = t.rowid"
                   " WHERE turns_fts MATCH ? AND %s ORDER BY rank LIMIT ?" % (cols, where))
            cursor = conn.execute(sql, [fts_q] + params + [limit])
        elif like:
            sql = ("SELECT %s FROM turns t WHERE %s AND t.content LIKE ? ESCAPE '\\'"
                   " ORDER BY t.ts_utc ASC LIMIT ?" % (cols, where))
            cursor = conn.execute(sql, params + [_like_pattern(like), limit])
        else:
            sql = ("SELECT %s FROM turns t WHERE %s ORDER BY t.ts_utc ASC LIMIT ?"
                   % (cols, where))
            cursor = conn.execute(sql, params + [limit])
        for row in cursor.fetchall():
            key = (row[1], row[2])
            sink[key] = {"archive_id": row[0], "turn_id": row[1], "seq": row[2],
                         "ts_utc": row[3], "ts_cst": row[4], "role": row[5],
                         "content": row[6] or "", "importance": row[7],
                         "session_key": row[8] if len(row) > 8 else session_key,
                         "segment": segment_name}
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()


def _record_hits(cfg, session_key: str, archive_ids: list[str], alarms: list[dict]) -> None:
    conn = cat.open_catalog(cfg)
    now = cat.iso_utc()
    try:
        for aid in archive_ids:
            conn.execute(
                "INSERT INTO recall_hits(archive_id, session_key, count, last_recalled_utc)"
                " VALUES(?,?,1,?) ON CONFLICT(archive_id, session_key) DO UPDATE SET"
                " count=count+1, last_recalled_utc=excluded.last_recalled_utc",
                (aid, session_key, now))
        # 防回环：同一 id 反复被召回，说明它更该是"永驻"而不是"反复召回"
        hot = conn.execute(
            "SELECT archive_id, count FROM recall_hits"
            " WHERE session_key=? AND archive_id IN (%s) AND count>=3"
            % ",".join("?" * len(archive_ids)), [session_key] + archive_ids).fetchall()
        for aid, count in hot:
            alarms.append({"code": "RECALL_LOOP",
                           "detail": f"archive_id={aid} 已被召回 {count} 次"})
    finally:
        conn.close()
