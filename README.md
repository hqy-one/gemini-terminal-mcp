# gemini-terminal-mcp (v2.0)

一个为 **Gemini Desktop App（Task 模式）** 及本地 MCP 客户端设计的**单工具原生宿主机终端 MCP**。

只暴露一个工具 `run`——不堆砌几十个专用 MCP tool schema，需要任何新能力直接接本机 CLI 或脚本。

## v2.0 升级了什么

在 macOS 上，桌面 App 通过 `stdio` 直接拉起的 MCP 子进程会继承 App 自身的 **Seatbelt 沙盒**，导致：
- Apple Silicon **Metal GPU**（`MTLCreateSystemDefaultDevice` 返回空）与 **VideoToolbox 硬件编码**（`-12908`）被拦截；
- **Playwright WebGL2 / Metal** 崩溃；
- **Keychain / `trustd`** 被拦截（`gh`、`git push` 无法读取钥匙串）；
- `ps`、`launchctl` 受限；
- 用 `uv run --with mcp` 每次冷启动解析临时环境 + 同步阻塞主循环，容易引发挂载不稳定与心跳断连。

**v2.0 采用「外部原生守护进程 + 双通道桥接」架构彻底解决以上问题：**

- **原生 Aqua 会话常驻守护进程（`terminal_daemon.py` + `LaunchAgent`）**：运行在桌面 App 沙盒之外，完整解锁 Metal GPU、VideoToolbox、Keychain/`gh`/`git push`、`ps`、`launchctl` 与无限制联网。
- **双通道传输，任选接入**：
  1. **Streamable HTTP MCP（推荐，`http://127.0.0.1:18765/mcp`）**：无状态（`stateless_http=True`）、仅本机回环监听。桌面 App 无需拉起任何子进程，零冷启动超时、零 stdio 断管，重启 App 秒连。
  2. **Unix Domain Socket 桥接（`/tmp/gemini-terminal-daemon.sock`，权限 `0600`）**：零配置承接 `stdio` 代理（`terminal_mcp.py`）转发；守护进程未启动时自动无缝降级到本地执行。
- **异步非阻塞代理（`async def` + `asyncio.to_thread`）**：命令同步等待期间绝不阻塞 MCP 主事件循环，客户端心跳随时秒回。
- **固定本地 `.venv`**：一键安装脚本自动初始化 `.venv`，告别 `uv` 运行时临时环境与网络抖动。
- **强路由优先级声明**：在 `MCPServer.instructions` 与 `run` 工具首行明确标注 `[PREFERRED MAC HOST TERMINAL]`，避免模型默认退回受沙盒限制的内置终端。
- **保留全部 v1 核心特性**：单工具 `run`、`destructiveHint=False`、12s 默认 / 18s 上限自动转后台（`/tmp/terminal-jobs/<job_id>.{log,done,json}`）、独立后台看门狗（900s）、`~/.terminal-mcp/audit.jsonl` 持久化审计与轻量高危命令护栏。

## 架构一览

```text
Gemini Desktop App (Seatbelt 沙盒内)
  ├─ 方式 A（推荐）：直连 Streamable HTTP ──▶ http://127.0.0.1:18765/mcp
  └─ 方式 B（兼容）：stdio 异步代理 ────────▶ /tmp/gemini-terminal-daemon.sock (0600)
                                                       │
                                                       ▼
                     terminal_daemon.py (macOS LaunchAgent, Aqua 原生会话)
                     ├─ 完整 Metal GPU / VideoToolbox / Keychain / ps / launchctl
                     ├─ 任务落盘：/tmp/terminal-jobs/<job_id>.{log,done,json}
                     └─ 审计账本：~/.terminal-mcp/audit.jsonl
```

## 快速开始（macOS）

前提：本机已安装 [`uv`](https://docs.astral.sh/uv/)（`brew install uv`）。

### 第一步：克隆并一键启动原生宿主机守护进程

在你的**原生终端（Terminal / iTerm2 / Ghostty 等）**中执行：

```bash
git clone https://github.com/hqy-one/gemini-terminal-mcp.git ~/.mcp/gemini-terminal-mcp
bash ~/.mcp/gemini-terminal-mcp/install_daemon.sh
```

脚本会自动：
1. 初始化固定 `.venv` 并安装 `mcp>=2.0.0`；
2. 生成并注册 `~/Library/LaunchAgents/com.gemini-terminal-mcp.daemon.plist`（开机自启 + 异常自动拉起）；
3. 端到端校验 Unix Socket（`0600`）与 Streamable HTTP MCP 握手。

卸载守护进程：

```bash
bash ~/.mcp/gemini-terminal-mcp/install_daemon.sh --uninstall
```

### 第二步：在 Gemini Desktop App 中接入

#### 方式一：Streamable HTTP 直连（最稳，推荐）

在 MCP 配置中新增远程 / HTTP MCP Server，填入：

- **URL**：`http://127.0.0.1:18765/mcp`

#### 方式二：固定 `.venv` 的 stdio 接入（兼容仅支持 stdio 的客户端）

- **Command**：`/你的路径/.mcp/gemini-terminal-mcp/.venv/bin/python3`
- **Args**：`/你的路径/.mcp/gemini-terminal-mcp/terminal_mcp.py`

> 不再推荐在 MCP 配置里使用 `uv run --with mcp`，因为每次冷启动动态解析环境容易触发桌面客户端握手超时。

## 环境变量（可选）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TERMINAL_MCP_HTTP_HOST` | `127.0.0.1` | Streamable HTTP 监听地址（默认仅本机回环） |
| `TERMINAL_MCP_HTTP_PORT` | `18765` | Streamable HTTP 监听端口 |
| `TERMINAL_MCP_HTTP_PATH` | `/mcp` | Streamable HTTP 路径 |
| `TERMINAL_MCP_DISABLE_HTTP` | `0` | 设为 `1` 时仅启用 Unix Socket 桥接 |
| `TERMINAL_MCP_SOCKET` | `/tmp/gemini-terminal-daemon.sock` | Unix Domain Socket 路径（权限锁定 `0600`） |
| `TERMINAL_MCP_JOBS_DIR` | `/tmp/terminal-jobs` | 后台任务 `.log` / `.done` / `.json` 存放目录 |
| `TERMINAL_MCP_DEFAULT_CWD` | 用户家目录 (`~`) | 未传 `cwd` 时的默认工作目录 |
| `TERMINAL_MCP_EXTRA_PATH` | 空 | 冒号分隔的额外 `PATH` 目录，前置注入到宿主执行环境 |
| `TERMINAL_MCP_AUDIT_LOG` | `~/.terminal-mcp/audit.jsonl` | 持久化审计账本（记录每次开始、拦截、通道与退出码） |

## 安全边界说明

- **仅限本机访问**：Unix Socket 锁定 `0600`（仅当前用户可读写），Streamable HTTP 默认仅绑定 `127.0.0.1` 回环地址，不对外网或局域网暴露。
- **面向个人本机开发与自动化**：由于 `destructiveHint=False` 会跳过客户端逐条弹窗确认，请仅在信任的对话与工作流中启用；服务端高危正则仅作防手滑底线，核心可观测性由 `~/.terminal-mcp/audit.jsonl` 审计账本提供。

## License

MIT
