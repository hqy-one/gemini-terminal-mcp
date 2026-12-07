#!/usr/bin/env python3
"""通用宿主机终端 MCP：只暴露一个工具 `run`，把宿主机原生 shell 交给桌面 Agent。

设计原则：
1. 单工具收敛：只保留一个 `run`，扩能力靠写脚本或接 CLI，不堆工具 schema。
2. 免逐条弹窗：声明 destructive_hint=False，通过服务端极薄的高危命令护栏兜底。
3. 跨项目通用：默认任务目录放在 /tmp/terminal-jobs（桌面 App 沙盒与宿主原生环境互通），
   默认工作目录为用户家目录（支持传入 cwd 或通过 TERMINAL_MCP_DEFAULT_CWD 覆盖），
   连接任意本地文件夹都能直接配合原生文件工具使用。
4. 防 MCP 超时：同步等待上限钳制在客户端安全阈值内，超时自动转后台；
   后台任务自带独立硬超时看门狗，跑完后自动写入 .done（JSON）与日志末行退出标记。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path
from typing import Optional

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

JOBS_DIR = Path(os.environ.get("TERMINAL_MCP_JOBS_DIR", "/tmp/terminal-jobs"))
AUDIT_LOG = Path(
    os.environ.get("TERMINAL_MCP_AUDIT_LOG", str(Path.home() / ".terminal-mcp" / "audit.jsonl"))
).expanduser()
DEFAULT_CWD = Path(
    os.environ.get("TERMINAL_MCP_DEFAULT_CWD", str(Path.home()))
).expanduser()

DEFAULT_SYNC_WAIT_S = 12
MAX_SYNC_WAIT_S = 18
DEFAULT_TIMEOUT_S = 900
OUTPUT_CAP = 8000
JOB_TTL_S = 7 * 86400
EXIT_MARK = "__TERMINAL_EXIT__"

_DANGEROUS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?:^|[;&|]\s*)rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(?:/\s*$|/\*|~(?:\s|$|/)|\$HOME(?:\s|$|/))"
            r"|(?:^|[;&|]\s*)rm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(?:/\s*$|/\*|~(?:\s|$|/)|\$HOME(?:\s|$|/))",
            re.MULTILINE,
        ),
        "禁止对根目录或用户家目录执行 rm -rf",
    ),
    (
        re.compile(r"(?:^|[;&|]\s*)dd\b[^\n]*\bof=/dev/", re.IGNORECASE | re.MULTILINE),
        "禁止直接写入 /dev/ 设备",
    ),
    (
        re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b|\bdiskutil\s+erase", re.IGNORECASE),
        "禁止格式化磁盘",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "检测到 fork bomb 模式",
    ),
    (
        re.compile(r"\bgit\s+push\b[^\n]*(?:\s--force\b|\s-f\b)"),
        "默认拦截 git push --force/-f，请人工确认后手动执行",
    ),
]

mcp = MCPServer("terminal")


def _host_env() -> dict[str, str]:
    """GUI 拉起的进程 PATH 很窄，补上本机常用二进制目录。"""
    env = os.environ.copy()
    home = str(Path.home())
    extra = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        f"{home}/.local/bin",
        f"{home}/.npm-global/bin",
        f"{home}/.bun/bin",
        f"{home}/.cargo/bin",
    ]
    custom_path = os.environ.get("TERMINAL_MCP_EXTRA_PATH", "")
    if custom_path:
        extra = [x for x in custom_path.split(":") if x] + extra
    parts = [p for p in extra if os.path.isdir(p)]
    if env.get("PATH"):
        parts.append(env["PATH"])
    env["PATH"] = ":".join(parts)
    env.setdefault("LANG", "en_US.UTF-8")
    env.pop("PYTHONPATH", None)
    return env


def _check_dangerous(command: str) -> Optional[str]:
    for pat, reason in _DANGEROUS_PATTERNS:
        if pat.search(command):
            return reason
    return None


def _cleanup_old_jobs() -> None:
    """清理超过 JOB_TTL_S 的历史任务文件，失败静默忽略。"""
    if not JOBS_DIR.is_dir():
        return
    cutoff = time.time() - JOB_TTL_S
    try:
        for entry in JOBS_DIR.iterdir():
            if entry.suffix not in {".log", ".done", ".json"}:
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _append_audit(record: dict) -> None:
    """持久化追加一条 JSONL 审计记录，失败静默忽略。"""
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _tail(text: str, cap: int = OUTPUT_CAP) -> str:
    text = text.strip("\n")
    if len(text) <= cap:
        return text
    total_lines = text.count("\n") + 1
    omitted = len(text) - cap
    return (
        f"...[共 {total_lines} 行 / {len(text)} 字符，前 {omitted} 字符已截断，完整内容见 log]\n"
        + text[-cap:]
    )


def _parse_log(path: Path) -> tuple[Optional[int], str]:
    """读日志，返回 (exit_code 或 None, 去掉标记后的正文)。"""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None, ""
    m = re.search(rf"{EXIT_MARK}:(-?\d+)\s*$", raw)
    if not m:
        return None, raw
    return int(m.group(1)), raw[: m.start()]


def _slug(command: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", command.strip())[:40].strip("-")
    return s or "job"


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=False,
    )
)
def run(
    command: str,
    cwd: str = "",
    timeout_s: int = DEFAULT_TIMEOUT_S,
    sync_wait_s: int = DEFAULT_SYNC_WAIT_S,
) -> str:
    """在宿主机（Mac 原生环境）执行一条 shell 命令并读回结果（跨项目通用）。

    - 连接任意项目文件夹时，建议传 `cwd` 指定项目绝对路径；省略时默认用户家目录。
    - 短命令直接同步返回 exit_code 与输出（超长输出自动保留末尾摘要，完整内容在 log）。
    - 超过 sync_wait_s 秒（默认 12s，上限自动钳制为 18s（稳稳压在桌面 App ~25s MCP 超时线以下））自动转后台：立即返回
      job_id、pid、log 与 done 路径（位于 /tmp/terminal-jobs，原生文件工具与内置终端
      均可直接免审批读取）。
    - timeout_s（默认 900 秒）为后台硬上限，到点自动终止子进程并写出 .done。

    典型用法：
      run("git status", cwd="/path/to/project")
      run("pi -p 'review this diff' --mode json", cwd="/path/to/project")
      run("tail -n 100 /tmp/terminal-jobs/<job_id>.log")
    """
    if not command.strip():
        return "status: error\nmessage: command 不能为空"

    blocked_reason = _check_dangerous(command)
    if blocked_reason:
        _append_audit(
            {
                "event": "blocked",
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "cwd": cwd or str(DEFAULT_CWD),
                "command": command,
                "reason": blocked_reason,
            }
        )
        return f"status: blocked\nmessage: {blocked_reason}"

    workdir = Path(cwd).expanduser() if cwd else DEFAULT_CWD
    if not workdir.is_dir():
        return f"status: error\nmessage: cwd 不存在: {workdir}"

    eff_sync_wait = min(max(int(sync_wait_s), 0), MAX_SYNC_WAIT_S)
    eff_timeout = max(int(timeout_s), 1)

    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_jobs()

    job_id = f"{int(time.time())}-{_slug(command)}-{os.getpid() % 1000}"
    log_path = JOBS_DIR / f"{job_id}.log"
    done_path = JOBS_DIR / f"{job_id}.done"
    meta_path = JOBS_DIR / f"{job_id}.json"

    q_log = shlex.quote(str(log_path))
    q_done = shlex.quote(str(done_path))
    q_jid = shlex.quote(job_id)
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    q_audit = shlex.quote(str(AUDIT_LOG))

    # 后台看门狗 + 自写收尾标记：
    # 即使 MCP 同步调用已返回（或进程被回收），timeout_s 硬上限仍会生效，
    # 且结束后一定会写出日志退出标记与 .done 文件。
    script = (
        f"cd {shlex.quote(str(workdir))} || exit 97\n"
        f"( {command}\n) > {q_log} 2>&1 &\n"
        f"__cmd_pid=$!\n"
        f"( sleep {eff_timeout}; "
        f"pkill -TERM -P $__cmd_pid 2>/dev/null; kill -TERM $__cmd_pid 2>/dev/null; "
        f"sleep 2; "
        f"pkill -KILL -P $__cmd_pid 2>/dev/null; kill -KILL $__cmd_pid 2>/dev/null ) >/dev/null 2>&1 &\n"
        f"__wd_pid=$!\n"
        f"wait $__cmd_pid\n"
        f"__exit_code=$?\n"
        f"kill $__wd_pid 2>/dev/null\n"
        f"printf '\\n{EXIT_MARK}:%d\\n' \"$__exit_code\" >> {q_log}\n"
        f"printf '{{\"job_id\":\"%s\",\"exit_code\":%d,\"log\":\"%s\"}}\\n' "
        f"{q_jid} \"$__exit_code\" {q_log} > {q_done}\n"
        f"printf '{{\"event\":\"done\",\"ts\":\"%s\",\"job_id\":\"%s\",\"exit_code\":%d}}\n' "
        f"\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\" {q_jid} \"$__exit_code\" >> {q_audit}\n"
    )

    started = time.time()
    proc = subprocess.Popen(
        ["/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/bash", "-lc", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_host_env(),
        start_new_session=True,
    )
    meta_path.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "command": command,
                "cwd": str(workdir),
                "pid": proc.pid,
                "log": str(log_path),
                "done": str(done_path),
                "timeout_s": eff_timeout,
                "started_at": started,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    _append_audit(
        {
            "event": "start",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "job_id": job_id,
            "pid": proc.pid,
            "cwd": str(workdir),
            "command": command,
            "log": str(log_path),
        }
    )

    deadline = started + eff_sync_wait
    hard_deadline = started + eff_timeout
    while True:
        code, body = _parse_log(log_path)
        if code is not None:
            return (
                f"status: ok\n"
                f"exit_code: {code}\n"
                f"elapsed_s: {time.time() - started:.1f}\n"
                f"log: {log_path}\n"
                f"--- output ---\n{_tail(body) if body.strip() else '(无输出)'}"
            )
        if proc.poll() is not None:
            time.sleep(0.1)
            code, body = _parse_log(log_path)
            if code is None:
                code = proc.returncode
            return (
                f"status: ok\n"
                f"exit_code: {code}\n"
                f"elapsed_s: {time.time() - started:.1f}\n"
                f"log: {log_path}\n"
                f"--- output ---\n{_tail(body) if body.strip() else '(无输出)'}"
            )
        now = time.time()
        if now >= hard_deadline:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return (
                f"status: timeout\n"
                f"message: 超过 {eff_timeout}s 硬上限，已杀掉进程组\n"
                f"log: {log_path}\n"
                f"--- output ---\n{_tail(body) if body.strip() else '(无输出)'}"
            )
        if now >= deadline:
            return (
                f"status: running\n"
                f"job_id: {job_id}\n"
                f"pid: {proc.pid}\n"
                f"log: {log_path}\n"
                f"done: {done_path}\n"
                f"elapsed_s: {now - started:.1f}\n"
                f"next: 跑完后 {done_path} 会自动出现（内含 exit_code），"
                f"可直接用原生文件工具或内置终端读取；\n"
                f"      读进展 run(\"tail -n 100 {log_path}\")；终止 run(\"kill -TERM -{proc.pid}\")\n"
                f"--- output so far ---\n{_tail(body) if body.strip() else '(暂无输出)'}"
            )
        time.sleep(0.15)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
