---
name: agv-title
description: 管理和控制 Antigravity 会话自动命名（agv-title）。当用户要求预览当前或指定话题的新标题、固定/解锁话题标题、暂停/恢复自动命名、查看命名用量或检查 agv-title 运行状态时使用。
---

# AGV Title 会话命名控制

`agv-title` 会在每轮对话结束后通过 `Stop` Hook 在后台评估最近 3～5 轮内容，按「类别 emoji + 对象｜目标」格式维护 Antigravity 会话标题。

## 常用操作

在插件目录（或已安装的 `~/.gemini/config/plugins/agv-title`）下执行 `scripts/agv_title.py`（Windows 用 `py -3 -X utf8`，macOS/Linux 用 `python3 -X utf8`）：

- **检查环境与状态**：
  - `py -3 -X utf8 scripts/agv_title.py doctor`（可附加 `--conversation <conversation_id>`）
  - `py -3 -X utf8 scripts/agv_title.py status`
  - `py -3 -X utf8 scripts/agv_title.py usage`
- **预览新标题**（不写入数据库）：
  - `py -3 -X utf8 scripts/agv_title.py rename <conversation_id>`
- **应用新标题**（写入 `conversation_summaries.db`）：
  - `py -3 -X utf8 scripts/agv_title.py rename <conversation_id> --apply`
- **固定 / 解锁当前话题标题**：
  - `py -3 -X utf8 scripts/agv_title.py lock <conversation_id>`
  - `py -3 -X utf8 scripts/agv_title.py unlock <conversation_id>`
- **暂停 / 恢复全局自动命名**：
  - `py -3 -X utf8 scripts/agv_title.py pause`
  - `py -3 -X utf8 scripts/agv_title.py resume`
- **配置模型与 API**：
  - Gemini API（默认）：`py -3 -X utf8 scripts/agv_title.py configure --provider gemini --model gemini-2.5-flash-lite`
  - OpenAI 兼容服务：`py -3 -X utf8 scripts/agv_title.py configure --provider openai_compat --base-url <url> --model <model> --api-key-env <ENV_VAR>`

## 注意事项

- Antigravity 目前没有公开的会话改名 RPC，`rename --apply` 与自动命名会更新 `~/.gemini/antigravity/conversation_summaries.db` 中的 `title`、`raw_summary`（protobuf 字段）和 `conversations_fts` 全文索引。
- 若 Antigravity 客户端正在运行，侧边栏内存缓存可能仍显示旧标题，通常需要重新加载窗口或重启客户端后生效；若在刷新前原会话继续产生新步骤，宿主可能会回写覆盖内存中的旧标题。
