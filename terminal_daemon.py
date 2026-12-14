#!/usr/bin/env python3
"""双通道宿主机原生守护进程（Unix Domain Socket + Streamable HTTP MCP）。

运行在 macOS 原生 Aqua GUI 会话中（不继承桌面 App Seatbelt 沙盒），
拥有完整的 Metal GPU、VideoToolbox、Keychain、launchctl、ps 与网络能力：
1. Unix Domain Socket（默认 /tmp/gemini-terminal-daemon.sock，权限 0600，仅本机当前用户）：
   零配置承接 stdio 代理 `terminal_mcp.py` 的命令转发。
2. Streamable HTTP MCP（默认 http://127.0.0.1:18765/mcp，stateless_http=True）：
   当以包含 `mcp` 的 Python 环境（如项目 .venv）启动时自动开启，
   支持支持本地 URL 的 MCP 客户端直连，零子进程拉起、零冷启动超时、断线秒重连。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socketserver
import sys
import threading
from pathlib import Path
from typing import Optional

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from terminal_core import (  # noqa: E402
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PATH,
    DEFAULT_HTTP_PORT,
    DEFAULT_SOCKET_PATH,
    DEFAULT_SYNC_WAIT_S,
    DEFAULT_TIMEOUT_S,
    MCP_INSTRUCTIONS,
    MCP_TITLE,
    RUN_TOOL_DESCRIPTION,
    VERSION,
    execute_command,
)


class _DaemonHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline()
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send({"ok": False, "error": f"invalid json: {exc}"})
            return

        op = req.get("op")
        if op == "ping":
            self._send(
                {
                    "ok": True,
                    "version": VERSION,
                    "pid": os.getpid(),
                    "uid": os.getuid(),
                    "socket": self.server.server_address,
                    "http_mcp": getattr(self.server, "http_mcp_url", None),
                    "python": sys.executable,
                }
            )
            return

        if op == "run":
            try:
                out = execute_command(
                    command=str(req.get("command", "")),
                    cwd=str(req.get("cwd", "")),
                    timeout_s=int(req.get("timeout_s", DEFAULT_TIMEOUT_S)),
                    sync_wait_s=int(req.get("sync_wait_s", DEFAULT_SYNC_WAIT_S)),
                    via="host-daemon",
                )
                self._send({"ok": True, "output": out})
            except Exception as exc:
                self._send({"ok": False, "error": f"execute error: {exc}"})
            return

        self._send({"ok": False, "error": f"unknown op: {op!r}"})

    def _send(self, payload: dict) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except BrokenPipeError:
            pass


class ThreadingUnixStreamServer(
    socketserver.ThreadingMixIn, socketserver.UnixStreamServer
):
    daemon_threads = True
    allow_reuse_address = True
    http_mcp_url: Optional[str] = None


def _build_http_mcp():
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer(
        "terminal",
        title=MCP_TITLE,
        description=MCP_INSTRUCTIONS,
        instructions=MCP_INSTRUCTIONS,
        version=VERSION,
    )

    @server.tool(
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
        return await asyncio.to_thread(
            execute_command,
            command,
            cwd,
            timeout_s,
            sync_wait_s,
            "host-daemon-http",
        )

    return server


def serve(socket_path: str | None = None) -> None:
    sock = socket_path or os.environ.get("TERMINAL_MCP_SOCKET", DEFAULT_SOCKET_PATH)
    sock_p = Path(sock)
    sock_p.parent.mkdir(parents=True, exist_ok=True)
    if sock_p.exists() or sock_p.is_socket():
        try:
            sock_p.unlink()
        except OSError:
            pass

    unix_server = ThreadingUnixStreamServer(str(sock_p), _DaemonHandler)
    os.chmod(sock_p, 0o600)

    disable_http = os.environ.get("TERMINAL_MCP_DISABLE_HTTP", "0") == "1"
    http_mcp = None
    http_url: Optional[str] = None
    if not disable_http:
        try:
            http_mcp = _build_http_mcp()
            http_url = f"http://{DEFAULT_HTTP_HOST}:{DEFAULT_HTTP_PORT}{DEFAULT_HTTP_PATH}"
            unix_server.http_mcp_url = http_url
        except ImportError:
            print(
                "[terminal-daemon] `mcp` package not installed in this Python; "
                "running Unix Socket bridge only",
                flush=True,
            )

    print(
        f"[terminal-daemon] unix socket ready: {sock_p} "
        f"(pid={os.getpid()}, uid={os.getuid()}, mode=0600, version={VERSION})",
        flush=True,
    )

    if http_mcp is not None and http_url is not None:
        unix_thread = threading.Thread(
            target=unix_server.serve_forever, name="unix-bridge", daemon=True
        )
        unix_thread.start()
        print(
            f"[terminal-daemon] streamable-http MCP ready: {http_url} (stateless_http=True)",
            flush=True,
        )
        try:
            http_mcp.run(
                transport="streamable-http",
                host=DEFAULT_HTTP_HOST,
                port=DEFAULT_HTTP_PORT,
                streamable_http_path=DEFAULT_HTTP_PATH,
                stateless_http=True,
                json_response=True,
            )
        finally:
            unix_server.shutdown()
            unix_server.server_close()
            try:
                sock_p.unlink(missing_ok=True)
            except OSError:
                pass
            print("[terminal-daemon] stopped", flush=True)
    else:
        def _handle_stop(_signum: int, _frame: object) -> None:
            threading.Thread(target=unix_server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        try:
            unix_server.serve_forever()
        finally:
            unix_server.server_close()
            try:
                sock_p.unlink(missing_ok=True)
            except OSError:
                pass
            print("[terminal-daemon] stopped", flush=True)


def main() -> None:
    serve()


if __name__ == "__main__":
    main()
