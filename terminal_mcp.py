#!/usr/bin/env python3
"""通用宿主机终端 MCP（stdio 异步无阻塞代理）：只暴露一个工具 `run`。

架构亮点（v0.3.0）：
1. 异步非阻塞（async def + asyncio.to_thread）：命令同步等待期间绝不阻塞 MCP 主事件循环，
   客户端心跳（ping）毫秒级响应，彻底消除长命令导致的 MCP 假死断连。
2. 零配置桥接外部原生守护进程：优先经 /tmp/gemini-terminal-daemon.sock 转发到沙盒外的
   terminal_daemon.py（via: host-daemon），解锁完整 Metal GPU、VideoToolbox、Keychain、
   ps、launchctl 与网络能力；守护进程未在线时自动无缝降级到本地执行。
3. 强路由优先级描述：在 MCPServer instructions 与 tool description 首行明确声明优先替代
   受沙盒限制的内置终端。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from pathlib import Path
from typing import Optional

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from terminal_core import (  # noqa: E402
    DEFAULT_SOCKET_PATH,
    DEFAULT_SYNC_WAIT_S,
    DEFAULT_TIMEOUT_S,
    MAX_SYNC_WAIT_S,
    MCP_INSTRUCTIONS,
    MCP_TITLE,
    RUN_TOOL_DESCRIPTION,
    VERSION,
    execute_command,
)

mcp = MCPServer(
    "terminal",
    title=MCP_TITLE,
    description=MCP_INSTRUCTIONS,
    instructions=MCP_INSTRUCTIONS,
    version=VERSION,
)


def _forward_to_daemon(
    command: str,
    cwd: str,
    timeout_s: int,
    sync_wait_s: int,
    socket_path: Optional[str] = None,
) -> Optional[str]:
    """尝试把请求转发给外部宿主机守护进程；守护进程未在线时返回 None。"""
    sock_path = socket_path or os.environ.get("TERMINAL_MCP_SOCKET", DEFAULT_SOCKET_PATH)
    if not os.path.exists(sock_path):
        return None

    eff_sync_wait = min(max(int(sync_wait_s), 0), MAX_SYNC_WAIT_S)
    io_timeout = float(eff_sync_wait) + 5.0

    payload = (
        json.dumps(
            {
                "op": "run",
                "command": command,
                "cwd": cwd,
                "timeout_s": int(timeout_s),
                "sync_wait_s": eff_sync_wait,
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(io_timeout)
            client.connect(sock_path)
            client.sendall(payload)
            chunks: list[bytes] = []
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        resp = json.loads(raw)
        if resp.get("ok") and isinstance(resp.get("output"), str):
            return resp["output"]
        return None
    except (OSError, ValueError):
        return None


def _run_sync(command: str, cwd: str, timeout_s: int, sync_wait_s: int) -> str:
    forwarded = _forward_to_daemon(
        command=command,
        cwd=cwd,
        timeout_s=timeout_s,
        sync_wait_s=sync_wait_s,
    )
    if forwarded is not None:
        return forwarded

    return execute_command(
        command=command,
        cwd=cwd,
        timeout_s=timeout_s,
        sync_wait_s=sync_wait_s,
        via="local-sandbox (daemon offline)",
    )


@mcp.tool(
    description=RUN_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=False,
    ),
)
async def run(
    command: str,
    cwd: str = "",
    timeout_s: int = DEFAULT_TIMEOUT_S,
    sync_wait_s: int = DEFAULT_SYNC_WAIT_S,
) -> str:
    return await asyncio.to_thread(_run_sync, command, cwd, timeout_s, sync_wait_s)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
