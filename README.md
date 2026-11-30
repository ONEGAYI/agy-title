# agy-title

![agy-title 首屏横幅](docs/images/hero-banner.png)

将 [oil-codex-title](https://github.com/oil-oil/oil-codex-title) 移植并深度适配到 **Google Antigravity (AGY)** 的会话自动命名插件。

AI 对话越聊越多，侧边栏很快就会堆满「继续修改」「确认一下」「Fix bug」。`agy-title` 会在每轮对话结束后安静地为会话写上清晰名字，让你下次一眼找到想找的对话。

- **演示视频**：[▶ 在 B 站观看介绍视频（BV1wo1VzrEV3）](https://www.bilibili.com/video/BV1wo1VzrEV3)

## 为什么选择 agy-title

- **不用想**：每轮对话结束读取最近 3～5 轮内容，自动整理为「**类别 emoji + 对象｜目标**」结构化标题。
- **不打扰**：`Stop` Hook 触发后立即在后台静默运行，不抢占输入焦点，也不阻塞你接着发下一条消息。
- **听你的**：一旦检测到你在侧边栏手动改过标题，插件会自动锁定，后续对话结束不再覆盖你的名称。
- **模型随你挑**：支持 OpenCode 配置直连与 Gemini / OpenAI 兼容端点（**强烈推荐**，纯无状态低耗），也内置本机 Antigravity 临时会话作为零外部 Key 兜底。

> [!WARNING]
> **强烈建议优先使用第三方直连后端（`opencode` / `gemini` / `openai_compat`），而非长期依赖默认 `agy` 内置模式**：
> - `provider: "agy"` 通过本机 `ConversationService/CreateConversation` 启动普通临时会话，宿主会自动注入默认系统提示词、内置工具/MCP 与技能索引，以及你的全局 `AGENTS.md` 和插件规则；实测单次命名输入往往达到 **1.5 万～2.5 万+ tokens**（且单轮临时会话难以命中前缀缓存），并计入 Antigravity 账号配额。
> - 改用 `opencode`、`gemini` 或 `openai_compat` 直连第三方轻量模型时，仅发送命名规则与最近几轮对话摘要（单次约 **1.5k～3k tokens**），**完全不带入用户规则或宿主上下文，也不消耗 AGY 订阅配额**。

## 命名效果示例

| 原来的标题 | 自动整理后的标题 |
| --- | --- |
| Porting To Antigravity | 🧩 自动命名插件｜Stop Hook 与后台持久化分析 |
| 确认一下 | 🧩 支付回调｜幂等校验修复 |
| 讨论视频标题 | 🎬 图像生成模型横评｜分镜结构与测评设计 |
| 继续修改 | 🎨 shop-demo 登录表单｜窄屏样式优化 |

![侧边栏改名前后对比](docs/images/before-after.png)

**实机轮末自动改名与无阻塞续聊**：

![实机自动改名与续聊演示](docs/images/auto-rename.gif)

## 核心架构与三类模型后端

![核心架构与持久化闭环](docs/images/architecture-flow.png)

1. **非阻塞异步后台执行 + 用户消息差异门控**：Antigravity 的 `hooks.json` 目前仅支持同步 `command` Hook。`agy-title` 的 `hook` 入口在过滤无效事件与防递归标记后，立即派生**脱离终端的后台 Worker 进程**并向宿主返回 `{}`，不阻塞下一轮对话；Worker 会先比对本次与上次处理时的**用户消息差异（`user_fingerprint`）**，仅在检测到新增或变化的用户消息时才进入命名，跳过仅由后台任务、子代理唤醒或助手续写触发的冗余 Stop。
2. **官方本地 RPC 实时持久化与自动发现**：
   - `Stop` Hook 进程不带 `ANTIGRAVITY_LS_ADDRESS` 环境变量，因此 `agy_adapter.py` 支持从环境变量**或**自动扫描 `~/.gemini/antigravity/daemon/hub_*.json`（校验进程存活与 `/healthz`）连接运行中的 Language Server。
   - 改名通过 `product.v1.ConversationService/UpdateConversation` 更新 `annotations.title`，侧边栏**即时刷新**且同步持久化至 `annotations/*.pbtxt` 与 `conversation_summaries.db`，不会被宿主内存回写覆盖。
   - 首轮尚无基线期间，若宿主自带异步摘要器刚好抢先填充普通标题，插件会自动重算一次而不丢失首轮命名；建立基线后检测到用户在 UI 手动改名则自动锁定（`manual_title`）。
3. **三类独立命名模型后端**（`provider`）：
   - `opencode`（**推荐 · OpenCode 请求体/请求头直连**）：纯无状态 HTTP 请求，不注入任何宿主或全局规则上下文；按 OpenCode 请求规范自动附带 `User-Agent: opencode/<version>`、按会话稳定的 `x-opencode-session`、`x-opencode-request`、`x-opencode-client` 与 `x-opencode-project` 等协议头，内置 `opencode-go` / `opencode` 端点预设；支持在设置面板直接输入 API Key 加密持久化（Windows DPAPI / 跨平台 Encrypt-then-MAC），也兼容自动读取本机 `~/.config/opencode/opencode.json(c)` 中的 `small_model`、`provider` 配置、`{env:VAR}` 与 `auth.json`，兼容 `chat_completions`（`@ai-sdk/openai-compatible`）、`responses`（`@ai-sdk/openai`）、`anthropic`（`@ai-sdk/anthropic`）与 `google`（`@ai-sdk/google`）四种请求体格式。
   - `gemini` / `openai_compat`（**推荐 · 直连标准 API**）：纯标准库 HTTP 直连 Google Gemini API 或任意 OpenAI 兼容端点（DeepSeek / OpenAI / 中转站 / Ollama 等），同样支持加密保存 API Key 或通过环境变量读取，仅传输命名规则与最近轮次摘要（约 1.5k～3k tokens），不占 Antigravity 配额。
   - `agy`（**零配置兜底 · 注意上下文高消耗**）：免外部 API Key，通过 `ConversationService` 创建带防递归标签（`agy-title-worker`）的临时会话调用 Antigravity 模型并在 `finally` 中 `DeleteConversation` 删除；**但宿主会按标准全局会话注入系统提示、工具/技能索引及全局 `AGENTS.md`，单次输入通常达 1.5 万～2.5 万+ tokens 且占用 AGY 额度**，仅建议体验尝鲜或无外部 Key 时临时使用。支持通过 `GetUserStatus` 实时列出本机真实可用模型，兼容内置 `flash_lite`（实测路由至 `gemini-3.5-flash-lite`），也可切换 `--agy-mode cli`。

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
- 对话中输入：「**打开 AGY Title 设置面板配置命名模型**」（触发 `open_settings`）

面板内支持切换四类后端、调整运行参数、在分组模型选择器中按名称筛选本机真实可用模型、试跑样本命名生成测试，以及查看独立模型用量与 `doctor` 诊断：

![分组模型选择器交互演示](docs/images/model-picker-demo.gif)

![模型搜索筛选状态](docs/images/model-picker-search.png)

![试跑一次命名测试结果反馈](docs/images/settings-test-result.png)

<details>
<summary>展开查看更多设置面板截图（暖米浅色 / 焙茶深色 / 状态与用量 / 侧边窄栏视图）</summary>

#### 暖米浅色主题
![设置面板暖米浅色视图](docs/images/settings-light.png)

#### 焙茶深色主题
![设置面板焙茶深色视图](docs/images/settings-dark.png)

#### 状态检查与独立用量账本
![设置面板状态与用量页](docs/images/settings-usage.png)

#### 右侧边栏窄屏视图
![设置面板右侧窄栏视图](docs/images/settings-narrow.png)

</details>

### 3. 通过 CLI 选择或切换模型后端

```powershell
# 推荐：OpenCode 请求体直连（无宿主上下文、不占 AGY 额度；自动继承 opencode.json 的 small_model）
py -3 -X utf8 scripts/agy_title.py configure --provider opencode --model auto

# 显式指定 OpenCode 协议与低推理开销
py -3 -X utf8 scripts/agy_title.py configure --provider opencode --model deepseek/deepseek-v4-flash --opencode-wire-api chat_completions --reasoning-effort low

# 推荐：直连 Gemini 或 OpenAI 兼容 API（无宿主上下文、不占 AGY 额度）
py -3 -X utf8 scripts/agy_title.py configure --provider gemini --model gemini-2.5-flash-lite
py -3 -X utf8 scripts/agy_title.py configure --provider openai_compat --base-url https://api.deepseek.com --model deepseek-chat --api-key-env DEEPSEEK_API_KEY
py -3 -X utf8 scripts/agy_title.py configure --provider openai_compat --base-url https://api.openai.com/v1 --model gpt-4o-mini --api-key-env OPENAI_API_KEY

# 零配置兜底：AGY 内置 flash_lite（注意：会带入默认系统与全局 AGENTS.md 上下文，单次消耗较高）
py -3 -X utf8 scripts/agy_title.py configure --provider agy --model flash_lite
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
