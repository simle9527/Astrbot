# -*- coding: utf-8 -*-
"""文本清洗：剥离 AstrBot 注入到消息里的非用户内容。

为什么必须做：
  AstrBot 会把 `<system_reminder>Current datetime: ...</system_reminder>`、`[背景信息] ...`
  拼进用户消息。这些块每次不同（时间一直在变），若原样入档会导致：
    1) 归档里混入非用户原文（实测 1232/2763 行被污染）；
    2) 同一句话因为时间戳不同而算出不同的 turn_id，认领幂等失效 → 重复行膨胀。
"""
from __future__ import annotations

import re

_SYSTEM_REMINDER = re.compile(r"<system_reminder>.*?</system_reminder>", re.S | re.I)
_BG_INFO = re.compile(r"\[背景信息\][\s\S]*$")
_EXTRA_TAG = re.compile(r"</?system_reminder>", re.I)


def strip_injected(text: str) -> str:
    """移除注入块，返回用户/模型真正说过的内容。"""
    if not text:
        return ""
    out = _SYSTEM_REMINDER.sub("", text)
    out = _BG_INFO.sub("", out)
    out = _EXTRA_TAG.sub("", out)
    # 折叠剥离后留下的多余空白
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def looks_injected(text: str) -> bool:
    """是否含注入痕迹（用于清洗历史脏数据）。"""
    if not text:
        return False
    return bool(_SYSTEM_REMINDER.search(text) or _BG_INFO.search(text))


def looks_like_repr(text: str) -> bool:
    """旧版本曾把多模态块用 str() 存成 Python repr，如 [{'type': 'text', ...}]。"""
    if not text:
        return False
    head = text[:40]
    return head.startswith("[{'type'") or head.startswith('[{"type"')
