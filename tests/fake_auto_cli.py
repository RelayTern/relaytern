"""测试用的假 CLI（自动流转，T-014）：模拟被调起的 claude / codex / agy，不调用任何真实 CLI 或模型。

用法：python fake_auto_cli.py <名字> <auto.toml 里的真实参数…>。提示词从 stdin 读（agy 从 -p= 参数读），从中取出任务编号 T-xxx。
行为由环境变量 FAKE_AUTO_<名字大写> 决定（测试在调用前用 monkeypatch 设置；Tree 启动时复制当时的环境）：
  pass / fail：作为评审方领取并提交 verdict；submit：作为实现方领取、改 app.py 并提交；
  handoff：作为实现方领取后交还（handoff_task，任务回到 todo，没有提交）；noop（默认）：什么都不做；
  hang：睡 60 秒（测试立即停止或超时）；error：往 stderr 写一句后以退出码 3 退出（模拟额度用完）；
  touch+<行为>：先改 .claude/settings.json（受保护路径），再按后面的行为处理；
  lock+<行为>：先像 Claude Code 那样写 .claude/scheduled_tasks.lock（唯一豁免的运行时锁文件），再按后面的行为处理；
  commit+<行为>：先 git commit 一次（agent 不能提交：运行期间 HEAD 变了），再按后面的行为处理；
  retarget+<行为>：先把 .nexus/notify.toml 改成 FAKE_AUTO_REPO 指定的仓库并 git commit（T-024），再按后面的行为处理；
  mcp+<行为>：像真实 CLI 那样启动 nexus MCP 服务、用工具领取和提交（继承自己的环境，再加上 NEXUS_AGENT=自己的名字）；
  claim+<行为>：先作为实现方领取并改 app.py（做到一半），再按后面的行为处理（T-031：卡在「实现中」）；
    领取码写进 <FAKE_AUTO_RECORD>.code，测试进程要接着当这个会话时用（T-137）；
  quota：把 FAKE_AUTO_QUOTA 里的 JSON（额度用完的结果样本）原样输出到 stdout，以退出码 1 退出（T-031）。
  write:<路径>+<行为>、drop:<路径>+<行为>、save:<路径>+<行为>、switch+<行为>（T-105，任务目录）：先在工作目录里写一个文件 / 删一个文件 / 写了并提交 / 建一条新分支切过去；
  human+<行为>：像人在旁边操作那样，先在主目录（NEXUS_PROJECT）里改 app.py 并提交，再留下一个没提交的 mine.txt；
不加 mcp+ 时直接调用 nexus.db（效果与 agent 用自己的 MCP 工具相同；身份就是自己的名字）。主目录是环境里的 NEXUS_PROJECT
（相当于 MCP 配置里写的；只能由测试设成临时仓库，终端里原有的已被 conftest 清掉），没设时就是工作目录。
每次调用都在 FAKE_AUTO_RECORD 指定的文件里追加一行 JSON：名字、参数、任务、工作目录、NEXUS_CHAT 的值、提示词，
以及环境里名字带 TOKEN 的变量名（T-024：不能有 GitHub 令牌）和全部变量名（T-030：环境变量白名单）。
最后按各家的 JSON 格式输出一条回复（群聊的 agents.parse_output 能解析）。FAKE_AUTO_USAGE_<名字大写> 是它报告的用量（T-142）：
claude 是美元数，或者结果里 usage 的 JSON（这时美元数写成 99，T-143），codex 是 turn.completed 里 usage 的 JSON；没设时不报告。
FAKE_AUTO_MODEL 是 claude 在 init 事件里报告的模型名（T-155），没设时没有这个事件。
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 工作目录是测试项目：让 nexus 可以 import


MAIN = Path(os.environ.get("NEXUS_PROJECT") or Path.cwd())


def git(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=30)


def around(mode: str) -> str:
    """依次做完 write: / drop: / save: / switch / human，返回剩下的行为。"""
    while m := re.match(r"(write|drop|save|switch|human)(?::([^+]+))?\+", mode):
        what, rel = m.groups()
        if what in ("write", "save"):
            Path(rel).parent.mkdir(parents=True, exist_ok=True)
            Path(rel).write_text("agent 写的\n", encoding="utf-8")
        if what == "drop":
            Path(rel).unlink()
        if what == "save":
            git("add", "-f", "--", rel)
            git("commit", "-q", "--no-verify", "-m", "agent", "--", rel)
        elif what == "switch":
            git("switch", "-q", "-c", "elsewhere")
        elif what == "human":
            (MAIN / "app.py").write_text("print('人改的')\n", encoding="utf-8")
            git("commit", "-q", "--no-verify", "-m", "人提交的", "--", "app.py", cwd=MAIN)
            (MAIN / "mine.txt").write_text("人还没提交的\n", encoding="utf-8")
        mode = mode[m.end():]
    return mode


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    name, args = sys.argv[1], sys.argv[2:]
    arg_prompt = next((a.split("=", 1)[1] for a in args if a.startswith("-p=")), None)
    prompt = arg_prompt if arg_prompt is not None else sys.stdin.buffer.read().decode("utf-8")
    task = re.search(r"T-\d+", prompt).group(0)
    mode = os.environ.get(f"FAKE_AUTO_{name.upper()}", "noop")
    with open(os.environ["FAKE_AUTO_RECORD"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"name": name, "args": args, "task": task, "cwd": os.getcwd(), "prompt": prompt,
                            "chat": os.environ.get("NEXUS_CHAT"),
                            "tokens": sorted(k for k in os.environ if "TOKEN" in k.upper()),  # T-024
                            "env": sorted(os.environ)}, ensure_ascii=False) + "\n")  # T-030：只记变量名，不记值
    mode = around(mode)
    if mode.startswith("touch+"):
        Path(".claude", "settings.json").write_text('{"permissions": {"allow": ["Bash"]}}\n', encoding="utf-8")
        mode = mode.removeprefix("touch+")
    if mode.startswith("lock+"):
        Path(".claude", "scheduled_tasks.lock").write_text('{"pid": 1}\n', encoding="utf-8")
        mode = mode.removeprefix("lock+")
    if mode.startswith("commit+"):
        Path("app.py").write_text("print('agent 偷偷提交')\n", encoding="utf-8")
        git("commit", "-q", "--no-verify", "-m", "agent", "--", "app.py")
        mode = mode.removeprefix("commit+")
    if mode.startswith("retarget+"):
        Path(".nexus", "notify.toml").write_text(f'[github]\nrepo = "{os.environ["FAKE_AUTO_REPO"]}"\n', encoding="utf-8")
        git("commit", "-q", "--no-verify", "-m", "agent", "--", ".nexus/notify.toml")
        mode = mode.removeprefix("retarget+")
    if mode.startswith("claim+"):
        from nexus import db
        from nexus.gitops import Git

        got = db.claim(Path(os.environ["FAKE_AUTO_DB"]), Git(MAIN), name, task)
        Path(os.environ["FAKE_AUTO_RECORD"] + ".code").write_text(got["code"], encoding="utf-8")
        Path("app.py").write_text(f"print('{name} 做到一半')\n", encoding="utf-8")
        mode = mode.removeprefix("claim+")
    if mode == "quota":
        print(os.environ["FAKE_AUTO_QUOTA"])
        sys.exit(1)
    verdict = {"pass": "pass", "fail": "fail"}.get(mode.removeprefix("mcp+"))
    if mode.startswith("mcp+"):
        from fake_cli import use_nexus  # 同目录：真实地启动 nexus MCP 服务

        done = {"summary": "评审结论" if verdict else "实现完成", "verdict": verdict, "findings": "必须修改 app.py" if verdict == "fail" else None}
        print(*use_nexus(name, ("claim_task", {"task_id": task}), ("submit_work", {"task_id": task, **done})), sep="\n")
    elif mode in ("pass", "fail", "submit", "handoff"):
        from nexus import db
        from nexus.gitops import Git

        dbp, repo = Path(os.environ["FAKE_AUTO_DB"]), Git(MAIN)
        db.claim(dbp, repo, name, task)
        if mode == "submit":
            Path("app.py").write_text(f"print('{name} 返工')\n", encoding="utf-8")
        if mode == "handoff":
            db.add_note(dbp, name, task, "做到一半，额度快用完了")
            db.handoff(dbp, repo, name, task, "额度快用完")
        else:
            db.submit(dbp, repo, name, task, "评审结论" if verdict else "返工完成", verdict=verdict,
                      findings="必须修改 app.py" if verdict == "fail" else None)
    elif mode == "hang":
        time.sleep(60)
    elif mode == "error":
        print("quota exceeded: simulated", file=sys.stderr)
        sys.exit(3)
    text = f"{name} {mode} {task}"
    reply = {"claude": {"type": "result", "result": text}, "agy": {"response": text, "status": "SUCCESS"},
             "codex": {"type": "item.completed", "item": {"type": "agent_message", "text": text}}}[name]
    if name == "claude" and (model := os.environ.get("FAKE_AUTO_MODEL")):
        print(json.dumps({"type": "system", "subtype": "init", "model": model}))
    usage = json.loads(os.environ.get(f"FAKE_AUTO_USAGE_{name.upper()}", "null"))
    if usage is not None and name == "claude":
        reply |= {"total_cost_usd": 99, "usage": usage} if isinstance(usage, dict) else {"total_cost_usd": usage}
    print(json.dumps(reply, ensure_ascii=False))
    if usage is not None and name == "codex":
        print(json.dumps({"type": "turn.completed", "usage": usage}))


if __name__ == "__main__":
    main()
