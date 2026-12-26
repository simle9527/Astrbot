# -*- coding: utf-8 -*-
"""归档段写入：落盘 -> 单条 content_hash 读回校验 -> 标记 verified。

硬约束落点：
  * 只追加：段内触发器禁止 UPDATE 内容类列、禁止 DELETE（write_status / evicted_at 放行）。
  * 幂等：(session_key, turn_id, seq) 唯一键 + INSERT OR IGNORE；archive_id 由三者派生，稳定可复现。
  * 会话键：所有读写必须带完整键；格式非法直接抛 ValueError（禁止无键）。
  * 失败即禁驱逐：任何校验失败 -> eviction_gate(scope=session_key) blocked=1 + alarm_log。
  * 分段：按 CST 月份 -> {prefix}_YYYY-MM.sqlite；跨月切换写 segment_event。

未运行，待本地验证（tests/test_p0.py 覆盖）。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from typing import Any, Iterable

from . import catalog as cat
from .config import ArchiveConfig, resolve_tz
from .textclean import strip_injected

SESSION_KEY_RE = re.compile(r"^p:[^|]+\|(?:g:[^|]+\|)?u:[^|]+$")

SEGMENT_DDL = """
CREATE TABLE IF NOT EXISTS turns (
  archive_id        TEXT PRIMARY KEY,
  session_key       TEXT NOT NULL,
  turn_id           TEXT NOT NULL,
  seq               INTEGER NOT NULL DEFAULT 0,
  role              TEXT NOT NULL,
  content           TEXT NOT NULL,
  content_hash      TEXT NOT NULL,
  ts_utc            TEXT NOT NULL,
  ts_cst            TEXT NOT NULL,
  source            TEXT NOT NULL,
  importance        REAL,
  importance_source TEXT,
  token_count       INTEGER NOT NULL,
  token_source      TEXT NOT NULL CHECK (token_source IN ('usage','estimate')),
  usage_tokens      INTEGER,
  write_status      TEXT NOT NULL CHECK (write_status IN ('pending','verified','failed')),
  evicted_at        TEXT,
  segment           TEXT NOT NULL,
  created_utc       TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_turns_turn ON turns(session_key, turn_id, seq);
CREATE INDEX IF NOT EXISTS ix_turns_session_ts ON turns(session_key, ts_utc, turn_id);
CREATE INDEX IF NOT EXISTS ix_turns_status ON turns(write_status);

CREATE TRIGGER IF NOT EXISTS trg_turns_append_only_update
BEFORE UPDATE OF content, content_hash, session_key, turn_id, seq, role, ts_utc ON turns
BEGIN SELECT RAISE(ABORT, 'archive is append-only'); END;

CREATE TRIGGER IF NOT EXISTS trg_turns_append_only_delete
BEFORE DELETE ON turns
BEGIN SELECT RAISE(ABORT, 'archive is append-only'); END;
"""


# ------------------------------------------------------------------ 基础工具
def sha256_text(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def make_archive_id(session_key: str, turn_id: str, seq: int = 0) -> str:
    """由 (session_key, turn_id, seq) 派生：重放相同输入得到相同 ID -> 幂等。"""
    return sha256_text("%s\x1f%s\x1f%d" % (session_key, turn_id, int(seq)))[:32]


def estimate_tokens(text: str | None) -> int:
    """占位估算器：CJK 每字≈1 token，其余 4 字符≈1 token。

    真实 tokenizer 来源【需确认】（能否复用 AstrBot 内置分词）；替换本函数即可。
    """
    text = text or ""
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
    return max(1, int(cjk + (len(text) - cjk) / 4.0 + 0.999))


def make_session_key(platform_id: str, user_id: str, group_id: str | None = None) -> str:
    """私聊 p:<platform_id>|u:<user_id>；群聊 p:<platform_id>|g:<group_id>|u:<user_id>。"""
    def _clean(value: Any, name: str) -> str:
        text = str(value if value is not None else "").strip()
        if not text or "|" in text:
            raise ValueError(f"{name} 非法：{value!r}")
        return text

    p = _clean(platform_id, "platform_id")
    u = _clean(user_id, "user_id")
    if group_id is None:
        return f"p:{p}|u:{u}"
    return f"p:{p}|g:{_clean(group_id, 'group_id')}|u:{u}"


def require_session_key(session_key: str) -> str:
    if not SESSION_KEY_RE.match(session_key or ""):
        raise ValueError(
            "session_key 非法：私聊 p:<platform_id>|u:<user_id>；"
            "群聊 p:<platform_id>|g:<group_id>|u:<user_id>（禁止无键访问）")
    return session_key


def month_tag(ts_utc: str, tz: Any) -> str:
    return cat.parse_utc(ts_utc).astimezone(tz).strftime("%Y-%m")


# ------------------------------------------------------------------ 会话作用域
def is_group_key(session_key: str) -> bool:
    """群聊键形如 p:plat|g:group|u:user。"""
    return "|g:" in (session_key or "")


def group_scope(session_key: str) -> str:
    """取群维度前缀：p:plat|g:group。私聊原样返回。"""
    key = session_key or ""
    if not is_group_key(key):
        return key
    return key.split("|u:")[0]


def session_match_cross(session_key: str) -> tuple[str, list[str]]:
    """跨会话匹配：私聊时连同"该用户在群里说过的话"一起召回。

    只跨到**同一个 u:<uid>** 的分支，因此不会把群里别人说的话带进私聊；
    群聊自身的召回仍按整群聚合，不受影响。

    私聊键 p:plat|u:uid  ->  (p:plat|u:uid)  OR  (p:plat|g:*|u:uid)
    """
    key = session_key or ""
    if is_group_key(key):
        op, param = session_match(key)
        return f"t.session_key {op}", [param]
    plat, _, uid = key.partition("|u:")
    if not uid:
        return "t.session_key = ?", [key]
    wildcard = f"{plat}|g:%|u:{uid}"
    return "(t.session_key = ? OR t.session_key LIKE ?)", [key, wildcard]


def session_match(session_key: str) -> tuple[str, str]:
    """返回 (SQL 片段, 参数)。

    群聊：一个群的上下文是一个整体（AstrBot 的会话也是按群建的），
          所以召回/视图都按 `p:plat|g:group|u:%` 聚合，而不是只看某个人的分支。
          归档存储仍按 (群, 用户) 保留发送者信息，不改写历史行。
    """
    if is_group_key(session_key):
        return "LIKE ?", group_scope(session_key) + "|u:%"
    return "= ?", session_key


def scoped_evict_log_key(session_key: str) -> str:
    """驱逐日志里记录的会话标识：群聊记为群维度。"""
    return group_scope(session_key)


# ------------------------------------------------------------------ 归档写入
def archive_turns(cfg: ArchiveConfig, session_key: str, turns: Iterable[dict], lm=None) -> dict:
    """写入一批轮次。

    turns 元素：{turn_id, seq?, role, content, ts_utc, source?, importance?,
                 importance_source?, usage_tokens?}
    返回：{session_key, segments, new_segments, verified, duplicates, failed, alarms}
    """
    require_session_key(session_key)
    tz, tz_warn = resolve_tz(cfg.tz_name)
    now_iso = cat.iso_utc()

    out: dict[str, Any] = {
        "session_key": session_key, "segments": [], "new_segments": [],
        "verified": [], "duplicates": [], "failed": [], "alarms": [],
    }
    if tz_warn:
        out["alarms"].append({"code": "TZ_FALLBACK", "detail": tz_warn})

    # 1) 按 CST 月份分组（避免 CST 月末被 UTC 划到下月）
    groups: dict[str, list[tuple[Any, dict]]] = {}
    for item in turns or []:
        ts = cat.parse_utc(item["ts_utc"])
        groups.setdefault(month_tag(item["ts_utc"], tz), []).append((ts, item))
    if not groups:
        return out

    cconn = cat.open_catalog(cfg)
    try:
        for tag in sorted(groups):
            segment_path = cfg.segment_path(tag)
            segment_name = segment_path.name
            row = cconn.execute("SELECT status FROM manifest WHERE segment_name=?",
                                (segment_name,)).fetchone()
            if row and row[0] == "sealed":
                out["alarms"].append({"code": "SEALED_SEGMENT_WRITE", "segment": segment_name})
                continue

            created = not segment_path.exists()
            conn = cat.connect(segment_path, cfg.sqlite_busy_timeout_ms)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")  # 【需确认】取值
                conn.executescript(SEGMENT_DDL)
                _migrate_segment(conn)

                if created:
                    cconn.execute(
                        "INSERT OR IGNORE INTO manifest(segment_name, period_tag, path,"
                        " status, created_utc) VALUES(?,?,?,'active',?)",
                        (segment_name, tag, str(segment_path), now_iso))
                    kind = "month_switch" if out["segments"] else "created"
                    cconn.execute(
                        "INSERT INTO segment_event(event_utc, session_key, segment_name, kind,"
                        " detail) VALUES(?,?,?,?,?)",
                        (now_iso, session_key, segment_name, kind, f"tag={tag}"))
                    out["new_segments"].append(segment_name)

                rows = _build_rows(cfg, session_key, groups[tag], tz, now_iso, segment_name)

                # 2) 事务提交落盘
                conn.execute("BEGIN IMMEDIATE")
                for r in rows:
                    conn.execute(
                        "INSERT OR IGNORE INTO turns(archive_id, session_key, turn_id, seq, role,"
                        " content, content_hash, ts_utc, ts_cst, source, importance,"
                        " importance_source, token_count, token_source, write_status,"
                        " evicted_at, segment, created_utc) VALUES(:archive_id, :session_key,"
                        " :turn_id, :seq, :role, :content, :content_hash, :ts_utc, :ts_cst,"
                        " :source, :importance, :importance_source, :token_count,"
                        " :token_source, 'pending', NULL, :segment, :created_utc)", r)
                conn.execute("COMMIT")

                # 3) 单条读回校验 + 4) 标记 verified
                to_mark: list[str] = []
                for r in rows:
                    got = conn.execute(
                        "SELECT content, content_hash, write_status FROM turns"
                        " WHERE archive_id=?", (r["archive_id"],)).fetchone()
                    if got is None:
                        out["failed"].append(r["archive_id"])
                        out["alarms"].append({"code": "ROW_MISSING_AFTER_COMMIT",
                                              "archive_id": r["archive_id"]})
                        continue
                    ok = got[1] == r["content_hash"] == sha256_text(got[0])
                    if not ok:
                        out["failed"].append(r["archive_id"])
                        out["alarms"].append({"code": "IDEMPOTENCY_CONFLICT",
                                              "archive_id": r["archive_id"],
                                              "turn_id": r["turn_id"]})
                        continue
                    if got[2] == "verified":
                        out["duplicates"].append(r["archive_id"])
                    else:
                        to_mark.append(r["archive_id"])

                if to_mark:
                    conn.execute("BEGIN IMMEDIATE")
                    for aid in to_mark:
                        conn.execute(
                            "UPDATE turns SET write_status='verified'"
                            " WHERE archive_id=? AND write_status<>'verified'", (aid,))
                    conn.execute("COMMIT")
                    out["verified"].extend(to_mark)

                # 5) 索引与段统计
                for r in rows:
                    if r["archive_id"] in to_mark or r["archive_id"] in out["duplicates"]:
                        cconn.execute(
                            "INSERT OR REPLACE INTO archive_locator(archive_id, session_key,"
                            " turn_id, seq, segment_name, ts_utc, importance, indexed_utc)"
                            " VALUES(?,?,?,?,?,?,?,?)",
                            (r["archive_id"], session_key, r["turn_id"], r["seq"],
                             segment_name, r["ts_utc"], r["importance"], now_iso))
                _refresh_manifest_stats(cconn, conn, segment_name,
                                        min(r["ts_utc"] for r in rows),
                                        max(r["ts_utc"] for r in rows))
            finally:
                conn.close()
            out["segments"].append(segment_name)

        # 6) 闸门
        if out["failed"]:
            cat.set_gate(cfg, session_key, True,
                         "write_verify_failed:" + ",".join(out["failed"][:5]), conn=cconn)
            for a in out["alarms"]:
                cconn.execute(
                    "INSERT INTO alarm_log(event_utc, session_key, code, detail)"
                    " VALUES(?,?,?,?)", (now_iso, session_key, a["code"], str(a)))
        elif out["verified"] or out["duplicates"]:
            cconn.execute("DELETE FROM eviction_gate WHERE scope=?"
                          " AND reason LIKE 'write_verify_failed:%'", (session_key,))
    finally:
        cconn.close()
    return out


def _migrate_segment(conn: sqlite3.Connection) -> None:
    """老段补列（不改已有列、不删数据）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(turns)")}
    if "usage_tokens" not in cols:
        conn.execute("ALTER TABLE turns ADD COLUMN usage_tokens INTEGER")


def _build_rows(cfg: ArchiveConfig, session_key: str, items, tz, now_iso: str,
                segment_name: str) -> list[dict]:
    rows = []
    for ts, item in sorted(items, key=lambda x: (x[0], int(x[1].get("seq", 0) or 0))):
        # 剥离 AstrBot 注入的 system_reminder / 背景信息：它们不属于用户原话，
        # 且每次内容不同会让 turn_id 不稳定（实测已造成 1200+ 行污染与重复行）
        content = strip_injected(item.get("content") or "")
        usage_tokens = item.get("usage_tokens")
        seq = int(item.get("seq", 0) or 0)
        rows.append({
            "archive_id": make_archive_id(session_key, str(item["turn_id"]), seq),
            "session_key": session_key,
            "turn_id": str(item["turn_id"]),
            "seq": seq,
            "role": str(item["role"]),
            "content": content,
            "content_hash": sha256_text(content),
            "ts_utc": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "ts_cst": cat.cst_str(ts, tz),
            "source": str(item.get("source") or "unknown"),
            "importance": item.get("importance"),
            "importance_source": item.get("importance_source"),
            # token_count = 这一轮在上下文里占多少（内容估算）；
            # usage_tokens = 接口回报的该轮累计消耗（含整段 prompt 与缓存）。
            # 两者不是同一个量：实测一轮回复的 usage 可达 70 万，而它只占约 30 token。
            "token_count": estimate_tokens(content),
            "token_source": "usage" if isinstance(usage_tokens, int) else "estimate",
            "usage_tokens": int(usage_tokens) if isinstance(usage_tokens, int) else None,
            "segment": segment_name,
            "created_utc": now_iso,
        })
    return rows


def _refresh_manifest_stats(cconn: sqlite3.Connection, sconn: sqlite3.Connection,
                            segment_name: str, batch_min: str, batch_max: str) -> None:
    """行数取段内真实值；起止时间用本批边界与已有值取 MIN/MAX（O(1)，不做全表扫描）。"""
    total = sconn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] or 0
    cconn.execute(
        "UPDATE manifest SET row_count=?,"
        " ts_start_utc=MIN(COALESCE(ts_start_utc, ?), ?),"
        " ts_end_utc=MAX(COALESCE(ts_end_utc, ?), ?) WHERE segment_name=?",
        (total, batch_min, batch_min, batch_max, batch_max, segment_name))


# ------------------------------------------------------------------ 启动恢复
def recover_pending(cfg: ArchiveConfig, include_tags: Iterable[str] | None = None) -> dict:
    """扫描段内 pending/failed 行：重算 hash 一致则补标 verified，否则保留并告警。"""
    tz, _ = resolve_tz(cfg.tz_name)
    result: dict[str, Any] = {"scanned": 0, "recovered": [], "still_failed": [], "alarms": []}
    cconn = cat.open_catalog(cfg)
    try:
        segments = cconn.execute(
            "SELECT segment_name, path, status FROM manifest ORDER BY period_tag").fetchall()
    finally:
        cconn.close()

    allowed = set(include_tags) if include_tags else None
    for segment_name, path, status in segments:
        if status == "sealed":
            continue
        if allowed is not None:
            tag = segment_name.rsplit("_", 1)[-1].replace(".sqlite", "")
            if tag not in allowed and segment_name not in allowed:
                continue
        conn = cat.connect(cfg.root_dir / segment_name, cfg.sqlite_busy_timeout_ms)
        try:
            rows = conn.execute(
                "SELECT archive_id, session_key, content, content_hash, write_status"
                " FROM turns WHERE write_status IN ('pending','failed')").fetchall()
            result["scanned"] += len(rows)
            fix = []
            for archive_id, session_key, content, content_hash, _status in rows:
                if sha256_text(content) == content_hash:
                    fix.append(archive_id)
                    result["recovered"].append(archive_id)
                else:
                    result["still_failed"].append(archive_id)
                    result["alarms"].append(
                        {"code": "RECOVERY_VERIFY_FAILED", "archive_id": archive_id,
                         "session_key": session_key})
            if fix:
                conn.execute("BEGIN IMMEDIATE")
                for aid in fix:
                    conn.execute("UPDATE turns SET write_status='verified' WHERE archive_id=?",
                                 (aid,))
                conn.execute("COMMIT")
        finally:
            conn.close()

    if result["alarms"]:
        cconn = cat.open_catalog(cfg)
        try:
            for a in result["alarms"]:
                cconn.execute(
                    "INSERT INTO alarm_log(event_utc, session_key, code, detail)"
                    " VALUES(?,?,?,?)",
                    (cat.iso_utc(), a.get("session_key"), a["code"], str(a)))
                cat.set_gate(cfg, a.get("session_key") or "GLOBAL", True,
                             "recovery_verify_failed:" + a["archive_id"], conn=cconn)
        finally:
            cconn.close()
    return result
