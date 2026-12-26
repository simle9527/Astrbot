# -*- coding: utf-8 -*-
"""配置对象与校验。

设计约束（对应需求 B1/B2、F1/F2）：
  * 配置对象不可变（frozen dataclass）。改动 = 构造新对象；旧对象对进行中的调用继续生效，
    因此天然满足"驱逐上限下一轮判断生效、保留上限下一次驱逐生效"。
  * 校验失败抛 ConfigError，调用方必须保留旧对象并记录告警（config_change_log + alarm_log）。
  * root_dir 由插件入口固定为 data/plugin_data/astrbot_plugin_archive_evict；
    核心层接收的 root_dir 仅用于内部/测试传入，不读取用户配置的外部路径。
  * 三个核心函数只接收已校验的 ArchiveConfig，不读取任何全局配置变量。

未运行，待本地验证（本文件随 P0 一起由 tests/test_p0.py 覆盖）。
"""
from __future__ import annotations

import os
import re
from dataclasses import MISSING, dataclass, fields
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

TZ_NAME = "Asia/Shanghai"
_TZ_FALLBACK = timezone(timedelta(hours=8), name="CST")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_GROUP_ID_SPLIT_RE = re.compile(r"[\s,，、;；]+")
_QQ_GROUP_ID_RE = re.compile(r"^[1-9][0-9]*$")
_INJECT_MODES = ("off", "shadow", "replace")

# 必须以正整数提供的字段（0 视为未配置 -> 拒绝）
_POSITIVE_INT_FIELDS = (
    "evict_trigger_tokens",
    "retain_tokens",
    "group_evict_trigger_tokens",
    "group_retain_tokens",
    "model_total_window",
    "output_reserve_tokens",
    "recall_max_items",
    "recall_max_chars",
    "sqlite_busy_timeout_ms",
)


class ConfigError(ValueError):
    """配置非法。调用方保留旧配置对象并告警。"""


@dataclass(frozen=True)
class ArchiveConfig:
    """已校验的不可变配置。所有路径字段均为 pathlib.Path。"""

    root_dir: Path
    segment_prefix: str = "archive"
    # --- 私聊 token 水位（需求 B1） ---
    evict_trigger_tokens: int = 500_000
    retain_tokens: int = 150_000
    # --- 窗口不等式：trigger + 固定注入 + 输出预留 <= 总窗口【需确认】1M ---
    model_total_window: int = 0          # 0 = 未配置，校验失败
    output_reserve_tokens: int = 0       # 默认值待定 -> 必填
    fixed_inject_tokens_reserved: int = 0
    # --- 磁盘（只告警，不删原文） ---
    disk_warn_free_bytes: int = 0        # 0 = 未设置，仅告警
    # --- 召回上限（需求 C1） ---
    recall_max_items: int = 5
    recall_max_chars: int = 2000
    # --- SQLite 参数【需确认】具体取值 ---
    sqlite_busy_timeout_ms: int = 5000
    # --- 运行开关：两个总开关，互相独立 ---
    # ① 归档 + 驱逐：写归档、按 inject_mode 驱逐并接管上下文（群聊裁剪也算这一侧）
    archive_evict_enabled: bool = True
    # ② 召回：archive_recall 工具、/arch recall、auto_recall 自动注入
    recall_enabled: bool = True
    dry_run: bool = True                 # 首次上线默认只算不落
    # --- 群聊范围（三个开关分开：群聊适合"只当档案员"，不适合接管上下文）---
    # --- 群聊：只做上下文裁剪（不归档、不召回，记忆交给 LivingMemory）---
    group_trim_enabled: bool = True      # 是否对群聊按 token 裁剪上下文
    group_trim_tokens: int = 30000       # 保留最近多少 token
    # --- 召回触发方式 ---
    auto_recall: bool = False            # 程序直接调 LM 并注入，不经过模型判断
    cipher_enabled: bool = False         # 加密方式【需确认】，确认前必须 False
    # --- 召回增强（默认全开，可单独关闭）---
    time_first_recall: bool = True       # 消息里带日期时，直接按时间取原文
    conditional_inject: bool = True      # 只有出现回忆词/日期时才注入
    coverage_index: bool = True          # 每轮附一小段"归档覆盖索引"
    cross_session_recall: bool = True    # 私聊可召回"自己在群里说过的话"
    group_archive: bool = True           # 群聊归档+驱逐总开关，只作用于下方白名单群
    # 归档+驱逐的 QQ 群号：不参与群聊上下文裁剪；未列出的群只裁剪、不归档不驱逐。
    group_archive_whitelist: tuple[str, ...] = ()
    # --- 群聊独立 token 水位：只用于白名单群的归档+驱逐 ---
    group_evict_trigger_tokens: int = 500_000
    group_retain_tokens: int = 150_000
    lm_enabled: bool = False             # 旁挂式默认不依赖 LivingMemory
    inject_mode: str = "shadow"          # off | shadow | replace
    # --- LivingMemory 外部 API（HTTP，公开接口）---
    lm_base_url: str = "http://127.0.0.1:7801/page/external"
    lm_api_key: str = ""                 # 绝不写入日志/归档
    lm_top_k: int = 5
    lm_time_window_min: int = 15
    lm_timeout_ms: int = 3000
    tz_name: str = TZ_NAME

    # ---------- 派生路径（一律 pathlib，不拼接字符串） ----------
    @property
    def catalog_path(self) -> Path:
        return self.root_dir / "catalog.sqlite"

    def segment_path(self, tag: str) -> Path:
        """tag 形如 2026-11。"""
        return self.root_dir / f"{self.segment_prefix}_{tag}.sqlite"

    @property
    def backup_dir(self) -> Path:
        return self.root_dir / "backup"

    @property
    def export_dir(self) -> Path:
        return self.root_dir / "export"


def resolve_tz(name: str = TZ_NAME) -> tuple[Any, str | None]:
    """返回 (tzinfo, 告警文本)。Windows 缺 tzdata 时降级为固定 UTC+8 并给出告警。"""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name), None
    except Exception as exc:  # tzdata 缺失 / 无 tz 数据库
        return _TZ_FALLBACK, (
            f"zoneinfo 不可用（{exc!r}），已降级为固定 UTC+8；"
            f"需安装 tzdata 才能正确处理历史时区规则【需确认】"
        )


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是")
    raise ConfigError(f"无法解析布尔值：{value!r}")


def _coerce_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} 必须是整数，收到布尔值")
    try:
        return int(str(value).strip()) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} 必须是整数，收到 {value!r}") from exc


def _coerce_group_ids(value: Any) -> tuple[str, ...]:
    """把配置界面的列表或命令里的分隔字符串规范成去重、有序的纯数字群号。"""
    if value is None:
        return ()
    if isinstance(value, str):
        entries: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        entries = list(value)
    else:
        raise ConfigError(
            "group_archive_whitelist 必须是 QQ 群号列表，"
            f"或逗号/空白分隔的群号字符串，收到 {value!r}")

    result: list[str] = []
    for entry in entries:
        if isinstance(entry, bool) or not isinstance(entry, (str, int)):
            raise ConfigError(
                f"group_archive_whitelist 只能包含纯数字 QQ 群号，收到 {entry!r}")
        for part in _GROUP_ID_SPLIT_RE.split(str(entry)):
            if not part:
                continue
            if not _QQ_GROUP_ID_RE.fullmatch(part):
                raise ConfigError(
                    "group_archive_whitelist 只能包含纯数字 QQ 群号"
                    f"（不能带前缀零、字母或符号），收到 {part!r}")
            if part not in result:
                result.append(part)
    return tuple(result)


def _check_root_dir(raw: Any) -> Path:
    """绝对路径 + 盘符存在 + 目录不存在则创建。相对路径一律拒绝。"""
    if raw is None or str(raw).strip() == "":
        raise ConfigError("root_dir 未配置：必须提供归档根目录的绝对路径")
    path = Path(str(raw).strip())
    if not path.is_absolute():
        raise ConfigError(f"root_dir 必须是绝对路径：{path}")
    anchor = path.anchor  # 'D:\\' 或 '\\\\server\\share\\'
    if not anchor:
        raise ConfigError(f"root_dir 缺少盘符/UNC 根：{path}")
    if not Path(anchor).exists():
        raise ConfigError(f"root_dir 的盘符或 UNC 根不存在：{anchor}")
    if not path.exists():
        try:
            path.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise ConfigError(f"root_dir 无法创建：{path}（{exc}）") from exc
    if not path.is_dir():
        raise ConfigError(f"root_dir 不是目录：{path}")
    return path


def validate_config(raw: dict[str, Any] | None = None,
                    base: ArchiveConfig | None = None) -> tuple[ArchiveConfig, list[str]]:
    """合并 raw 到 base 并校验。成功返回 (新配置, 告警列表)；失败抛 ConfigError。

    调用约定：校验失败时调用方必须保留 base（或旧对象）并记录告警，不得部分应用。
    """
    raw = dict(raw or {})
    warnings: list[str] = []

    # 兼容旧配置：group_recall / group_inject 已废弃（group_archive 已恢复使用，不再清理）
    if "group_recall" in raw or "group_inject" in raw:
        old_inject = raw.pop("group_inject", None)
        raw.pop("group_recall", None)
        if old_inject is not None:
            raw.setdefault("group_trim_enabled",
                           old_inject if isinstance(old_inject, bool) else
                           str(old_inject).lower() in ("trim", "evict"))
        warnings.append("配置项 group_recall / group_inject 已移除："
                        "群聊不做群内召回，只做上下文裁剪（group_trim_enabled）")

    # 兼容更早的单一开关 group_enabled：直接映射到 group_trim_enabled
    if "group_enabled" in raw:
        legacy = raw.pop("group_enabled")
        raw.setdefault("group_trim_enabled", legacy)
        warnings.append("配置项 group_enabled 已废弃：已映射为 group_trim_enabled")

    # 兼容旧的单一总开关 enabled：拆成「归档+驱逐」与「召回」两个开关。
    # 旧语义是"关掉就全停"，所以关掉时两个新开关都跟着关，行为保持不变。
    if "enabled" in raw:
        legacy = raw.pop("enabled")
        raw.setdefault("archive_evict_enabled", legacy)
        raw.setdefault("recall_enabled", legacy)
        warnings.append("配置项 enabled 已拆分为 archive_evict_enabled（归档+驱逐）"
                        "与 recall_enabled（召回），本次按旧值映射")

    # 起点：base（热更新）或 dataclass 字段默认值（首次启动）
    if base is not None:
        current: dict[str, Any] = {f.name: getattr(base, f.name) for f in fields(ArchiveConfig)}
    else:
        current = {}
        for f in fields(ArchiveConfig):
            if f.default is not MISSING:
                current[f.name] = f.default
            elif f.default_factory is not MISSING:  # type: ignore[misc]
                current[f.name] = f.default_factory()  # type: ignore[misc]
    current.setdefault("root_dir", None)

    known = {f.name for f in fields(ArchiveConfig)}
    unknown = set(raw) - known
    if unknown:
        warnings.append(f"忽略未知配置项：{sorted(unknown)}")
    current.update({k: v for k, v in raw.items() if k in known})

    # 1) 根目录
    current["root_dir"] = _check_root_dir(current.get("root_dir"))

    # 2) 段前缀（不得含路径分隔符，保留 YYYY-MM 由代码追加）
    prefix = str(current.get("segment_prefix") or "archive").strip()
    if not _PREFIX_RE.match(prefix):
        raise ConfigError(f"segment_prefix 非法（仅允许字母数字 . _ -）：{prefix!r}")
    current["segment_prefix"] = prefix

    # 3) 正整数
    for name in _POSITIVE_INT_FIELDS:
        value = _coerce_int(current.get(name, 0), name)
        if value <= 0:
            hint = ""
            if name in ("model_total_window", "output_reserve_tokens"):
                hint = "（该值暂无公认默认值，必须按实测填写；【需确认】）"
            raise ConfigError(f"{name} 必须是正整数，当前 {value}{hint}")
        current[name] = value

    current["fixed_inject_tokens_reserved"] = _coerce_int(
        current.get("fixed_inject_tokens_reserved", 0), "fixed_inject_tokens_reserved")
    if current["fixed_inject_tokens_reserved"] < 0:
        raise ConfigError("fixed_inject_tokens_reserved 不得为负")

    current["disk_warn_free_bytes"] = _coerce_int(
        current.get("disk_warn_free_bytes", 0), "disk_warn_free_bytes")
    if current["disk_warn_free_bytes"] <= 0:
        warnings.append("disk_warn_free_bytes 未设置（<=0）：磁盘余量告警已关闭")

    # 4) 水位关系
    if current["retain_tokens"] >= current["evict_trigger_tokens"]:
        raise ConfigError(
            f"必须满足 retain_tokens < evict_trigger_tokens，"
            f"当前 retain={current['retain_tokens']} trigger={current['evict_trigger_tokens']}")

    # 5) 窗口不等式
    need = (current["evict_trigger_tokens"]
            + current["fixed_inject_tokens_reserved"]
            + current["output_reserve_tokens"])
    if need > current["model_total_window"]:
        raise ConfigError(
            f"trigger({current['evict_trigger_tokens']}) + 固定注入预留"
            f"({current['fixed_inject_tokens_reserved']}) + 输出预留"
            f"({current['output_reserve_tokens']}) = {need} 超过模型总窗口"
            f"({current['model_total_window']})")

    # 5b) 群聊独立水位：与私聊互不影响，但同样受整轮边界与模型窗口约束
    if current["group_retain_tokens"] >= current["group_evict_trigger_tokens"]:
        raise ConfigError(
            f"必须满足 group_retain_tokens < group_evict_trigger_tokens，"
            f"当前 group_retain={current['group_retain_tokens']} "
            f"group_evict_trigger={current['group_evict_trigger_tokens']}")
    group_need = (current["group_evict_trigger_tokens"]
                  + current["fixed_inject_tokens_reserved"]
                  + current["output_reserve_tokens"])
    if group_need > current["model_total_window"]:
        raise ConfigError(
            f"group_evict_trigger({current['group_evict_trigger_tokens']}) + 固定注入预留"
            f"({current['fixed_inject_tokens_reserved']}) + 输出预留"
            f"({current['output_reserve_tokens']}) = {group_need} 超过模型总窗口"
            f"({current['model_total_window']})")

    # 6) 布尔与枚举
    for name in ("archive_evict_enabled", "recall_enabled",
                 "dry_run", "cipher_enabled", "lm_enabled",
                 "group_trim_enabled", "auto_recall",
                 "time_first_recall", "conditional_inject", "coverage_index",
                 "cross_session_recall", "group_archive"):
        current[name] = _coerce_bool(current.get(name, False))

    trim_tokens = _coerce_int(current.get("group_trim_tokens", 30000), "group_trim_tokens")
    if trim_tokens <= 0:
        raise ConfigError(f"group_trim_tokens 必须是正整数，当前 {trim_tokens}")
    current["group_trim_tokens"] = trim_tokens
    current["group_archive_whitelist"] = _coerce_group_ids(
        current.get("group_archive_whitelist"))

    # 群聊归档+驱逐只作用于白名单；未列出的群继续只裁剪。
    whitelist = current["group_archive_whitelist"]
    if whitelist and not current["group_archive"]:
        warnings.append("group_archive_whitelist 已配置群号，但 group_archive=false："
                        "名单内的群不会归档、驱逐，也不会参与群聊上下文裁剪")
    if current.get("cross_session_recall") and (
            not current["group_archive"] or not whitelist):
        warnings.append("cross_session_recall=true 但群聊归档未启用或"
                        " group_archive_whitelist 为空："
                        "群里没有可查的内容，跨会话召回实际上不会生效")
    elif current["group_archive"] and not whitelist:
        warnings.append("group_archive=true 但 group_archive_whitelist 为空："
                        "所有群仍只裁剪上下文，不参与归档+驱逐")

    if current["auto_recall"] and not current["lm_enabled"]:
        warnings.append("auto_recall=true 但 lm_enabled=false：将只用本地检索做自动召回")

    if current["cipher_enabled"]:
        raise ConfigError("cipher_enabled=True 但加密方式【需确认】；确认前只允许 False")

    mode = str(current.get("inject_mode") or "shadow").strip().lower()
    if mode not in _INJECT_MODES:
        raise ConfigError(f"inject_mode 必须是 {_INJECT_MODES} 之一，收到 {mode!r}")
    current["inject_mode"] = mode

    # LivingMemory 外部 API
    base = str(current.get("lm_base_url") or "").strip()
    if base and not (base.startswith("http://") or base.startswith("https://")):
        raise ConfigError(f"lm_base_url 必须是 http(s) 地址：{base!r}")
    current["lm_base_url"] = base or "http://127.0.0.1:7801/page/external"
    current["lm_api_key"] = str(current.get("lm_api_key") or "").strip()
    if not current["lm_api_key"]:
        # 允许用环境变量注入，避免密钥写进配置文件后被备份/截图带走
        current["lm_api_key"] = os.environ.get("ARCHIVE_LM_API_KEY", "").strip()
        if current["lm_api_key"]:
            warnings.append("lm_api_key 来自环境变量 ARCHIVE_LM_API_KEY")
    for name in ("lm_top_k", "lm_time_window_min", "lm_timeout_ms"):
        value = _coerce_int(current.get(name, 0), name)
        if value <= 0:
            raise ConfigError(f"{name} 必须是正整数，当前 {value}")
        current[name] = value
    if current["lm_top_k"] > 20:
        raise ConfigError("lm_top_k 不得超过 20（LivingMemory 接口上限）")
    if current["lm_enabled"] and not current["lm_api_key"]:
        warnings.append("lm_enabled=true 但 lm_api_key 为空：语义召回会每轮失败并降级到本地检索")

    tz_name = str(current.get("tz_name") or TZ_NAME).strip()
    current["tz_name"] = tz_name
    _, tz_warn = resolve_tz(tz_name)
    if tz_warn:
        warnings.append(tz_warn)

    cfg = ArchiveConfig(**current)
    if not cfg.archive_evict_enabled and not cfg.recall_enabled:
        warnings.append("archive_evict_enabled=false 且 recall_enabled=false：插件完全不活动"
                        "（只有 /arch status 等诊断命令仍可用）")
    elif not cfg.archive_evict_enabled:
        warnings.append("archive_evict_enabled=false：归档写入与驱逐已关闭，只剩召回")
    elif not cfg.recall_enabled:
        warnings.append("recall_enabled=false：召回工具与自动召回已关闭，只剩归档与驱逐")
    # 召回需要归档作为数据来源；归档关了只是"不再新增"，历史行仍可查
    if cfg.recall_enabled and not cfg.archive_evict_enabled:
        warnings.append("recall_enabled=true 但 archive_evict_enabled=false："
                        "只能查到历史归档，新对话不会入库")
    return cfg, warnings


def describe(cfg: ArchiveConfig) -> str:
    """一行人类可读摘要，用于 /arch status。"""
    return (
        f"root={cfg.root_dir} prefix={cfg.segment_prefix} "
        f"switches[归档+驱逐={'on' if cfg.archive_evict_enabled else 'off'},"
        f"召回={'on' if cfg.recall_enabled else 'off'}] "
        f"trigger={cfg.evict_trigger_tokens} retain={cfg.retain_tokens} "
        f"window={cfg.model_total_window} out_reserve={cfg.output_reserve_tokens} "
        f"recall={cfg.recall_max_items}条/{cfg.recall_max_chars}字符 "
        f"inject={cfg.inject_mode} dry_run={cfg.dry_run} "
        f"group[trim={'on' if cfg.group_trim_enabled else 'off'}"
        f"/{cfg.group_trim_tokens},"
        f"archive_evict={'on' if cfg.group_archive else 'off'}:"
        f"{','.join(cfg.group_archive_whitelist) or '-'},"
        f"trigger={cfg.group_evict_trigger_tokens},retain={cfg.group_retain_tokens}] "
        f"auto_recall={'on' if cfg.auto_recall else 'off'} "
        f"lm={cfg.lm_enabled}{'(key已配)' if cfg.lm_api_key else '(无key)'} "
        f"cipher={cfg.cipher_enabled}"
    )
