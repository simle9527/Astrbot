# -*- coding: utf-8 -*-
"""归档根目录内的 catalog.sqlite：manifest / locator / 闸门 / 告警 / 变更日志 / 指标。

为什么单独一个库：manifest 必须跨段存在（段文件按月轮换，catalog 不轮换）；
闸门与告警属于运维状态，不属于原文事实，因此不与只追加的段文件混在一起。

未运行，待本地验证。
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CATALOG_DDL = """
CREATE TABLE IF NOT EXISTS manifest (
  segment_name  TEXT PRIMARY KEY,
  period_tag    TEXT NOT NULL UNIQUE,
  path          TEXT NOT NULL,
  ts_start_utc  TEXT,
  ts_end_utc    TEXT,
  row_count     INTEGER NOT NULL DEFAULT 0,
  status        TEXT NOT NULL CHECK (status IN ('active','sealed')),
  file_hash     TEXT,
  hash_algo     TEXT,
  sealed_utc    TEXT,
  created_utc   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS archive_locator (
  archive_id   TEXT PRIMARY KEY,
  session_key  TEXT NOT NULL,
  turn_id      TEXT NOT NULL,
  seq          INTEGER NOT NULL DEFAULT 0,
  segment_name TEXT NOT NULL,
  ts_utc       TEXT NOT NULL,
  importance   REAL,
  indexed_utc  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_locator_session ON archive_locator(session_key, ts_utc);

CREATE TABLE IF NOT EXISTS context_view (
  session_key TEXT NOT NULL,
  turn_id     TEXT NOT NULL,
  seq         INTEGER NOT NULL DEFAULT 0,
  archive_id  TEXT NOT NULL,
  ts_utc      TEXT NOT NULL,
  role        TEXT NOT NULL,
  content     TEXT NOT NULL,
  tokens      INTEGER NOT NULL,
  token_source TEXT NOT NULL DEFAULT 'estimate',
  state       TEXT NOT NULL CHECK (state IN ('live','evicted')),
  label_id    TEXT,
  updated_utc TEXT NOT NULL,
  PRIMARY KEY (session_key, turn_id, seq)
);
CREATE INDEX IF NOT EXISTS ix_view_live ON context_view(session_key, state, ts_utc);

CREATE TABLE IF NOT EXISTS eviction_gate (
  scope     TEXT PRIMARY KEY,
  blocked   INTEGER NOT NULL DEFAULT 0,
  reason    TEXT,
  since_utc TEXT
);

CREATE TABLE IF NOT EXISTS alarm_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_utc TEXT NOT NULL,
  session_key TEXT,
  code TEXT NOT NULL,
  detail TEXT,
  token_source TEXT
);
CREATE INDEX IF NOT EXISTS ix_alarm_code ON alarm_log(code, event_utc);

CREATE TABLE IF NOT EXISTS config_change_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_utc    TEXT NOT NULL,
  event_ts_cst TEXT NOT NULL,
  actor        TEXT NOT NULL,
  key          TEXT NOT NULL,
  old_value    TEXT,
  new_value    TEXT,
  result       TEXT NOT NULL,
  detail       TEXT
);

CREATE TABLE IF NOT EXISTS segment_event (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_utc TEXT NOT NULL,
  session_key TEXT,
  segment_name TEXT NOT NULL,
  kind TEXT NOT NULL,
  detail TEXT
);

CREATE TABLE IF NOT EXISTS usage_metrics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_utc TEXT NOT NULL,
  session_key TEXT NOT NULL,
  turn_id TEXT,
  fixed_inject_tokens INTEGER,
  history_tokens INTEGER,
  turn_delta_tokens INTEGER,
  peak_total_tokens INTEGER,
  token_source TEXT,
  note TEXT
);

CREATE TABLE IF NOT EXISTS evict_log (
  label_id TEXT PRIMARY KEY,
  session_key TEXT NOT NULL,
  segment_name TEXT,
  archive_id_start TEXT,
  archive_id_end TEXT,
  ts_start_utc TEXT,
  ts_end_utc TEXT,
  ts_start_cst TEXT,
  ts_end_cst TEXT,
  topic TEXT,
  turn_count INTEGER NOT NULL,
  label_text TEXT NOT NULL,
  tokens_before INTEGER,          -- 驱逐前**整个视图**的 token 总量
  tokens_evicted INTEGER,         -- 本次被移出的那部分 token
  tokens_after INTEGER,
  retain_target INTEGER,
  evicted_utc TEXT NOT NULL,
  token_source TEXT
);

CREATE TABLE IF NOT EXISTS env_state (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_utc TEXT NOT NULL
);

-- 真实 token 用量：来自 LLMResponse.usage（TokenUsage.input_other/input_cached/output）
-- 这是唯一可信的"窗口/费用"证据；配置里的 max_context_tokens 只是声称值。
CREATE TABLE IF NOT EXISTS llm_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_utc TEXT NOT NULL,
  session_key TEXT,
  turn_id TEXT,
  input_other INTEGER,
  input_cached INTEGER,
  output INTEGER,
  total INTEGER,
  model TEXT
);
CREATE INDEX IF NOT EXISTS ix_llm_usage_time ON llm_usage(event_utc);

-- 召回命中统计：用于防"驱逐->召回->再驱逐"回环（同 id 命中过多即告警）
CREATE TABLE IF NOT EXISTS recall_hits (
  archive_id TEXT NOT NULL,
  session_key TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  last_recalled_utc TEXT NOT NULL,
  PRIMARY KEY (archive_id, session_key)
);
"""

# 已存在的库升级：context_view 在 p0 阶段列不全，按需补列（不改已有列，不删数据）
_VIEW_MIGRATIONS = (
    ("ts_utc", "TEXT NOT NULL DEFAULT ''"),
    ("role", "TEXT NOT NULL DEFAULT 'user'"),
    ("content", "TEXT NOT NULL DEFAULT ''"),
    ("token_source", "TEXT NOT NULL DEFAULT 'estimate'"),
)


# ---------------------------------------------------------------- 时间工具
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime | None = None) -> str:
    dt = dt or now_utc()
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def cst_str(dt: datetime, tz: Any) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def parse_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- 连接
def connect(path: Path, busy_timeout_ms: int, readonly: bool = False) -> sqlite3.Connection:
    """统一连接工厂。readonly 用 URI 只读打开（用于读封存段）。"""
    if readonly:
        from urllib.parse import quote

        uri = "file:%s?mode=ro" % quote(Path(path).as_posix())
        conn = sqlite3.connect(uri, uri=True, timeout=busy_timeout_ms / 1000.0,
                              isolation_level=None)
    else:
        conn = sqlite3.connect(str(path), timeout=busy_timeout_ms / 1000.0,
                              isolation_level=None)
    conn.execute("PRAGMA busy_timeout=%d" % int(busy_timeout_ms))
    return conn


def open_catalog(cfg) -> sqlite3.Connection:
    if not cfg.catalog_path.exists():
        raise RuntimeError("catalog.sqlite 不存在：请先执行 init_catalog()")
    return connect(cfg.catalog_path, cfg.sqlite_busy_timeout_ms)


def init_catalog(cfg) -> list[str]:
    """幂等初始化（含轻量列迁移）。返回告警文本列表。"""
    warnings: list[str] = []
    cfg.root_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(cfg.catalog_path, cfg.sqlite_busy_timeout_ms)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(CATALOG_DDL)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(context_view)")}
        for col, decl in _VIEW_MIGRATIONS:
            if col not in cols:
                conn.execute(f"ALTER TABLE context_view ADD COLUMN {col} {decl}")
                warnings.append(f"context_view 补齐列：{col}")
        # evict_log.tokens_before 原来误存"被驱逐的部分"，语义纠正后补一列
        evict_cols = {row[1] for row in conn.execute("PRAGMA table_info(evict_log)")}
        if "tokens_evicted" not in evict_cols:
            conn.execute("ALTER TABLE evict_log ADD COLUMN tokens_evicted INTEGER")
            conn.execute("UPDATE evict_log SET tokens_evicted=tokens_before"
                         " WHERE tokens_evicted IS NULL")
            warnings.append("evict_log 新增 tokens_evicted，旧行按原 tokens_before 回填")
        conn.commit()
    finally:
        conn.close()
    set_env(cfg=cfg, key="schema_version", value="p1-1")
    return warnings


# ---------------------------------------------------------------- 写日志
def log_alarm(cfg, code: str, detail: str = "", session_key: str | None = None,
              token_source: str | None = None, conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or open_catalog(cfg)
    try:
        conn.execute(
            "INSERT INTO alarm_log(event_utc, session_key, code, detail, token_source)"
            " VALUES(?,?,?,?,?)", (iso_utc(), session_key, code, detail, token_source))
    finally:
        if own:
            conn.close()


def log_config_change(cfg, actor: str, key: str, old_value: Any, new_value: Any,
                      result: str, detail: str = "", conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or open_catalog(cfg)
    tz, _ = _tz_of(cfg)
    now = now_utc()
    try:
        conn.execute(
            "INSERT INTO config_change_log(event_utc, event_ts_cst, actor, key, old_value,"
            " new_value, result, detail) VALUES(?,?,?,?,?,?,?,?)",
            (iso_utc(now), cst_str(now, tz), actor, key,
             None if old_value is None else str(old_value),
             None if new_value is None else str(new_value), result, detail))
    finally:
        if own:
            conn.close()


def _tz_of(cfg):
    from .config import resolve_tz

    return resolve_tz(cfg.tz_name)


def set_env(cfg, key: str, value: str, conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or open_catalog(cfg)
    try:
        conn.execute(
            "INSERT INTO env_state(key, value, updated_utc) VALUES(?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
            " updated_utc=excluded.updated_utc", (key, value, iso_utc()))
    finally:
        if own:
            conn.close()


def get_env(cfg, key: str, default: str | None = None) -> str | None:
    conn = open_catalog(cfg)
    try:
        row = conn.execute("SELECT value FROM env_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else default
    finally:
        conn.close()


# ---------------------------------------------------------------- 环境检查
def write_probe(root: Path) -> tuple[bool, str]:
    """启动写入探测：创建并删除自身生成的探测文件。失败则禁止驱逐。"""
    probe = Path(root) / (".write_probe_%s.tmp" % uuid.uuid4().hex)
    try:
        probe.write_bytes(b"archive-evict write probe")
        data = probe.read_bytes()
        probe.unlink()
        if data != b"archive-evict write probe":
            return False, "探测文件读回不一致"
        return True, "ok"
    except OSError as exc:
        try:
            if probe.exists():
                probe.unlink()
        except OSError:
            pass
        return False, repr(exc)


def disk_free(root: Path) -> int:
    import shutil

    try:
        return shutil.disk_usage(str(root)).free
    except OSError:
        return -1


def set_gate(cfg, scope: str, blocked: bool, reason: str | None,
             conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or open_catalog(cfg)
    try:
        conn.execute(
            "INSERT INTO eviction_gate(scope, blocked, reason, since_utc) VALUES(?,?,?,?)"
            " ON CONFLICT(scope) DO UPDATE SET blocked=excluded.blocked,"
            " reason=excluded.reason, since_utc=excluded.since_utc",
            (scope, 1 if blocked else 0, reason, iso_utc()))
    finally:
        if own:
            conn.close()


def gate_state(cfg, session_key: str) -> list[tuple[str, str | None]]:
    """群会话还需汇总整群所有成员键的写校验闸门，绝不能因某人失败仍驱逐全群。"""
    from .store import group_scope, is_group_key

    conn = open_catalog(cfg)
    try:
        if is_group_key(session_key):
            scope = group_scope(session_key)
            return conn.execute(
                "SELECT scope, reason FROM eviction_gate WHERE blocked=1 AND"
                " (scope IN ('GLOBAL', ?, ?) OR scope LIKE ?)",
                (session_key, scope, scope + "|u:%")).fetchall()
        return conn.execute(
            "SELECT scope, reason FROM eviction_gate WHERE blocked=1 AND scope IN ('GLOBAL', ?)",
            (session_key,)).fetchall()
    finally:
        conn.close()


def is_sealed(cfg, segment_name: str) -> bool:
    conn = open_catalog(cfg)
    try:
        row = conn.execute("SELECT status FROM manifest WHERE segment_name=?",
                           (segment_name,)).fetchone()
        return bool(row and row[0] == "sealed")
    finally:
        conn.close()
