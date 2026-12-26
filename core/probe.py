# -*- coding: utf-8 -*-
"""环境能力探测：把设计里所有【需确认】项变成一条命令的实测输出。

用法（在插件目录下）：
    python -m core.probe
    python -m core.probe --root "..." --window 1000000 --out-reserve 8192

输出为纯文本报告，可直接贴回设计文档的"接口确认清单"。
未运行，待本地验证。
"""
from __future__ import annotations

import argparse
import platform
import sqlite3
import sys
from pathlib import Path

from . import catalog as cat
from .config import TZ_NAME, resolve_tz


def _wal_probe(root: Path) -> tuple[bool, str | None, str]:
    """WAL 必须用真实文件测（:memory: 会返回 'memory'，测不出）。"""
    import tempfile
    import uuid

    for base in (root, Path(tempfile.gettempdir())):
        path = Path(base) / (".wal_probe_%s.sqlite" % uuid.uuid4().hex)
        try:
            conn = sqlite3.connect(str(path))
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            finally:
                conn.close()
            for suffix in ("", "-wal", "-shm"):
                leftover = Path(str(path) + suffix)
                if leftover.exists():
                    leftover.unlink()
            return str(mode).lower() == "wal", str(base), str(mode)
        except Exception:
            continue
    return False, None, "unavailable"


def probe_environment(cfg) -> dict:
    """返回结构化探测结果；不修改任何归档数据。"""
    tz, tz_warn = resolve_tz(cfg.tz_name)
    ok_write, probe_detail = cat.write_probe(cfg.root_dir)
    conn = sqlite3.connect(":memory:")
    try:
        compile_options = [row[0] for row in conn.execute("PRAGMA compile_options")]
        sqlite_version = conn.execute("SELECT sqlite_version()").fetchone()[0]
        fts5 = any("FTS5" in opt.upper() for opt in compile_options)
        fts3 = any("FTS3" in opt.upper() for opt in compile_options)
    finally:
        conn.close()
    wal_ok, wal_base, wal_mode = _wal_probe(cfg.root_dir)

    free = cat.disk_free(cfg.root_dir)
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "sqlite_module": sqlite3.sqlite_version,
        "sqlite_runtime": sqlite_version,
        "sqlite_compile_options": compile_options,
        "fts5": fts5,
        "fts3": fts3,
        "wal_ok": wal_ok,
        "wal_base": wal_base,
        "wal_mode": wal_mode,
        "tz_name": cfg.tz_name,
        "tz_ok": tz_warn is None,
        "tz_warning": tz_warn,
        "root_dir": str(cfg.root_dir),
        "root_abs": cfg.root_dir.is_absolute(),
        "root_exists": cfg.root_dir.is_dir(),
        "root_writable": ok_write,
        "root_write_detail": probe_detail,
        "disk_free_bytes": free,
        "disk_warn_bytes": cfg.disk_warn_free_bytes,
        "catalog_present": cfg.catalog_path.exists(),
        "segments": sorted(p.name for p in cfg.root_dir.glob(f"{cfg.segment_prefix}_*.sqlite")),
        "astrbot_version": None,   # 【需确认】读取方式
        "lm_version": None,        # 【需确认】读取方式
        "inject_mode": cfg.inject_mode,
    }


def format_report(cfg, info: dict) -> str:
    lines = [
        "=== archive-evict 环境探测 ===",
        f"Python            : {info['python']}  ({info['platform']})",
        f"SQLite (module)   : {info['sqlite_module']}   runtime={info['sqlite_runtime']}",
        f"FTS5 / FTS3       : {info['fts5']} / {info['fts3']}",
        f"WAL 可用          : {info['wal_ok']}  (探测位置={info['wal_base']},"
        f" mode={info['wal_mode']})",
        f"时区              : {info['tz_name']}  ok={info['tz_ok']}"
        + (f"  告警={info['tz_warning']}" if info["tz_warning"] else ""),
        f"归档根目录        : {info['root_dir']}",
        f"  绝对路径        : {info['root_abs']}",
        f"  目录存在        : {info['root_exists']}",
        f"  写入探测        : {info['root_writable']}  ({info['root_write_detail']})",
        f"  剩余空间        : {info['disk_free_bytes']} 字节"
        f"  (告警阈值 {info['disk_warn_bytes']})",
        f"catalog.sqlite    : {'存在' if info['catalog_present'] else '未创建'}",
        f"已有分段          : {info['segments'] or '(空)'}",
        f"inject_mode        : {info['inject_mode']}",
        "",
        "--- 仍待人工确认（探针测不出来的） ---",
        "AstrBot 版本                : 【需确认】读取方式未定",
        "LivingMemory 版本           : 【需确认】读取方式未定",
        "请求前钩子能否替换 messages : 【需确认】需读取 AstrBot 文档/源码",
        "usage 字段名与可用性        : 【需确认】",
        "插件元信息文件名与字段      : 【需确认】",
        "管理员身份判定方式          : 【需确认】",
        "加密方式                    : 【需确认】(cipher_enabled 必须为 False)",
        "驱逐最终文件类型与时机      : 【待确认】",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from .config import ConfigError, validate_config

    parser = argparse.ArgumentParser(description="archive-evict 环境探测")
    parser.add_argument("--root", default=None,
                        help="可选指定探测目录；默认 data/plugin_data/astrbot_plugin_archive_evict")
    parser.add_argument("--window", type=int, default=1_000_000, help="模型总窗口【需确认】")
    parser.add_argument("--out-reserve", type=int, default=8192, help="输出预留【需确认】")
    parser.add_argument("--trigger", type=int, default=500_000)
    parser.add_argument("--retain", type=int, default=150_000)
    parser.add_argument("--init", action="store_true",
                        help="初始化 catalog.sqlite（幂等；仅建表，不写任何归档数据）")
    args = parser.parse_args(argv)
    if not args.root:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
        args.root = str(Path(get_astrbot_data_path())
                        / "plugin_data" / "astrbot_plugin_archive_evict")

    try:
        cfg, warnings = validate_config({
            "root_dir": args.root,
            "evict_trigger_tokens": args.trigger,
            "retain_tokens": args.retain,
            "model_total_window": args.window,
            "output_reserve_tokens": args.out_reserve,
        })
    except ConfigError as exc:
        print(f"[配置校验失败] {exc}")
        return 2
    for w in warnings:
        print(f"[告警] {w}")
    if args.init:
        cat.init_catalog(cfg)
        print(f"[初始化] catalog.sqlite 就绪：{cfg.catalog_path}")
    print(format_report(cfg, probe_environment(cfg)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
