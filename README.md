# 原文归档 · 上下文驱逐 · 按需召回

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.29%2C%20%3C5-4f7cff)](https://github.com/AstrBotDevs/AstrBot)

一个**旁挂式**的 AstrBot 插件：把对话原文按月归档到本地 SQLite，在上下文达到各自的水位时驱逐最旧的整轮，并在需要时按会话键召回逐字原文。

插件不改写 AstrBot 内置的会话历史，不接管对话存储，也不替换系统提示词或当前用户消息。

- 插件标识：`astrbot_plugin_archive_evict`
- 当前版本：`0.3.1`
- 作者：YG
- 仓库：<https://github.com/simle9527/Astrbot>

## 功能

- **原文归档**：在消息事件中把用户消息与助手回复写入按月分段的 SQLite，写入后读回校验。
- **上下文驱逐**：私聊与指定群聊各自按 token 水位运行；达到触发水位后，从上下文视图移出最旧的整轮，替换为带归档标识的标签。
- **按需召回**：通过归档标识、关键词、日期等方式取回逐字原文；默认单次最多 5 条、2000 字符。
- **群聊分流**：名单内的 QQ 群可独立归档与驱逐；名单外的群只做普通上下文裁剪，不归档、不驱逐。
- **只追加归档**：归档段内禁止修改或删除已写入的原文，索引可重建。
- **可选语义召回**：可接入 LivingMemory 的外部检索接口，使用 `aiohttp` 异步请求，不阻塞事件循环；调用失败时自动降级到本地检索。

## 兼容性

- AstrBot：`>=4.29,<5`（已按 4.29.4 的接口核对）
- 声明支持的平台适配器：`aiocqhttp`、`qq_official`、`telegram`
- Python 依赖：仅使用标准库和 AstrBot 自带接口，无额外第三方 Python 依赖

不同模型的实际 token 计数可能与估算值不同。请在配置中按所用模型填写 `model_total_window`、`output_reserve_tokens` 和 `fixed_inject_tokens_reserved`。

## 安装

在 AstrBot 的插件市场搜索 **原文归档 · 上下文驱逐 · 按需召回** 并安装，或将本仓库放到 AstrBot 的 `data/plugins/astrbot_plugin_archive_evict` 目录后重启。

安装后请先在插件配置页检查模型窗口与驱逐水位，再按需要关闭演练模式。
归档文件固定保存在 AstrBot 的 `data/plugin_data/astrbot_plugin_archive_evict/` 目录下（通过 `StarTools.get_data_dir` 获取），不支持自定义外部路径，便于随 AstrBot 数据统一迁移、备份与审计。

## 配置

在 AstrBot 的插件配置页中设置。常用项如下：

| 配置键 | 默认值 | 说明 |
|---|---|---|
| `archive_evict_enabled` | `true` | 私聊及群聊归档、驱逐的总开关 |
| `recall_enabled` | `true` | 私聊召回总开关 |
| `evict_trigger_tokens` | `500000` | 私聊驱逐触发水位 |
| `retain_tokens` | `150000` | 私聊驱逐后的目标保留水位，必须小于触发水位 |
| `model_total_window` | `1000000` | 模型上下文总窗口 |
| `output_reserve_tokens` | `8192` | 输出预留，不能为 0 |
| `group_trim_enabled` | `true` | 对未加入归档名单的群按 token 裁剪普通上下文 |
| `group_trim_tokens` | `30000` | 普通群聊裁剪后保留的 token 上限 |
| `group_archive` | `true` | 群聊归档 + 驱逐开关，仅对白名单内的群生效 |
| `group_archive_whitelist` | `[]` | 参与群聊归档 + 驱逐的纯数字 QQ 群号列表 |
| `group_evict_trigger_tokens` | `500000` | 白名单群聊的驱逐触发水位 |
| `group_retain_tokens` | `150000` | 白名单群聊的目标保留水位 |
| `inject_mode` | `shadow` | 上下文注入模式；首次使用建议保持 `shadow` |
| `dry_run` | `true` | 演练模式；确认日志与归档正常后再关闭 |
| `auto_recall` | `false` | 每轮自动检索并注入原文，不经过模型决定 |
| `lm_enabled` | `false` | 启用 LivingMemory 语义召回；需要另行配置 API 地址与密钥 |

归档为本地明文 SQLite，保存在 `data/plugin_data/astrbot_plugin_archive_evict/` 内，请注意该目录的文件访问权限。

## 命令

| 命令 | 说明 |
|---|---|
| `/arch status` | 查看当前会话水位、上下文视图与闸门状态 |
| `/arch probe` | 探测 FTS5、WAL、时区数据、根目录写权限和剩余空间 |
| `/arch recall <关键词>` | 按关键词召回原文片段 |
| `/arch recall id:<id>` | 按 `archive_id` 精确召回 |
| `/arch evict` | 手动触发一次驱逐（管理员） |
| `/arch set <key> <val>` | 修改配置；越界值会被拒绝并保留旧值（管理员） |

## 数据与安全

- 归档只追加；驱逐只改变提供给模型的上下文视图，不删除归档原文。
- 召回按会话键隔离；白名单群使用独立历史归属，不冒用私聊会话。
- `cipher_enabled` 默认且仅支持 `false`。不要把敏感凭据交给本插件归档。
- LivingMemory 的 API Key 仅用于访问你所配置的本地接口，不会写入日志或归档。

## 问题反馈

如遇安装、配置或兼容性问题，请在 [Issues](https://github.com/simle9527/Astrbot/issues) 中附上 AstrBot 版本、所用平台适配器及脱敏后的日志。
