# -*- coding: utf-8 -*-
"""归档 / 驱逐 / 召回 —— P0 核心包。

模块：
    config  : 不可变配置对象 + 校验（失败抛 ConfigError，调用方保留旧对象）
    catalog : 根目录 catalog.sqlite（manifest / 闸门 / 告警 / 变更日志 / 指标）
    store   : 归档段写入（落盘 -> 单条 content_hash 读回校验 -> verified）+ 启动恢复
    probe   : 环境能力探测（SQLite 编译选项 / tzdata / 根目录写权限 / AstrBot 钩子【需确认】）
"""
__all__ = ["config", "catalog", "store", "probe"]
