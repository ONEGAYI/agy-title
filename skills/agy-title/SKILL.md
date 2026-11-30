---
name: agy-title
description: 管理和控制 Antigravity 会话自动命名（agy-title）。当用户要求预览当前或指定话题的新标题、固定/解锁话题标题、暂停/恢复自动命名、切换命名模型后端（AGY 内置 / OpenCode / 直连 API）、查看用量或排查运行状态时使用。
---

# AGY Title 会话命名控制

`agy-title` 会在每轮对话结束后通过 `Stop` Hook 在后台评估最近 3～5 轮内容，按「类别 emoji + 对象｜目标」格式维护 Antigravity 会话标题，并通过本地 `ConversationService/UpdateConversation` RPC 实时刷新侧边栏且持久化保存。

## 常用操作

### 1. 打开交互式设置面板（推荐）

`agy-title` 内置官方原生 **MCP App** 设置面板，用户也可在左侧边栏 **Plugins > AGY Title** 或右上角侧边栏 **`+` 菜单 > AGY Title** 手动打开；对话中当用户要求打开设置、切换或调整 `model` 时，优先调用 MCP 工具：

- `open_settings`（可传入 `section: "model" | "usage"`）：打开设置面板并展示模型与诊断配置界面；支持在面板直接输入 API Key 加密保存至本地 `secrets.json`（不向 `config.json` 存明文）
- `get_title_settings` / `update_title_settings`：读取或直接通过工具参数更新当前 `provider` / `model` / `enabled` 等配置（亦支持 `api_key` 加密保存与 `clear_api_key` 清除）

### 2. CLI 与快捷控制

在插件目录（仓库或 `~/.gemini/config/plugins/agy-title`）下执行 `scripts/agy_title.py`（Windows 用 `py -3 -X utf8`，macOS/Linux 用 `python3 -X utf8`）：

- **检查环境与状态**：
  - `py -3 -X utf8 scripts/agy_title.py doctor`（可附加 `--conversation <conversation_id>`）
  - `py -3 -X utf8 scripts/agy_title.py models`（列出本机 Antigravity 与 OpenCode 真实可用模型）
  - `py -3 -X utf8 scripts/agy_title.py status`
  - `py -3 -X utf8 scripts/agy_title.py usage`
- **预览 / 应用新标题**：
  - 仅预览：`py -3 -X utf8 scripts/agy_title.py rename <conversation_id>`
  - 应用写入（通过 RPC 更新并校验证实）：`py -3 -X utf8 scripts/agy_title.py rename <conversation_id> --apply`
- **固定 / 解锁当前话题标题**：
  - `py -3 -X utf8 scripts/agy_title.py lock <conversation_id>`
  - `py -3 -X utf8 scripts/agy_title.py unlock <conversation_id>`
- **暂停 / 恢复全局自动命名**：
  - `py -3 -X utf8 scripts/agy_title.py pause`
  - `py -3 -X utf8 scripts/agy_title.py resume`
- **切换三类命名模型后端**：
  - **OpenCode 请求体直连（推荐 · 无宿主上下文，自动读取 `opencode.json` 中的 `small_model` 与服务商配置）**：
    `py -3 -X utf8 scripts/agy_title.py configure --provider opencode --model auto`
    （也可显式指定模型与协议：`--model deepseek/deepseek-v4-flash --opencode-wire-api chat_completions --reasoning-effort low`）
  - **直连 Gemini / OpenAI 兼容 API（推荐 · 无宿主上下文，不占 AGY 配额）**：
    `py -3 -X utf8 scripts/agy_title.py configure --provider gemini --model gemini-2.5-flash-lite`
    `py -3 -X utf8 scripts/agy_title.py configure --provider openai_compat --base-url <url> --model <model> --api-key-env <ENV_VAR>`
  - **AGY 内置模型（默认零配置兜底，注意高消耗）**：
    `py -3 -X utf8 scripts/agy_title.py configure --provider agy --model flash_lite`
    > 注意：该模式通过临时会话运行，会带入宿主系统提示词、工具/技能清单与全局 `AGENTS.md`（单次常达 1.5 万～2.5 万+ input tokens），日常建议优先切换至上述第三方直连方式。

## 运行机制与注意事项

- `Stop` 触发后会先校验是否有新增或变化的用户消息（`user_fingerprint`），无新用户消息时直接跳过（`no_new_user_message`），避免后台任务或子代理唤醒造成重复消耗。
- `Stop` Hook 仅对安装后**新建的会话**自动加载生效；对已开启的旧会话，可手动执行 `rename <conversation_id> --apply`。
- 在桌面端运行期间，若外部终端或 Hook 进程内未注入 `ANTIGRAVITY_LS_ADDRESS`，脚本会自动扫描 `~/.gemini/antigravity/daemon/hub_*.json` 定位存活的 Language Server。
- 命名触发后会自动忽略子代理会话（`parentConversationId` 非空）和 `agy` 模式下的临时工作会话（带 `agy-title-worker` 标签或内部标记），防止递归触发。
