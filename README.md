# agv-title

将 [oil-codex-title](https://github.com/oil-oil/oil-codex-title) 移植到 **Google Antigravity (AGV)** 的插件与工具集。

每轮对话结束后，通过 Antigravity 的 `Stop` Hook 在后台读取当前会话 `transcript.jsonl` 的最近 3～5 轮内容，由独立轻量模型判断是否更新会话标题，并统一采用 **「类别 emoji + 对象｜目标」** 格式。

## 命名效果示例

| 原来的标题 | 更容易找回的标题 |
| --- | --- |
| Porting Oil-Codex-Title To AGV | 🧩 agv-title｜Antigravity 移植 |
| 确认注册功能 | 🧩 支付回调｜重复发货修复 |
| 讨论视频标题 | 🎬 图像模型评测｜视频策划 |
| 继续修改 | 🎨 登录表单｜布局优化 |

## 与原版 oil-codex-title 的架构差异

Antigravity 与 Codex 的宿主机制不同，本移植版在以下三点做了专门适配，并如实说明当前边界：

1. **非阻塞异步后台执行**：Antigravity 的 `hooks.json` 目前仅支持同步 `command` Hook（无原生的 `async: true`）。`agv-title` 的 `hook` 入口在校验事件后，立即派生**脱离终端的后台 Worker 进程**并向宿主返回 `{}`，不会阻塞下一轮对话。
2. **独立模型调用方式**：Antigravity 的 `agentapi new-conversation` 会在侧边栏创建真实会话且无 `--ephemeral` / `--output-schema` 参数。为避免污染会话列表，本插件默认通过纯标准库 HTTP 客户端直接调用 **Gemini API**（默认 `gemini-2.5-flash-lite`，读取 `GEMINI_API_KEY` / `GOOGLE_API_KEY`），也支持切换为任意 **OpenAI 兼容 API**。
3. **标题写入与宿主内存覆盖限制（当前阻塞点）**：Codex 提供官方 `thread/name/set` RPC；Antigravity 目前**尚无公开的外部改名 RPC / CLI**（`agentapi` 仅提供 `get-conversation-metadata`、`new-conversation`、`send-message`）。实机验证表明，直接修改 `~/.gemini/antigravity/conversation_summaries.db` 不会刷新运行中的侧边栏，且在下一轮对话触发时会被运行中的 Language Server 内存态与 `agyhub_summaries_proto.pb` 回写覆盖。因此，在 Antigravity 官方开放会话改名接口前，自动改名无法对活跃会话持久化生效。

## 快速安装与使用

### 1. 配置命名模型 API Key

默认使用 Gemini API（`gemini-2.5-flash-lite`），请确保系统环境变量中已设置 `GEMINI_API_KEY` 或 `GOOGLE_API_KEY`。

如需使用其他 OpenAI 兼容服务（如 DeepSeek、OpenRouter、本地模型等）：

```powershell
py -3 -X utf8 scripts/agv_title.py configure --provider openai_compat --base-url https://api.openai.com/v1 --model gpt-4o-mini --api-key-env OPENAI_API_KEY
```

### 2. 安装为 Antigravity 插件

```powershell
py -3 -X utf8 scripts/agv_title.py install
```

该命令会将插件文件同步到 `~/.gemini/config/plugins/agv-title`，并按当前操作系统生成对应的 `hooks.json`。

### 3. 检查运行环境

```powershell
py -3 -X utf8 scripts/agv_title.py doctor
```

## 常用控制命令

Windows 下使用 `py -3 -X utf8`，macOS / Linux 下使用 `python3 -X utf8`：

```powershell
py -3 -X utf8 scripts/agv_title.py status
py -3 -X utf8 scripts/agv_title.py usage
py -3 -X utf8 scripts/agv_title.py rename <conversation_id>          # 仅预览
py -3 -X utf8 scripts/agv_title.py rename <conversation_id> --apply  # 写入数据库
py -3 -X utf8 scripts/agv_title.py lock <conversation_id>
py -3 -X utf8 scripts/agv_title.py unlock <conversation_id>
py -3 -X utf8 scripts/agv_title.py pause
py -3 -X utf8 scripts/agv_title.py resume
```

## 运行测试

```powershell
py -3 -X utf8 -m unittest discover -s tests -v
```

[详细使用与数据边界](docs/使用与边界.md) · [MIT 许可证](LICENSE)
