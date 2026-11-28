# agy-title

将 [oil-codex-title](https://github.com/oil-oil/oil-codex-title) 移植并深度适配到 **Google Antigravity (AGY)** 的会话自动命名插件。

每轮对话结束后，通过 Antigravity 的 `Stop` Hook 在后台读取当前会话 `transcript_full.jsonl` 的最近 3～5 轮内容，由独立轻量模型判断是否更新会话标题，统一采用 **「类别 emoji + 对象｜目标」** 格式，并通过本地官方 `ConversationService/UpdateConversation` RPC **实时更新并持久化**。

## 命名效果示例

| 原来的标题 | 更容易找回的标题 |
| --- | --- |
| Porting Oil-Codex-Title To AGV | 🧩 agy-title｜Antigravity 移植 |
| 确认注册功能 | 🧩 支付回调｜重复发货修复 |
| 讨论视频标题 | 🎬 图像模型评测｜视频策划 |
| 继续修改 | 🎨 登录表单｜布局优化 |

## 核心架构与三类模型后端

1. **非阻塞异步后台执行**：Antigravity 的 `hooks.json` 目前仅支持同步 `command` Hook。`agy-title` 的 `hook` 入口在过滤无效事件与防递归标记后，立即派生**脱离终端的后台 Worker 进程**并向宿主返回 `{}`，不阻塞下一轮对话。
2. **官方本地 RPC 实时持久化与自动发现**：
   - `Stop` Hook 进程不带 `ANTIGRAVITY_LS_ADDRESS` 环境变量，因此 `agy_adapter.py` 支持从环境变量**或**自动扫描 `~/.gemini/antigravity/daemon/hub_*.json`（校验进程存活与 `/healthz`）连接运行中的 Language Server。
   - 改名通过 `product.v1.ConversationService/UpdateConversation` 更新 `annotations.title`，侧边栏**即时刷新**且同步持久化至 `annotations/*.pbtxt` 与 `conversation_summaries.db`，不会被宿主内存回写覆盖。
   - 首轮尚无基线期间，若宿主自带异步摘要器刚好抢先填充普通标题，插件会自动重算一次而不丢失首轮命名；建立基线后检测到用户在 UI 手动改名则自动锁定（`manual_title`）。
3. **三类独立命名模型后端（`provider`）**：
   - **`agy`（默认，零外部 Key）**：通过 `ConversationService` 创建带防递归标签（`agy-title-worker`）的临时会话调用 Antigravity 模型，读回 JSON 与 token 用量后在 `finally` 中 `DeleteConversation` 彻底删除；支持通过 Language Server `GetUserStatus` 实时列出本机真实可用模型（如 `gemini-3.8-flash-low`、`gemini-4-carbon-low` 等 `modelId`）供选择，同时兼容内置 `flash_lite`（实测路由至 `gemini-3.5-flash-lite`）；若安装了 `agy` CLI 也可切换 `--agy-mode cli`。
   - **`opencode`（OpenCode 请求体/请求头直连）**：按 OpenCode（`User-Agent: opencode/<version>` 及自定义头）请求规范直连中转站或模型网关；支持自动读取本机 `~/.config/opencode/opencode.json(c)` 中的 `small_model`、`provider` 配置、`{env:VAR}` 与 `auth.json`，兼容 `chat_completions`（`@ai-sdk/openai-compatible`）、`responses`（`@ai-sdk/openai`）、`anthropic`（`@ai-sdk/anthropic`）与 `google`（`@ai-sdk/google`）四种请求体格式。
   - **`gemini` / `openai_compat`（直连标准 API）**：纯标准库 HTTP 直连 Google Gemini API 或任意 OpenAI 兼容端点。

## 快速安装与使用

### 1. 安装并启用 Antigravity 插件

```powershell
py -3 -X utf8 scripts/agy_title.py install
```

该命令会将插件同步到 `~/.gemini/config/plugins/agy-title`，并按当前操作系统生成 `hooks.json` 与 `mcp_config.json`。安装后对**新开启的会话**自动生效。

### 2. 在图形设置面板中配置模型（推荐）

`agy-title` 随插件附带基于 Antigravity 官方 **MCP App** 规范的交互式设置面板（零外部依赖、自动适配浅/深色主题），可通过以下任意方式打开：

- 左侧边栏 **Plugins > AGY Title**（全页视图）
- 右侧边栏 **`+` 菜单 / 插件面板 > AGY Title**（侧边栏视图）
- 对话中输入：**「打开 AGY Title 设置面板配置命名模型」**（触发 `open_settings`）

面板内支持切换四类后端、调整运行参数、一键点击本机探测到的 OpenCode 模型、试跑样本命名生成测试，以及查看独立模型用量与 `doctor` 诊断。

### 3. 通过 CLI 选择或切换模型后端

```powershell
# 默认：AGY 内置 flash_lite（免配置外部 API Key）
py -3 -X utf8 scripts/agy_title.py configure --provider agy --model flash_lite

# 切换为 OpenCode 请求体直连（自动继承 opencode.json 的 small_model，例如 deepseek/deepseek-v4-flash）
py -3 -X utf8 scripts/agy_title.py configure --provider opencode --model auto

# 显式指定 OpenCode 协议与低推理开销
py -3 -X utf8 scripts/agy_title.py configure --provider opencode --model deepseek/deepseek-v4-flash --opencode-wire-api chat_completions --reasoning-effort low

# 切换为直连 Gemini 或 OpenAI 兼容 API
py -3 -X utf8 scripts/agy_title.py configure --provider gemini --model gemini-2.5-flash-lite
py -3 -X utf8 scripts/agy_title.py configure --provider openai_compat --base-url https://api.openai.com/v1 --model gpt-4o-mini --api-key-env OPENAI_API_KEY
```

### 4. 运行自检与日常控制

Windows 下使用 `py -3 -X utf8`，macOS / Linux 下使用 `python3 -X utf8`：

```powershell
py -3 -X utf8 scripts/agy_title.py doctor
py -3 -X utf8 scripts/agy_title.py models
py -3 -X utf8 scripts/agy_title.py doctor --conversation <conversation_id>
py -3 -X utf8 scripts/agy_title.py status
py -3 -X utf8 scripts/agy_title.py usage
py -3 -X utf8 scripts/agy_title.py rename <conversation_id>          # 仅预览
py -3 -X utf8 scripts/agy_title.py rename <conversation_id> --apply  # 通过 RPC 写入
py -3 -X utf8 scripts/agy_title.py lock <conversation_id>
py -3 -X utf8 scripts/agy_title.py unlock <conversation_id>
py -3 -X utf8 scripts/agy_title.py pause
py -3 -X utf8 scripts/agy_title.py resume
```

## 运行测试

```powershell
py -3 -X utf8 -m unittest discover -s tests -v
```

[详细使用与数据边界](docs/使用与边界.md) · [MIT 许可证](LICENSE)
