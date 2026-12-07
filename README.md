# gemini-terminal-mcp

一个为 **Gemini Desktop App（Task 模式）** 设计的**极简单工具宿主机终端 MCP**。

只暴露一个工具 `run`——不堆砌几十个专用 MCP tool schema，需要任何新能力直接接本机 CLI 或脚本。

## 为什么做这个工具

在 macOS 上使用 Gemini Desktop App 并连接本地项目目录时，内置终端存在三个高频痛点：
1. **沙盒过严**：默认断网（每次联网需手动点 Allow），且只能访问已连接目录与沙盒内路径。
2. **多 MCP 维护重**：每加一个工作流能力就写一套 MCP，既占上下文 token，又要频繁点确认卡。
3. **MCP 客户端超时**：桌面 App 对单次 MCP 调用有约 25 秒的超时限制，长命令直接跑容易断连。

`gemini-terminal-mcp` 用一个约 260 行的单文件脚本解决以上三个问题：

- **单工具收敛**：只提供 `run(command, cwd, timeout_s, sync_wait_s)`，原生宿主机 shell 直连本机 CLI（`python3`、`node`、`git`、`gh`、`pi` 等）与外网。
- **自动转后台防超时**：`sync_wait_s` 默认 `12s`、硬上限钳制 `18s`（压在桌面 App ~25s 超时线以下）。超时自动转后台返回 `job_id`、`pid`、`.log` 和 `.done` 路径，不阻塞客户端。
- **沙盒互通落盘**：任务日志与 `.done` 完成标记默认写入 `/tmp/terminal-jobs`——Gemini 桌面 App 原生文件工具与内置沙盒终端都能**直接免审批读取**，无需反复调 MCP 轮询。
- **独立后台看门狗 + 自动清理**：转后台后 `timeout_s`（默认 900s）依然生效，到点自动终止子进程并写出 `.done`；每次调用顺带清理超过 7 天的旧任务文件。
- **零弹窗 + 轻量高危护栏**：声明 `destructiveHint=False` 避免日常高频确认卡，同时在服务端拦截极端破坏性模式（根目录/家目录递归强删、裸盘写入、磁盘格式化、fork bomb、强推分支等）。

## 快速接入（Gemini Desktop App）

前提：本机已安装 [`uv`](https://docs.astral.sh/uv/)（macOS 可用 `brew install uv`）。

### 方式一：一行直接运行（无需 clone）

在 Gemini Desktop App 的 MCP 配置里填入：

- **Command**：`/opt/homebrew/bin/uvx`（或 `uvx`）
- **Args**：`--from git+https://github.com/hqy-one/gemini-terminal-mcp gemini-terminal-mcp`

### 方式二：本地单文件运行（推荐需要自定义修改时）

```bash
git clone https://github.com/hqy-one/gemini-terminal-mcp.git
```

MCP 配置填入：

- **Command**：`/opt/homebrew/bin/uv`
- **Args**：`run --with mcp python /绝对路径/gemini-terminal-mcp/terminal_mcp.py`

## 环境变量（可选）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TERMINAL_MCP_JOBS_DIR` | `/tmp/terminal-jobs` | 后台任务 `.log` / `.done` / `.json` 存放目录 |
| `TERMINAL_MCP_DEFAULT_CWD` | 用户家目录 (`~`) | 未传 `cwd` 时的默认工作目录 |
| `TERMINAL_MCP_EXTRA_PATH` | 空 | 冒号分隔的额外 `PATH` 目录，前置注入到宿主执行环境 |
| `TERMINAL_MCP_AUDIT_LOG` | `~/.terminal-mcp/audit.jsonl` | 持久化审计账本（记录每条命令的开始、拦截与退出码，不受 `/tmp` 重启清空影响） |

## 安全边界说明

本工具面向**个人本机开发与自动化场景**。由于 `destructiveHint=False` 会跳过客户端逐条弹窗确认，请仅在你信任当前对话上下文与工作流的环境下启用；服务端内置的正则拦截仅作为防手滑底线（手写正则必然有漏，不能替代权限隔离）；真正的核心护栏是每条命令都会持久化写入 `~/.terminal-mcp/audit.jsonl`，随时可事后审计。

## License

MIT
