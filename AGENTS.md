# agy-title — Antigravity 话题自动命名插件

`agy-title` 是 [oil-codex-title](https://github.com/oil-oil/oil-codex-title) 的 Google Antigravity (AGY) 移植与增强版，用于在每轮对话结束后于后台自动维护「类别 emoji + 对象｜目标」格式的会话标题。

## 文件树

```text
agy-title/
├── AGENTS.md                   # 本文件：项目规范与文件树（单一事实源）
├── CLAUDE.md                   # 通过 @AGENTS.md 导入主文件
├── LICENSE                     # MIT 许可证
├── README.md                   # 使用说明、设置面板、三类模型后端与架构说明
├── plugin.json                 # Antigravity 插件清单
├── hooks.json                  # Stop 生命周期 Hook 配置
├── mcp_config.json             # 原生设置面板 MCP Server 启动配置
├── assets/
│   ├── logo.svg                # 插件图标
│   └── settings.html           # MCP App 设置面板（单文件内联 HTML UI）
├── docs/
│   ├── images/                 # README 展示图、动图与矢量架构源图（不随 install 打入插件目录）
│   └── 使用与边界.md           # 数据目录、状态机与边界说明
├── prompts/
│   └── naming.md               # 独立命名模型提示词策略
├── scripts/
│   ├── agy_adapter.py          # Antigravity Language Server RPC 发现/读写与 Transcript 解析
│   ├── agy_title.py            # CLI、Stop Hook 入口、后台 Worker 与状态机
│   ├── file_lock.py            # 跨平台非阻塞文件锁
│   ├── mcp_server.py           # 纯标准库 stdio MCP Server（提供设置面板与控制工具）
│   ├── model_client.py         # 三类模型客户端与本机环境探测
│   ├── secret_store.py         # 纯标准库加密密钥存储（Windows DPAPI / 跨平台 Encrypt-then-MAC）
│   └── usage_ledger.py         # 按日用量与处理结果账本
├── skills/
│   └── agy-title/
│       └── SKILL.md            # agy-title 控制技能说明
└── tests/
    ├── test_agy_adapter.py     # 适配器、LS 发现、RPC 改名与 Transcript 测试
    ├── test_mcp_server.py      # MCP App stdio 服务、设置面板工具与 HTML CSP 测试
    ├── test_model_client.py    # 三类模型后端与用量账本测试
    ├── test_secret_store.py    # 加密密钥持久化、篡改检测与脱敏测试
    └── test_title.py           # 命名校验、竞态重算、防递归与锁定逻辑测试
```

## 开发与验证约定

- 代码仅使用 Python 3.10+ 标准库，不引入第三方运行时依赖。
- 涉及文件树变更时同步更新本文件。
- 运行全量单元测试：
  ```powershell
  py -3 -X utf8 -m unittest discover -s tests -v
  ```
- 涉及插件生命周期或改名逻辑变更后，需同步执行 `install` 到 `~/.gemini/config/plugins/agy-title` 并通过 `doctor` 与真实会话验证。
