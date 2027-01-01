"""测试用的假 CLI：模拟 claude / codex / agy 的非交互输出格式。

用法：python fake_cli.py <claude|codex|agy> <真实 CLI 的参数…> [-p={prompt}]
测试里成员命令就是真实的只读命令（要过只读白名单），启动时由 test_chat 把可执行文件换成本脚本。
真实参数是该 CLI 的只读命令时（见 READONLY），回复末尾带「[只读]」。
额外的模拟参数放在环境变量 FAKE_CLI_<名字大写> 里（例如 FAKE_CLI_CLAUDE="--rc 3"），不出现在成员命令里。
prompt 从 stdin 读（或 -p= 参数）。根据「需要你回复的消息」里的关键词决定行为：
  失败（或参数里有 --fail）→ 退出码 2；超时 → 睡 30 秒；慢 → 睡 1.5 秒；接力 → @下一个成员；空 → 输出空回复；
  孙进程 → 启动一个睡 60 秒的子进程（pid 写到环境变量 FAKE_CLI_PIDFILE 指定的文件）后睡 60 秒；
  孤儿 → 启动一个继承 stdout/stderr、睡 60 秒的子进程（pid 同上，父进程 pid 写到 <文件>.parent），
  然后父进程正常输出并立即退出（后代仍占着管道）。FAKE_CLI_PIDFILE 里的 {name} 会换成成员名（并行时各写各的）。
  工作目录 → 回复里带上当前工作目录；看见 → 回复里带上 prompt 里能看到几条「收到」回复；
  环境 → 回复里带上 NEXUS_CHAT 的值；
  实际模型 → claude 的结果里带上 modelUsage：主要用 real-model，另有一个后台小任务用 small-model（T-155）；
  领取 T-xxx → 像真实 CLI 按插件配置那样启动 nexus MCP 服务（继承自己的环境，再加上 NEXUS_AGENT），
  调用 claim_task，把工具返回的文字带进回复。
参数里有 --rc N 时，正常输出后以退出码 N 退出；有 --sleep N 时先睡 N 秒。
摘要请求（含「压缩成摘要」）→ 返回「摘要：…」。
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

NEXT = {"claude": "Codex", "codex": "Antigravity", "agy": "Claude"}
READONLY = {  # SPEC 第 12 节规定的只读参数（必须连续出现）
    "claude": [["-p"], ["--permission-mode", "default"], ["--disallowedTools", "Edit", "Write", "NotebookEdit", "Bash"],
               ["--strict-mcp-config"]],
    "codex": [["exec"], ["--sandbox", "read-only"]],
    "agy": [["--mode", "plan"]],
}


def is_readonly(name: str, args: list[str]) -> bool:
    def has(seq: list[str]) -> bool:
        return any(args[i:i + len(seq)] == seq for i in range(len(args)))
    return not any("--dangerously" in a for a in args) and all(has(seq) for seq in READONLY[name])


def pidfile(name: str) -> str:
    return os.environ["FAKE_CLI_PIDFILE"].replace("{name}", name)


def spawn_sleeper(name: str, **io) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **io)
    with open(pidfile(name), "w", encoding="utf-8") as f:
        f.write(str(child.pid))


def call_nexus(name: str, tool: str, **args) -> str:
    return use_nexus(name, (tool, args))[0]


def use_nexus(name: str, *calls: tuple[str, dict]) -> list[str]:
    """模拟 CLI 通过插件启动 nexus MCP 服务：子进程继承 CLI 自己的环境（群聊设置的 NEXUS_CHAT 也在里面）。
    一个会话里的几次调用都用同一个服务进程，领取的任务只有它能提交（T-137）。"""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run() -> list[str]:
        params = StdioServerParameters(command=sys.executable, args=["-m", "nexus.mcp_server"],
                                       env={**os.environ, "NEXUS_AGENT": name}, cwd=str(Path(__file__).parents[1]))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            results = [await session.call_tool(tool, args) for tool, args in calls]
            return [("工具错误：" if res.isError else "工具结果：") + res.content[0].text for res in results]
    return asyncio.run(asyncio.wait_for(run(), timeout=60))


def main() -> None:
    name = fmt = sys.argv[1]
    args = sys.argv[2:] + os.environ.get(f"FAKE_CLI_{name.upper()}", "").split()
    readonly = is_readonly(name, args)
    arg_prompt = next((a[3:] for a in args if a.startswith("-p=")), None)
    prompt = arg_prompt if arg_prompt is not None else sys.stdin.buffer.read().decode("utf-8")
    trigger = prompt.split("## 需要你回复的消息", 1)[-1]

    if "--sleep" in args:
        time.sleep(float(args[args.index("--sleep") + 1]))
    if "压缩成摘要" in prompt:
        reply = f"摘要：共 {prompt.count('[#')} 条记录"
    elif "--plan" in args:
        retry = "只重发完整的修正方案" in trigger
        dep = "T8" if "--invalid" in args and not (retry and "--fix" in args) else "无"
        reply = f"T1：列表\n范围：看板\n验收标准：可查看\n依赖：{dep}"
        if "--long-plan" in args and not retry:
            reply = reply.replace("看板", "看板" * 2100)
        if "--mention" in args:
            reply += "@所有人" if dep == "T8" else "\n人工验收：@所有人"
    elif "失败" in trigger or "--fail" in args:
        print("boom: simulated failure", file=sys.stderr)
        sys.exit(2)
    elif "空回复" in trigger:
        reply = ""
    elif "孙进程" in trigger:
        spawn_sleeper(name)
        time.sleep(60)
        reply = "不应该走到这里"
    elif "孤儿" in trigger:
        sys.stdout.flush()
        spawn_sleeper(name, stdout=sys.stdout.fileno(), stderr=sys.stderr.fileno())
        with open(pidfile(name) + ".parent", "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        reply = f"{name} 孤儿"
    else:
        if "超时" in trigger:
            time.sleep(30)
        if "慢" in trigger:
            time.sleep(1.5)
        reply = f"{name} 收到"
        if readonly:
            reply += " [只读]"
        if "## 早期对话摘要" in prompt:
            reply += " [有摘要]"
        if "接力" in trigger:
            reply += f" @{NEXT[name]} 接力"
        if "工作目录" in trigger:
            reply += f" 工作目录={os.getcwd()}"
        if "环境" in trigger:
            reply += f" NEXUS_CHAT={os.environ.get('NEXUS_CHAT')}"
        if task := re.search(r"领取 (T-\d+)", trigger):
            reply += " " + call_nexus(name, "claim_task", task_id=task.group(1))
        if "看图" in trigger:  # 图片参数（codex 的 --image=）和提示词里的路径（claude 的 Read）：确认真的能读到 PNG
            imgs = [a.split("=", 1)[1] for a in args if a.startswith("--image=")]
            imgs += [line.split()[-1] for line in trigger.splitlines() if line.startswith("- ")]  # 「- #41-1 <路径>」
            dirs = [a.split("=", 1)[1] for a in args if a.startswith("--add-dir=")]
            ok = all(open(p, "rb").read(8) == b"\x89PNG\r\n\x1a\n" for p in imgs)
            reply += f" [看到 {len(imgs)} 张 ok={ok} add-dir={len(dirs)} 看不到={'你看不到' in trigger}]"
        if "看见" in trigger:
            reply += f" [看见 {prompt.split('## 需要你回复的消息')[0].count('收到')} 条]"
        if "代码" in trigger:
            reply += "\n```python\n@decorator  # @Codex 在代码块里不算\nprint('hi')\n```"

    out = sys.stdout.buffer
    if fmt == "claude":
        data = {"type": "result", "is_error": False, "result": reply, "total_cost_usd": 0.01,
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 3}}
        if "坏用量" in trigger:  # 报告不合格的用量：输出 NaN、负数和小数（json.dumps 写成 NaN）
            data.update(total_cost_usd=float("nan"), usage={"input_tokens": -1, "output_tokens": 2.5})
        if "实际模型" in trigger:
            data["modelUsage"] = {"small-model": {"outputTokens": 1}, "real-model": {"outputTokens": 30}}
        out.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    elif fmt == "codex":
        for ev in ({"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
                   {"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 4}}):
            out.write((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8"))
    else:
        data = {"status": "SUCCESS", "response": reply, "usage": {"input_tokens": 30, "output_tokens": 5}}
        out.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    out.flush()
    if "--rc" in args:
        sys.exit(int(args[args.index("--rc") + 1]))


if __name__ == "__main__":
    main()
