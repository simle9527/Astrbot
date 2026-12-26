# -*- coding: utf-8 -*-
"""AstrBot 旁挂式插件：原文归档 / 上下文驱逐 / 按需召回。

已按 AstrBot 4.29.4 核实的接口：
  * 插件基类  astrbot.api.star.Star；注册装饰器 register(name, author, desc, version, repo)
  * 构造签名  __init__(self, context: Context, config: AstrBotConfig | None = None)
  * 消息事件  @filter.event_message_type(EventMessageType.ALL)  -> (event)
  * 请求前    @filter.on_llm_request()  -> (event, req: ProviderRequest)
              req.contexts 即 json.loads(conv.history)，元素 {"role","content"}，可整体替换；
              req.prompt 是当前消息，req.system_prompt 是系统提示——两者本插件都不动。
  * 响应后    @filter.on_llm_response() -> (event, resp: LLMResponse)
              resp.usage: TokenUsage(input_other / input_cached / output)，可能为 None
  * 发送后    @filter.after_message_sent() -> (event, *args)
  * 事件属性  get_platform_name() / get_sender_id() / get_group_id() / get_message_type()
              is_admin() / get_extra() ；MessageType.FRIEND_MESSAGE 表示私聊
  * 命令      @filter.command("arch")；管理员用 @permission_type(PermissionType.ADMIN)

本插件只改 req.contexts（且在 inject_mode=replace 时才改），不触碰 AstrBot 的会话存储。
"""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType, PermissionType, permission_type
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register

try:  # 作为普通包导入（测试）时走绝对导入
    from .core import catalog as cat
    from .core import view as view_mod
    from .core.config import ConfigError, describe, validate_config
    from .core.evict import evict_if_needed
    from .core.probe import format_report, probe_environment
    from .core.recall import recall_segments
    from .core.store import (archive_turns, group_scope, is_group_key,
                             make_archive_id, make_session_key, recover_pending)
    from .core.textclean import strip_injected
except ImportError:  # pragma: no cover
    from core import catalog as cat
    from core import view as view_mod
    from core.config import ConfigError, describe, validate_config
    from core.evict import evict_if_needed
    from core.probe import format_report, probe_environment
    from core.recall import recall_segments
    from core.store import (archive_turns, group_scope, is_group_key,
                            make_archive_id, make_session_key, recover_pending)
    from core.textclean import strip_injected

PLUGIN_NAME = "astrbot_plugin_archive_evict"
_GROUP_HISTORY_USER = "__group_history__"


@register(PLUGIN_NAME, "YG",
          "原文按月分段只追加归档；按 token 水位驱逐最旧整轮的上下文视图；按会话键按需召回原文。",
          "0.3.1", "")
class ArchiveEvictPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._cfg = None
        self._warnings: list[str] = []
        self._pending: dict[str, dict] = {}      # 一轮内的 usage/文本累积
        self.cache = view_mod.ViewCache(None)

        raw = dict(self.config) if hasattr(self.config, "keys") else {}
        self._load_config(raw, actor="startup")

        if self._cfg is not None:
            try:
                if not self._cfg.catalog_path.exists():
                    cat.init_catalog(self._cfg)
                self.cache = view_mod.ViewCache(self._cfg)
                res = recover_pending(self._cfg)
                if res["scanned"]:
                    logger.warning("[archive_evict] 启动恢复：扫描 %d 条，恢复 %d 条，仍失败 %d 条",
                                   res["scanned"], len(res["recovered"]),
                                   len(res["still_failed"]))
            except Exception as exc:
                logger.error("[archive_evict] 初始化失败：%r", exc)

    # ------------------------------------------------------------ 配置
    def _archive_root_dir(self) -> Path:
        """归档固定存于 data/plugin_data/astrbot_plugin_archive_evict，不写入任意路径。"""
        return StarTools.get_data_dir(PLUGIN_NAME)

    def _load_config(self, raw: dict, actor: str = "unknown") -> bool:
        try:
            clean = dict(raw)
            requested = clean.pop("root_dir", None)
            clean["root_dir"] = str(self._archive_root_dir())
            cfg, warnings = validate_config(clean, base=self._cfg)
            if requested and Path(str(requested)) != cfg.root_dir:
                warnings.append(
                    "归档目录固定为 data/plugin_data/astrbot_plugin_archive_evict，"
                    "已忽略外部 root_dir")
            self._cfg, self._warnings = cfg, warnings
            for w in warnings:
                logger.warning("[archive_evict] 配置告警：%s", w)
            return True
        except ConfigError as exc:
            logger.error("[archive_evict] 配置校验失败，保留旧配置：%s", exc)
            self._warnings.append(str(exc))
            if self._cfg is not None:
                try:
                    cat.log_config_change(self._cfg, actor, "batch", "-", "-",
                                          "rejected", str(exc))
                except Exception:
                    pass
            return False

    # ------------------------------------------------------------ 会话键
    def _session_key(self, event: AstrMessageEvent) -> str:
        platform = event.get_platform_name() or "unknown"
        user_id = event.get_sender_id() or "unknown"
        group_id = event.get_group_id() or ""
        return make_session_key(platform, user_id, group_id or None)

    def _archive_disabled(self, event: AstrMessageEvent) -> bool:
        """写路径是否跳过：「归档+驱逐」开关关闭，或群聊不在归档+驱逐白名单。

        名单内的群归档并按群水位驱逐，不参与普通群聊裁剪；名单外只裁剪、不写归档。
        """
        cfg = self._cfg
        if cfg is None or not cfg.archive_evict_enabled:
            return True
        if not is_group_key(self._session_key(event)):
            return False
        return not (cfg.group_archive and self._is_group_archive_target(event))

    def _is_group_archive_target(self, event: AstrMessageEvent) -> bool:
        """群号是否在归档+驱逐白名单中（仅判定分流类型，不判定开关）。"""
        cfg = self._cfg
        if cfg is None:
            return False
        group_id = getattr(event, "get_group_id", lambda: "")()
        return str(group_id or "").strip() in cfg.group_archive_whitelist

    def _inject_disabled(self, event: AstrMessageEvent) -> bool:
        """私聊专用注入路径不处理群聊；名单群的视图替换由群驱逐分支接管。"""
        cfg = self._cfg
        if cfg is None or not cfg.archive_evict_enabled:
            return True
        return is_group_key(self._session_key(event))

    def _cache_key(self, key: str) -> str:
        """群聊视图整群同键；私聊沿用完整会话键，避免跨成员读到陈旧缓存。"""
        return group_scope(key) if is_group_key(key) else key

    def _invalidate_view(self, key: str) -> None:
        self.cache.invalidate(key)
        if is_group_key(key):
            self.cache.invalidate(group_scope(key))

    def _recall_disabled(self, key: str) -> bool:
        """召回是否跳过：召回开关关闭，或这是群聊（群聊不做群内召回）。"""
        cfg = self._cfg
        if cfg is None or not cfg.recall_enabled:
            return True
        return is_group_key(key)

    def _turn_id(self, event: AstrMessageEvent) -> str:
        obj = getattr(event, "message_obj", None)
        mid = getattr(obj, "message_id", None)
        if mid:
            return str(mid)
        # 不能用内置 hash()：PYTHONHASHSEED 每个进程不同，重启后同一消息会算出不同 id，
        # 造成归档重复行。改用稳定摘要。
        seed = f"{event.unified_msg_origin}|{(event.message_str or '')[:64]}"
        return "msg-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]

    # ------------------------------------------------------------ 写路径：用户消息
    @filter.event_message_type(EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        if self._archive_disabled(event):
            return
        text = event.message_str or ""
        if not text.strip():
            # 非文本事件（表情/图片/通知）在 message_str 上为空，归档它们只会制造噪声行
            return
        try:
            key = self._session_key(event)
            turn_id = self._turn_id(event)
            res = archive_turns(self._cfg, key, [{
                "turn_id": turn_id, "seq": 0, "role": "user",
                "content": text,
                "ts_utc": _now(), "source": "user_message",
            }])
            if res["failed"]:
                logger.error("[archive_evict] 用户消息归档校验失败：%s", res["failed"])
            else:
                self._upsert_live(key, [{
                    "turn_id": turn_id, "seq": 0, "role": "user",
                    "content": text, "ts_utc": _now_iso(),
                    "archive_id": make_archive_id(key, turn_id, 0),
                    "tokens": None, "token_source": "estimate",
                }])
                self._invalidate_view(key)
        except Exception as exc:
            logger.error("[archive_evict] 归档用户消息失败：%r", exc)

    # ------------------------------------------------------------ 写路径：模型回复
    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if self._cfg is None or not self._cfg.archive_evict_enabled:
            return                       # 用量统计属于驱逐子系统的度量，跟着它一起关
        try:
            usage = getattr(resp, "usage", None)
            slot = self._pending.setdefault(self._pending_key(event),
                                            {"in": 0, "cached": 0, "out": 0, "text": ""})
            if usage is not None:
                io = int(getattr(usage, "input_other", 0) or 0)
                ic = int(getattr(usage, "input_cached", 0) or 0)
                ou = int(getattr(usage, "output", 0) or 0)
                slot["in"] += io
                slot["cached"] += ic
                slot["out"] += ou
                self._record_llm_usage(event, io, ic, ou,
                                       getattr(resp, "model", None))
            else:
                slot["missing"] = slot.get("missing", 0) + 1
                logger.debug("[archive_evict] 本次响应未携带 usage")
            text = getattr(resp, "completion_text", "") or ""
            if text.strip():
                slot["text"] = text
            if len(self._pending) > 256:                     # 防泄漏
                self._pending.pop(next(iter(self._pending)))
        except Exception as exc:
            logger.error("[archive_evict] 记录 usage 失败：%r", exc)

    @filter.after_message_sent()
    async def on_after_message_sent(self, event: AstrMessageEvent, *args):
        if self._archive_disabled(event):
            return
        slot = self._pending.pop(self._pending_key(event), None)
        if not slot or not (slot.get("text") or "").strip():
            return
        try:
            key = self._session_key(event)
            turn_id = self._turn_id(event)
            tokens = slot["in"] + slot["cached"] + slot["out"]
            ts = _now_iso()
            res = archive_turns(self._cfg, key, [{
                "turn_id": turn_id, "seq": 1, "role": "assistant",
                "content": slot["text"], "ts_utc": ts, "source": "assistant_message",
                "usage_tokens": tokens if tokens > 0 else None,
            }])
            if res["failed"]:
                logger.error("[archive_evict] 回复归档校验失败：%s", res["failed"])
            else:
                self._upsert_live(key, [{
                    "turn_id": turn_id, "seq": 1, "role": "assistant",
                    "content": slot["text"], "ts_utc": ts,
                    "archive_id": make_archive_id(key, turn_id, 1),
                    # 视图权重用内容估算；usage 只作为消耗指标，不参与预算
                    "tokens": None, "token_source": "estimate",
                }])
                self._invalidate_view(key)
        except Exception as exc:
            logger.error("[archive_evict] 归档回复失败：%r", exc)

    # ------------------------------------------------------------ 请求前：驱逐 + 注入
    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        cfg = self._cfg
        if cfg is None:
            return

        # 群聊分流：白名单群走归档+驱逐（独立水位）；其余群只做普通上下文裁剪。
        group_key = self._session_key(event)
        if is_group_key(group_key):
            if not self._is_group_archive_target(event):
                if cfg.archive_evict_enabled and cfg.group_trim_enabled:
                    self._apply_trim(cfg, group_key, req)
                return
            if not (cfg.archive_evict_enabled and cfg.group_archive):
                return                      # 名单群开关关闭：不归档、不驱逐、不裁剪

        want_recall = (not is_group_key(group_key)
                       and cfg.recall_enabled and cfg.auto_recall)
        do_evict = cfg.archive_evict_enabled and cfg.inject_mode != "off"
        if not do_evict and not want_recall:
            return
        try:
            key = group_key
            if do_evict:
                cache_key = self._cache_key(key)
                view = self.cache.get(cache_key)

                # 覆盖不足就认领平台历史（幂等：turn_id 由 会话+角色+内容 派生）。
                # 每个会话只做一次：否则驱逐后 live 变少，每轮都会重新认领 1700+ 条，
                # 每轮多花几百毫秒且毫无意义（新消息已由 on_message 实时归档）。
                ctx_now = len(getattr(req, "contexts", []) or [])
                adopt_flag = "adopt_done:" + cache_key
                if (not cat.get_env(cfg, adopt_flag)) and ctx_now \
                        and len(view["live"]) < ctx_now * 0.9:
                    self._adopt_history(key, req)
                    cat.set_env(cfg, adopt_flag, cat.iso_utc())
                    # 必须失效缓存：upsert_live 只写库，缓存里还是认领前的旧视图，
                    # 不失效就会拿着 22 条去和 1768 条比，守卫必然拦下（实测踩过）
                    self._invalidate_view(key)
                    view = self.cache.get(cache_key)

                history = [{
                    # session_key 必须带上：群聊视图是整群聚合的，
                    # 每行属于不同用户键，驱逐/校验都得用行自己的键
                    "session_key": t.get("session_key") or key,
                    "turn_id": t["turn_id"], "seq": t["seq"], "archive_id": t["archive_id"],
                    "ts_utc": t["ts_utc"], "role": t["role"], "content": t["content"],
                    "tokens": t["tokens"], "token_source": t["token_source"],
                } for t in view["live"]]

                res = evict_if_needed(cfg, key, history)
                if res.get("evicted"):
                    self._invalidate_view(key)
                    view = self.cache.get(cache_key)

                new_contexts = view_mod.build_contexts(cfg, view)
                # 当前这句已经被 on_message 归档进视图了，而 AstrBot 还会单独再把
                # req.prompt 追加一次 → 模型会看到同一句两遍（连标点都一样）。
                # 渲染后把尾部这一条去掉，只让 prompt 负责"当前这句话"。
                new_contexts = _drop_trailing_prompt(new_contexts, req)
                ctx_before = len(getattr(req, "contexts", []) or [])
                if cfg.inject_mode == "replace":
                    # 守卫只在"这个会话还没认领过平台历史"时生效。
                    # 认领过 = 归档已覆盖全部历史，此后的"视图变小"是驱逐的有意结果，
                    # 不是丢消息；再按长度拦就会死锁（实测：驱逐后 375 < 1770/2 被拦）。
                    covered = bool(cat.get_env(cfg, adopt_flag))
                    if not covered and len(new_contexts) < ctx_before // 2:
                        logger.warning(
                            "[archive_evict] 视图(%d)远短于平台历史(%d)，本轮不改写，记 HISTORY_NOT_COVERED",
                            len(new_contexts), ctx_before)
                        cat.log_alarm(cfg, "HISTORY_NOT_COVERED",
                                      f"view={len(new_contexts)} ctx={ctx_before}", key)
                        self._note_request(cfg, key, "context_replace_skipped", ctx_before,
                                           len(new_contexts), 0)
                    else:
                        req.contexts = new_contexts
                        logger.debug("[archive_evict] contexts 已替换：%d 条，标签 %d 条",
                                     len(new_contexts), len(view["labels"]))
                        self._note_request(cfg, key, "context_replaced", ctx_before,
                                           len(new_contexts), 1)
                elif cfg.inject_mode == "shadow":
                    logger.info("[archive_evict][shadow] live=%d tokens=%d labels=%d "
                                "platform_ctx=%d -> view_ctx=%d tokens_before=%d after=%d",
                                len(view["live"]), view["live_tokens"], len(view["labels"]),
                                ctx_before, len(new_contexts),
                                res.get("tokens_before", -1), res.get("tokens_after", -1))
                    self._note_request(cfg, key, "context_shadow", ctx_before,
                                       len(new_contexts), 0)

            # 召回独立于归档+驱逐：即使上面整段关了，自动召回照常工作
            if want_recall:
                await self._inject_auto_recall(cfg, key, req)
        except Exception as exc:
            logger.error("[archive_evict] 请求前处理失败，放弃注入：%r", exc)

    # ------------------------------------------------------------ 命令
    @filter.llm_tool(name="archive_recall")
    async def archive_recall(self, event: AstrMessageEvent, query: str = "",
                             time_hint: str = ""):
        """从长期归档中取回更早对话的逐字原文（不是摘要）。

        当你从记忆里想起某件事但需要原话/准确措辞时使用；
        当上下文里出现 [archive_id | 时间范围 | 主题 | 条数] 这样的归档标签时也应使用。

        Args:
            query(string): 关键词，2 个字以上即可；不确定关键词时可以留空，只给时间
            time_hint(string): 可选日期，支持 2026-11-14 / 11-14 / 11月2号 / 昨天 / 前天；
                              留空表示不限时间。用户提到具体日期时一定要传这个参数。
        """
        cfg = self._cfg
        if cfg is None or not cfg.recall_enabled:
            return "召回功能未启用（recall_enabled=false）。"
        key = self._session_key(event)
        if self._recall_disabled(key):
            return "本群不启用归档召回（群聊记忆由 LivingMemory 负责）。"
        ts_from, ts_to = _parse_day_hint(time_hint)
        if not (query or "").strip() and ts_from is None:
            return "请至少给一个关键词，或给一个日期（如 11月2号 / 11-02 / 昨天）。"
        try:
            # 先纯本地检索：LM 每轮已经自动注入过摘要，这里再调一次就是同一轮查两遍
            res = await recall_segments(cfg, key, query=(query or "").strip(),
                                        ts_from=ts_from, ts_to=ts_to, use_lm=False)
            if not res["items"] and cfg.lm_enabled:
                # 本地无果才回落语义：此时 LM 那一次调用是"补漏"，不是重复
                res = await recall_segments(cfg, key, query=(query or "").strip(),
                                            ts_from=ts_from, ts_to=ts_to, use_lm=True)
        except Exception as exc:
            logger.error("[archive_evict] archive_recall 失败：%r", exc)
            return "归档检索出错。"
        if not res["items"]:
            return "归档里没有找到相关原文。"
        tail = f"\n（另有 {res['skipped']} 条因长度上限未返回）" if res["truncated"] else ""
        # 时间模式截断时给续翻入口：拿最后一条的时刻当下一次 time_hint，
        # 就能一条条往后翻（模型抱怨过"得花好几轮还翻不到"）。
        if res["truncated"] and ts_from is not None and res["items"]:
            last_ts = str(res["items"][-1].get("ts_cst") or "")[:16]
            if last_ts:
                tail += (f"\n【续翻】该时段还有更多；下次传 time_hint=\"{last_ts}\""
                         f" 可从这之后接着取。")
        return res["text"] + tail

    @filter.command("arch")
    async def cmd_arch(self, event: AstrMessageEvent):
        parts = (event.message_str or "").strip().split(maxsplit=2)
        action = parts[1].lower() if len(parts) > 1 else "status"
        rest = parts[2] if len(parts) > 2 else ""
        if action == "probe":
            return self._cmd_probe()
        if action == "usage":
            return self._cmd_usage(rest)
        if action == "recall":
            return await self._cmd_recall(event, rest)
        if action in ("evict", "set"):
            if not event.is_admin():
                return "该子命令仅管理员可用。"
            return (self._cmd_evict(event) if action == "evict"
                    else self._cmd_set(event, rest))
        return self._cmd_status(event)

    def _cmd_status(self, event: AstrMessageEvent) -> str:
        if self._cfg is None:
            return "配置未就绪：" + "；".join(self._warnings or ["未知原因"])
        key = self._session_key(event)
        v = view_mod.load_view(self._cfg, key)
        gates = cat.gate_state(self._cfg, key)
        ok, detail = cat.write_probe(self._cfg.root_dir)
        return "\n".join([
            describe(self._cfg),
            f"会话键：{key}",
            f"根目录可写：{ok}（{detail}）",
            f"上下文视图：live {len(v['live'])} 轮 / {v['live_tokens']} tokens，"
            f"标签 {len(v['labels'])} 条，已驱逐 {v['evicted_tokens']} tokens",
            f"驱逐闸门：{'阻塞 ' + str(gates) if gates else '正常'}",
        ])

    def _cmd_probe(self) -> str:
        if self._cfg is None:
            return "配置未就绪"
        return format_report(self._cfg, probe_environment(self._cfg))

    def _cmd_usage(self, rest: str = "") -> str:
        """展示服务商回报的真实用量：这是唯一可信的窗口证据。"""
        cfg = self._cfg
        if cfg is None:
            return "配置未就绪"
        want_peak = rest.strip().lower().startswith("peak")
        conn = cat.open_catalog(cfg)
        try:
            total = conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0]
            if not total:
                return ("还没有任何 usage 记录。\n"
                        "说明这一轮之后还没发生过模型调用，或者 provider 未回传 usage。")
            if want_peak:
                row = conn.execute(
                    "SELECT event_utc, session_key, input_other, input_cached, output, total"
                    " FROM llm_usage ORDER BY total DESC LIMIT 1").fetchone()
                inp = (row[2] or 0) + (row[3] or 0)
                return ("历史峰值（单次调用）\n"
                        f"  时间   {_cst_of(cfg, row[0])}\n"
                        f"  会话   {row[1]}\n"
                        f"  输入   {inp:,}（其中缓存命中 {row[3]:,}）\n"
                        f"  输出   {row[4]:,}\n"
                        f"  合计   {row[5]:,}\n"
                        f"这一条就是窗口下界：能成功发出 {inp:,} 输入，"
                        f"说明窗口至少这么大。")
            rows = conn.execute(
                "SELECT event_utc, input_other, input_cached, output, total"
                " FROM llm_usage ORDER BY id DESC LIMIT 5").fetchall()
            agg = conn.execute(
                "SELECT MAX(input_other+input_cached), AVG(input_other+input_cached),"
                " SUM(input_cached), SUM(input_other+input_cached) FROM llm_usage").fetchone()
            hit = (agg[2] / agg[3] * 100) if agg[3] else 0.0
            lines = [f"最近 {len(rows)} 次调用（共记录 {total} 次，时间为 CST）"]
            for r in rows:
                inp = (r[1] or 0) + (r[2] or 0)
                ratio = (r[2] / inp * 100) if inp else 0.0
                lines.append(f"  {_cst_of(cfg, r[0])}  输入 {inp:,}（缓存 {ratio:.0f}%）"
                             f"  输出 {r[3]:,}")
            lines.append("")
            lines.append(f"输入峰值 {agg[0]:,} | 平均 {agg[1]:,.0f} | 缓存命中率 {hit:.1f}%")
            return "\n".join(lines)
        finally:
            conn.close()

    async def _cmd_recall(self, event: AstrMessageEvent, rest: str) -> str:
        if self._cfg is None:
            return "配置未就绪"
        if not self._cfg.recall_enabled:
            return "召回功能未启用（recall_enabled=false）。"
        key = self._session_key(event)
        if rest.startswith("id:"):
            res = await recall_segments(self._cfg, key, archive_ids=[rest[3:].strip()])
        elif rest.strip():
            res = await recall_segments(self._cfg, key, query=rest.strip(), use_lm=False)
            if not res["items"] and self._cfg.lm_enabled:
                res = await recall_segments(self._cfg, key, query=rest.strip(), use_lm=True)
        else:
            return "用法：/arch recall <关键词> 或 /arch recall id:<archive_id>"
        if not res["items"]:
            return f"未召回到内容（backend={res['backend']}）"
        tail = f"  [已截断 {res['skipped']} 条]" if res["truncated"] else ""
        return (res["text"] + tail +
                f"\n\n（{res['used_chars']}/{self._cfg.recall_max_chars} 字符，"
                f"backend={res['backend']}）")

    def _cmd_evict(self, event: AstrMessageEvent) -> str:
        key = self._session_key(event)
        res = evict_if_needed(self._cfg, key)
        if res.get("evicted"):
            self._invalidate_view(key)
        return (f"驱逐={'是' if res['evicted'] else '否'}（dry_run={res['dry_run']}）"
                f"  {res['tokens_before']} -> {res['tokens_after']} tokens"
                f"  轮次={len(res['picked'])}  告警={[a['code'] for a in res['alarms']] or '无'}")

    def _cmd_set(self, event: AstrMessageEvent, rest: str) -> str:
        pair = rest.split(maxsplit=1)
        if len(pair) != 2:
            return "用法：/arch set <配置键> <值>"
        key, value = pair[0].strip(), pair[1].strip()
        if key == "root_dir":
            return ("归档目录固定为 data/plugin_data/astrbot_plugin_archive_evict，"
                    "不支持自定义外部路径。")
        old = getattr(self._cfg, key, "<未配置>")
        raw = dict(self.config) if hasattr(self.config, "keys") else {}
        raw[key] = value
        if not self._load_config(raw, actor=event.get_sender_id()):
            return f"配置被拒绝，保留旧值：{self._warnings[-1]}"
        try:
            self.cache = view_mod.ViewCache(self._cfg)
            # 把新值同步回 AstrBot 的配置对象，否则 save_config 写的还是旧值
            if hasattr(self.config, "update"):
                self.config.update({key: getattr(self._cfg, key, value)})
            cat.log_config_change(self._cfg, event.get_sender_id(), key, old, value, "applied")
            if hasattr(self.config, "save_config"):
                try:
                    self.config.save_config()
                except Exception as exc:
                    logger.warning("[archive_evict] 配置已生效但写盘失败：%r", exc)
        except Exception as exc:
            logger.error("[archive_evict] 记录配置变更失败：%r", exc)
        return f"已更新 {key}：{old} -> {getattr(self._cfg, key, value)}（记入 config_change_log）"

    # ------------------------------------------------------------ 内部
    # ------------------------------------------------------------ 自动召回（三层增强）
    def _coverage_block(self, cfg, key: str, days: int = 14) -> str:
        """生成"归档覆盖索引"：最近 N 天哪些天有记录、各多少轮。

        目的不是给答案，而是让模型知道库里**有什么**——避免它把"我没印象"
        说成"那几天没有"。带 5 分钟内存缓存，避免每轮扫库。
        """
        import time as _time
        cache = getattr(self, "_cov_cache", None)
        now = _time.time()
        if cache and cache.get("key") == key and now - cache.get("ts", 0) < 300:
            return cache.get("text", "")

        text = ""
        try:
            from datetime import datetime as _dt, timedelta as _td, timezone as _tz
            today = _dt.now(_tz(_td(hours=8))).date()
            cutoff = (today - _td(days=days - 1)).isoformat()
            months = sorted({today.strftime("%Y-%m"),
                             (today - _td(days=days - 1)).strftime("%Y-%m")})
            counts: dict[str, int] = {}
            for month in months:
                seg = cfg.root_dir / f"{cfg.segment_prefix}_{month}.sqlite"
                if not seg.exists():
                    continue
                import sqlite3
                conn = sqlite3.connect(f"file:{seg.as_posix()}?mode=ro", uri=True)
                try:
                    for d, n in conn.execute(
                            "SELECT substr(ts_cst,1,10), COUNT(*) FROM turns"
                            " WHERE session_key=? AND source<>'quarantined'"
                            "   AND ts_cst>=? GROUP BY 1 ORDER BY 1", (key, cutoff)):
                        counts[d] = counts.get(d, 0) + n
                except sqlite3.Error:
                    continue
                finally:
                    conn.close()
            if counts:
                parts = [f"{d[5:]}({n})" for d, n in sorted(counts.items())]
                text = ("[归档覆盖] 近%d天有记录：%s｜无记录的日子未列出"
                        % (days, " ".join(parts)))
        except Exception as exc:
            logger.debug("[archive_evict] 覆盖索引生成失败：%r", exc)

        self._cov_cache = {"key": key, "ts": now, "text": text}
        return text

    async def _inject_auto_recall(self, cfg, key: str, req: ProviderRequest) -> None:
        """auto_recall=true 时：程序自己检索并把原文注入，不经过模型判断。

        三层增强（各有独立开关）：
          * coverage_index    —— 每轮附一小段"哪天有记录"，治"我不知道库里有什么"
          * time_first_recall —— 话里带日期就直接按那天取原文，命中率 100%
          * conditional_inject—— 只有出现回忆词/日期才检索，闲聊不注入

        注入走 req.extra_user_content_parts（mark_as_temp）：不写对话历史、
        不改 system_prompt，因此不污染归档、也不破坏前缀缓存。
        """
        try:
            if is_group_key(key):
                return                      # 群聊不归档也不召回
            prompt = strip_injected(getattr(req, "prompt", "") or "").strip()
            if len(prompt) < 2 or prompt.startswith("/"):
                return

            blocks: list[str] = []

            # ① 覆盖索引
            if getattr(cfg, "coverage_index", True):
                cov = self._coverage_block(cfg, key)
                if cov:
                    blocks.append(cov)

            # ② 决定要不要检索
            ts_from = ts_to = None
            if getattr(cfg, "time_first_recall", True) and _has_explicit_date(prompt):
                ts_from, ts_to = _parse_day_hint(prompt)
            need = True
            if getattr(cfg, "conditional_inject", True) and ts_from is None:
                need = bool(_RECALL_CUE.search(prompt))

            if need:
                if ts_from is not None:
                    res = await recall_segments(cfg, key, query="", ts_from=ts_from,
                                                ts_to=ts_to, use_lm=False)
                    mode, head = "time", "【归档原文·当日记录】"
                else:
                    # 先按剥出来的关键词做本地检索（最多 3 个候选），
                    # 都不中才交给 LM 做一次语义补漏——避免每轮都调 LM。
                    res, mode, used = None, "semantic", ""
                    for cand in (_query_candidates(prompt) or [prompt]):
                        r = await recall_segments(cfg, key, query=cand, use_lm=False)
                        if r["items"]:
                            res, used = r, cand
                            break
                    if res is None:
                        res = await recall_segments(cfg, key, query=prompt,
                                                    use_lm=bool(cfg.lm_enabled))
                        used = prompt
                    head = "【归档原文·相关片段】"
                    if used and used != prompt:
                        logger.debug("[archive_evict] 检索词由整句收敛为 %r", used)
                if res["items"]:
                    blocks.append(head + "\n" + res["text"])
                    self._note_request(cfg, key, f"auto_recall_inject:{mode}",
                                       len(res["items"]), res["used_chars"], 1)
                    logger.info("[archive_evict] 自动召回(%s%s)注入 %d 条 / %d 字符",
                                mode, f"/{used}" if mode == "semantic" else "",
                                len(res["items"]), res["used_chars"])
                else:
                    self._note_request(cfg, key, f"auto_recall_miss:{mode}", 0, 0, 0)

            if not blocks:
                return
            block = "\n\n".join(blocks)
            try:
                from astrbot.core.agent.message import TextPart
                req.extra_user_content_parts.append(
                    TextPart(text=block).mark_as_temp())
            except Exception as exc:
                # 绝不回退到 system_prompt：召回内容每轮都不同，写进 system_prompt
                # 等于每轮废掉前缀缓存。宁可这轮不注入。
                logger.warning("[archive_evict] 无法使用 extra_user_content_parts，"
                               "本轮跳过自动召回：%r", exc)
                return
            self._note_request(cfg, key, "auto_recall_parts", len(blocks), len(block), 1)
        except Exception as exc:
            logger.error("[archive_evict] 自动召回失败：%r", exc)

    def _record_llm_usage(self, event, input_other: int, input_cached: int,
                          output: int, model=None) -> None:
        """把服务商回报的真实用量落库——这是唯一可信的窗口/费用证据。"""
        try:
            cfg = self._cfg
            if cfg is None:
                return
            key = self._session_key(event)
            conn = cat.open_catalog(cfg)
            try:
                conn.execute(
                    "INSERT INTO llm_usage(event_utc, session_key, turn_id, input_other,"
                    " input_cached, output, total, model) VALUES(?,?,?,?,?,?,?,?)",
                    (cat.iso_utc(), key, self._turn_id(event), input_other, input_cached,
                     output, input_other + input_cached + output,
                     str(model) if model else None))
            finally:
                conn.close()
        except Exception as exc:
            logger.error("[archive_evict] 记录 usage 失败：%r", exc)

    def _apply_trim(self, cfg, key: str, req: ProviderRequest) -> None:
        """群聊 trim：只保留最近 group_trim_tokens 的上下文。

        不归档、不生成标签、不写 evict_log——纯函数式裁剪。
        群聊记忆交给 LivingMemory，AstrBot 的 700 条持久化库留作查询兜底。
        """
        try:
            contexts = list(getattr(req, "contexts", None) or [])
            if not contexts:
                return
            kept, n_kept, tokens = view_mod.trim_contexts(contexts, cfg.group_trim_tokens)
            if n_kept >= len(contexts):
                return                      # 没超阈值，不动
            req.contexts = kept
            self._note_request(cfg, key, "group_trim", len(contexts), n_kept, 1)
            logger.info("[archive_evict] 群聊 trim：%d 条 -> %d 条（约 %d token，上限 %d）",
                        len(contexts), n_kept, tokens, cfg.group_trim_tokens)
        except Exception as exc:
            logger.error("[archive_evict] 群聊 trim 失败：%r", exc)

    def _upsert_live(self, key: str, turns: list[dict]) -> None:
        try:
            if self._cfg is not None:
                view_mod.upsert_live(self._cfg, key, turns)
        except Exception as exc:
            logger.error("[archive_evict] 更新视图失败：%r", exc)

    def _note_request(self, cfg, key: str, note: str, ctx_before: int,
                      ctx_after: int, replaced: int) -> None:
        """把"本轮上下文替换了什么"落成一条指标，供事后核对 replace 是否真的生效。"""
        try:
            conn = cat.open_catalog(cfg)
            try:
                conn.execute(
                    "INSERT INTO usage_metrics(event_utc, session_key, turn_id,"
                    " fixed_inject_tokens, history_tokens, turn_delta_tokens,"
                    " peak_total_tokens, token_source, note) VALUES(?,?,?,?,?,?,?,?,?)",
                    (cat.iso_utc(), key, None, ctx_before, ctx_after, None,
                     ctx_after, "estimate",
                     f"{note}|ctx_before={ctx_before}|ctx_after={ctx_after}"
                     f"|replaced={replaced}"))
            finally:
                conn.close()
        except Exception as exc:
            logger.error("[archive_evict] 记录替换指标失败：%r", exc)

    def _pending_key(self, event: AstrMessageEvent) -> str:
        return f"{event.unified_msg_origin}|{self._turn_id(event)}"

    def _adopt_history(self, key: str, req: ProviderRequest) -> None:
        """把平台已有历史认领进归档（role/text 均来自 req.contexts）。

        turn_id = adopt-<sha1(会话|角色|内容)[:16]>：同一内容重复认领不产生新行，
        因此可以在每次请求前按覆盖率安全重放。

        群聊历史来自多个成员且 req.contexts 不带发送者，统一归到同群的独立历史键，
        不冒充当前发言人，避免被私聊的跨会话召回当成其本人发言。
        """
        try:
            contexts = list(getattr(req, "contexts", None) or [])[-4000:]
            if not contexts:
                return
            owner = (f"{group_scope(key)}|u:{_GROUP_HISTORY_USER}"
                     if is_group_key(key) else key)
            turns, live = [], []
            base_ts = _now()
            n = len(contexts)
            for i, item in enumerate(contexts):
                role = str(item.get("role") or "user")
                if role not in ("user", "assistant"):
                    continue
                text = _blocks_to_text(item.get("content"))
                text = strip_injected(text)          # 去掉 system_reminder / 背景信息
                if not text.strip():
                    continue                       # 空/纯图片块不入档，避免噪声行
                if _LABEL_LINE.match(text.strip()):
                    continue                       # 跳过我们自己注入的归档标签
                digest = hashlib.sha1(
                    f"{owner}\x1f{role}\x1f{text}".encode("utf-8")).hexdigest()[:16]
                turn_id = f"adopt-{digest}"
                ts = cat.iso_utc(_shift_seconds(base_ts, -(n - i) * 60))
                turns.append({"turn_id": turn_id, "seq": 0, "role": role,
                              "content": text, "ts_utc": ts, "source": "adopted"})
                live.append({"turn_id": turn_id, "seq": 0, "role": role,
                             "content": text, "ts_utc": ts,
                             "archive_id": make_archive_id(owner, turn_id, 0),
                             "tokens": None, "token_source": "estimate"})
            if not turns:
                return
            res = archive_turns(self._cfg, owner, turns)
            if res["failed"]:
                logger.error("[archive_evict] 认领历史写入失败：%s", res["failed"])
                return
            view_mod.upsert_live(self._cfg, owner, live)
            logger.info("[archive_evict] 认领平台历史：候选 %d 条（新增 %d / 已存在 %d）",
                        len(turns), len(res["verified"]), len(res["duplicates"]))
        except Exception as exc:
            logger.error("[archive_evict] 认领历史异常：%r", exc)


# ---------------------------------------------------------------- 时间小工具
_DAY_FULL = re.compile(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})")
_DAY_SHORT = re.compile(r"(?<!\d)(\d{1,2})-(\d{1,2})(?!\d)")
_DAY_CN = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")
_DAY_ONLY = re.compile(r"(?<!\d)(\d{1,2})\s*[日号]")
_TIME_HM = re.compile(r"(?<!\d)(\d{1,2})\s*[:：]\s*(\d{2})(?!\d)")
_RELATIVE_DAYS = {"大前天": 3, "前天": 2, "昨天": 1, "昨日": 1, "今天": 0, "今日": 0}
# 回忆词：出现这些词才认为"可能在问旧事"，条件注入据此决定要不要检索
_RECALL_CUE = re.compile(
    r"记得|想起|想不起|忘了|忘记|之前|以前|上次|上回|那天|那次|当天|当时|"
    r"那时候|说过|提过|聊过|讲过|问过|答应过|前面说|刚才说|回顾|复盘|是不是说")
# 剥掉回忆词与虚词后剩下的才是"要找的东西"——整句拿去 LIKE 永远匹配不到
_CUE_STRIP = re.compile(
    r"还记得|记不记得|记得|想起|想不起|忘了|忘记|有没有|之前|以前|上次|上回|"
    r"那天|那次|当天|当时|那时候|说过|提过|聊过|讲过|问过|答应过|回顾|复盘")
_FILLER_SPLIT = re.compile(r"[你我他她它的了吗呢吧啊呀嘛哦嗯是在有和就都也请问帮看"
                           r"这那么些个什么怎么怎一不没要会能可以给对把被让从到]")
# 我们注入过、并被 AstrBot 持久化进会话历史的归档标签；认领时必须跳过，
# 否则下次认领会把标签当成"用户说过的话"再存一遍。
_LABEL_LINE = re.compile(r"^\[\w{32}(?:~\w{32})? \| .* \| \d+条\]$")


def _drop_trailing_prompt(contexts: list[dict], req) -> list[dict]:
    """去掉上下文尾部与当前 prompt 重复的那一条。

    原因：on_message 会把当前用户消息立刻归档，视图里因此已经包含它；
    AstrBot 又会把 req.prompt 单独作为最后一轮发出去，模型就收到两遍。
    """
    try:
        prompt = strip_injected(getattr(req, "prompt", "") or "").strip()
        if not prompt or not contexts:
            return contexts
        last = contexts[-1]
        if str(last.get("role")) != "user":
            return contexts
        text = strip_injected(str(last.get("content") or "")).strip()
        if text == prompt or (text and prompt.startswith(text) and len(text) >= 4):
            return contexts[:-1]
    except Exception:
        return contexts
    return contexts


def _has_explicit_date(text: str) -> bool:
    """是否含"明确的历史日期"（带数字），如 11月2号 / 11-02 / 2026-11-02 / 2号。

    「今天」「昨天」这类相对词在闲聊里太常见（"今天中午吃什么"），
    只在**同时出现回忆词**时才当作时间线索，否则会天天误触发整天召回。
    """
    raw = str(text or "")
    return bool(_DAY_FULL.search(raw) or _DAY_SHORT.search(raw)
                or _DAY_CN.search(raw) or _DAY_ONLY.search(raw))


def _query_candidates(prompt: str, limit: int = 3) -> list[str]:
    """从一句自然语言里抽出可用于检索的关键词。

    实测：把整句丢给 LIKE 是 `content LIKE '%你还记得上次说的插件吗%'`，
    永远匹配不到；剥掉回忆词和虚词后剩下的「插件」才能命中。
    """
    raw = str(prompt or "")
    stripped = _CUE_STRIP.sub(" ", raw)
    chunks: list[str] = []
    for part in _FILLER_SPLIT.split(stripped):
        for piece in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,}", part or ""):
            if piece not in chunks:
                chunks.append(piece)
    chunks.sort(key=len, reverse=True)
    return chunks[:limit]


def _parse_day_hint(text: str):
    """把日期解析成 [当日 00:00, 次日 00:00) 的 UTC 区间。

    支持：2026-11-14 / 11-14 / 11月14号 / 11月14日 / 11月14 / 14号 / 14日 /
         昨天 / 前天 / 大前天。

    中文格式是后补的：实测模型会把「11月2号」当 time_hint 传进来，
    旧版只认连字符，解析失败后整句退化成关键词检索，于是"按天查"直接失效。
    """
    from datetime import datetime, timedelta, timezone

    if not text:
        return None, None
    raw = str(text).strip()
    today = datetime.now(timezone.utc).astimezone(
        timezone(timedelta(hours=8))).date()

    y = mo = d = None
    m = _DAY_FULL.search(raw)
    if m:
        y, mo, d = (int(x) for x in m.groups())
    if y is None:
        m = _DAY_SHORT.search(raw)
        if m:
            mo, d = (int(x) for x in m.groups())
            y = today.year
    if y is None:
        m = _DAY_CN.search(raw)
        if m:
            mo, d = (int(x) for x in m.groups())
            y = today.year
    if y is None:
        for word, delta in _RELATIVE_DAYS.items():
            if word in raw:
                t = today - timedelta(days=delta)
                y, mo, d = t.year, t.month, t.day
                break
    if y is None:
        m = _DAY_ONLY.search(raw)
        if m:
            d, mo, y = int(m.group(1)), today.month, today.year

    if not (y and mo and d):
        return None, None
    try:
        start = datetime(y, mo, d, tzinfo=timezone.utc) - timedelta(hours=8)  # CST 当日 0 点
    except ValueError:
        return None, None

    # 带时刻（11月2号 17:00 / 17:30）→ 从该时刻往后 6 小时，用于"一条条往后翻"
    mt = _TIME_HM.search(raw)
    if mt:
        hh, mm = int(mt.group(1)), int(mt.group(2))
        if 0 <= hh < 24 and 0 <= mm < 60:
            base = start + timedelta(hours=hh, minutes=mm)
            return base, base + timedelta(hours=6)
    return start, start + timedelta(days=1)
    return start, start + timedelta(days=1)


def _cst_of(cfg, iso_utc: str) -> str:
    """把库里的 UTC ISO 串格式化成 CST，便于直接读。"""
    try:
        from .core.config import resolve_tz
    except ImportError:
        from core.config import resolve_tz
    tz, _ = resolve_tz(getattr(cfg, "tz_name", "Asia/Shanghai"))
    return cat.parse_utc(iso_utc).astimezone(tz).strftime("%m-%d %H:%M:%S")


def _blocks_to_text(content) -> str:
    """req.contexts 的 content 可能是 str，也可能是 [{type:text,text:...}, ...] 多模态块。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("text"), str):
                    parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(p for p in parts if p)
    return "" if content is None else str(content)


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return cat.iso_utc(_now())


def _shift_seconds(dt, seconds: int):
    from datetime import timedelta
    return dt + timedelta(seconds=seconds)
