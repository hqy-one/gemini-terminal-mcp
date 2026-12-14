#!/usr/bin/env bash
set -euo pipefail

LABEL="${TERMINAL_MCP_LABEL:-com.gemini-terminal-mcp.daemon}"
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_PY="${REPO_DIR}/.venv/bin/python3"
PLIST_DST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
SOCK_PATH="${TERMINAL_MCP_SOCKET:-/tmp/gemini-terminal-daemon.sock}"
HTTP_HOST="${TERMINAL_MCP_HTTP_HOST:-127.0.0.1}"
HTTP_PORT="${TERMINAL_MCP_HTTP_PORT:-18765}"
HTTP_URL="http://${HTTP_HOST}:${HTTP_PORT}/mcp"
LOG_PATH="/tmp/gemini-terminal-daemon.log"
UID_NUM="$(id -u)"

if [ "${1:-}" = "--uninstall" ]; then
    echo "正在卸载 LaunchAgent (${LABEL})..."
    launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
    rm -f "${PLIST_DST}" "${SOCK_PATH}"
    echo "已卸载 ${LABEL}"
    exit 0
fi

UV_BIN="$(command -v uv || echo /opt/homebrew/bin/uv)"
if [ ! -x "${VENV_PY}" ]; then
    if [ ! -x "${UV_BIN}" ]; then
        echo "ERROR: 未找到 uv，请先安装: brew install uv" >&2
        exit 1
    fi
    echo "[0/4] 初始化本地固定 .venv（避免运行时冷启动超时）..."
    "${UV_BIN}" venv "${REPO_DIR}/.venv" --python 3.13
    "${UV_BIN}" pip install --python "${VENV_PY}" "mcp>=2.0.0"
fi

mkdir -p "${HOME}/Library/LaunchAgents"

cat > "${PLIST_DST}" << PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL}</string>

    <key>ProgramArguments</key>
    <array>
        <string>${VENV_PY}</string>
        <string>${REPO_DIR}/terminal_daemon.py</string>
    </array>

    <key>LimitLoadToSessionType</key>
    <string>Aqua</string>

    <key>RunAtLoad</key>
    <true/>

    <key>KeepAlive</key>
    <true/>

    <key>StandardOutPath</key>
    <string>${LOG_PATH}</string>

    <key>StandardErrorPath</key>
    <string>${LOG_PATH}</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>LANG</key>
        <string>en_US.UTF-8</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
        <key>TERMINAL_MCP_HTTP_HOST</key>
        <string>${HTTP_HOST}</string>
        <key>TERMINAL_MCP_HTTP_PORT</key>
        <string>${HTTP_PORT}</string>
        <key>TERMINAL_MCP_SOCKET</key>
        <string>${SOCK_PATH}</string>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${HOME}/.npm-global/bin:${HOME}/.bun/bin:${HOME}/.cargo/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
</dict>
</plist>
PLISTEOF

echo "[1/4] 卸载旧服务（如存在）..."
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true

echo "[2/4] 注册并启动原生 LaunchAgent (${LABEL})..."
launchctl bootstrap "gui/${UID_NUM}" "${PLIST_DST}"
launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"

echo "[3/4] 等待 Unix Socket 通道就绪..."
for _ in $(seq 1 50); do
    if [ -S "${SOCK_PATH}" ]; then
        break
    fi
    sleep 0.1
done

if [ ! -S "${SOCK_PATH}" ]; then
    echo "ERROR: ${SOCK_PATH} 未出现，请查看日志: ${LOG_PATH}" >&2
    exit 1
fi

echo "[4/4] 双通道端到端验收（Unix Socket + Streamable HTTP MCP）..."
"${VENV_PY}" - "${SOCK_PATH}" "${HTTP_URL}" "${REPO_DIR}" "${LOG_PATH}" << 'PYEOF'
import json, os, socket, stat, sys, time, urllib.request

sock_path, http_url, repo_dir, log_path = sys.argv[1:5]
mode = oct(stat.S_IMODE(os.stat(sock_path).st_mode))
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(3.0)
    s.connect(sock_path)
    s.sendall(b'{"op":"ping"}\n')
    resp = json.loads(s.recv(4096).decode("utf-8"))

if not resp.get("ok"):
    print("ERROR: unix socket ping failed:", resp, file=sys.stderr)
    sys.exit(1)

http_ok = False
http_err = ""
init_body = json.dumps({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "install-verify", "version": "1.0"},
    },
}).encode("utf-8")

for _ in range(30):
    try:
        req = urllib.request.Request(
            http_url,
            data=init_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as r:
            body = json.loads(r.read().decode("utf-8"))
            if body.get("result", {}).get("serverInfo", {}).get("name") == "terminal":
                http_ok = True
                break
    except Exception as e:
        http_err = str(e)
        time.sleep(0.1)

print("OK! gemini-terminal-daemon v" + str(resp.get("version")) + " 已在原生宿主机启动")
print(f"  pid         : {resp['pid']} (uid={resp['uid']})")
print(f"  unix socket : {resp['socket']} (mode {mode})")
print(f"  http mcp    : {http_url} ({'OK' if http_ok else 'WARN: ' + http_err})")
print(f"  fast stdio  : {repo_dir}/.venv/bin/python3 {repo_dir}/terminal_mcp.py")
print(f"  log         : {log_path}")
PYEOF
