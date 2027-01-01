"""环境检查（T-126）：.\\.venv\\Scripts\\python -P -m nexus.doctor。逐项显示「通过 / 不通过 / 无法确认」和处理办法，中文系统用中文，其他用英文（T-152，nexus/lang.py）。总入口的「设置 → 常规」也能运行它（hub.py 的 Check，T-145）。
只检查：不读凭据文件，不调用模型，不安装任何东西，不改任何配置。外部程序的输出只用来取版本号和「登录了没有」，原文一律不显示（里面可能有邮箱）。
REQUIRED 里的各项都通过时退出码是 0，否则是 1。本文件顶层只导入标准库和 lang.py：Python 太旧、nexus 的其他模块导入不了时，也能把原因说清楚。"""

import errno
import os
import re
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from nexus.lang import english, say  # 它也只导入标准库

INSTALL = Path(__file__).resolve().parents[1]
OK, BAD, UNKNOWN = "通过", "不通过", "无法确认"
TIMEOUT = 60  # 每条命令的上限（秒），和额度查询一样：有的 CLI 冷启动很慢
SYSTEM, PYTHON, GIT, REPO, DATA, PORT, PAIR = "Windows", "Python", "Git 命令", "安装目录", "数据目录", "看板端口", "跨厂商评审"
REQUIRED = (SYSTEM, PYTHON, GIT, REPO, PAIR)


class Tool(NamedTuple):
    key: str  # 命令名
    name: str
    login: str = ""  # 让人自己登录的办法
    group: str = ""  # 登录状态命令是「<命令名> <group> status」；不知道有没有时为空，从 --help 里找
    yes: str = ""  # 它的输出里表示已登录、没登录的写法（正则）
    no: str = ""


TOOLS = (
    Tool("claude", "Claude Code", "claude auth login（旧版本先运行 claude，再输入 /login）", "auth", r'"loggedIn"\s*:\s*true', r'"loggedIn"\s*:\s*false'),
    Tool("codex", "Codex CLI", "codex login", "login", r"^\s*Logged in\b", r"^\s*Not logged in\b"),
    Tool("agy", "Antigravity CLI", "agy（第一次运行时按提示登录）", "", r"^\s*(You are )?(logged|signed) in\b(?!\s*[:=])", r"^\s*(You are )?not (logged|signed) in\b"),
)
READS_LOGIN = r".*\b(show|display|check|print|view|get|report)s?\b.*\b(auth|log-?in|logged|sign-?in|signed)"  # 说明里写明是查看登录状态
SKIPS = set()  # 查过、认 --setting-sources 的 Claude Code 程序，见 skips_local
starter = lambda make: make()  # noqa: E731  外部程序都由它启动；在看板里运行时换成会登记进程树的，关闭看板时才能结束它们


def run(argv: list[str]) -> tuple[int, str]:
    """运行外部程序，返回（退出码，标准输出和标准错误）。环境变量白名单、进程树控制和 Nexus 调起 CLI 时相同。超时抛 TimeoutExpired。"""
    from nexus import exe, sandbox
    exe.prepare_children()  # 不搜当前目录；程序启动不了时直接报错，不弹窗口卡住
    code, out, err = sandbox._call(argv, Path.home(), {}, TIMEOUT, starter)
    return code, f"{out.decode('utf-8', 'replace')}\n{err.decode('utf-8', 'replace')}"


def checked(name: str, check, *args, hint: str = "") -> tuple[str, str, str]:
    """运行一项检查，返回（名称，结果，说明）。出任何错都只影响这一项，不显示异常原文。"""
    try:
        return (name, *check(*args))
    except subprocess.TimeoutExpired:
        why = f"超过 {TIMEOUT} 秒没有回应，已经结束它；请稍后重试"
    except Exception as e:
        why = f"检查时出错（{type(e).__name__}）；请先处理其他没有通过的项，再重试"
    return name, UNKNOWN, why + hint


def windows(system: str = os.name, version=getattr(sys, "getwindowsversion", None)) -> tuple[str, str]:
    if system != "nt":
        return BAD, "RelayTern 只支持 Windows；请换到 Windows 10 或 11 上使用"
    text = f"版本 {(v := version()).major}.{v.minor}.{v.build}"
    return (OK, text) if v.major >= 10 else (BAD, f"{text} 太旧；请升级到 Windows 10 或 11")


def python(version: tuple = tuple(sys.version_info[:3]), prefix: str = sys.prefix) -> tuple[str, str]:
    text = "版本 " + ".".join(map(str, version))
    if version < (3, 12):
        return BAD, f"{text} 太旧；请安装 Python 3.12 以上，再重新建立 .venv"
    if Path(prefix).resolve() != (INSTALL / ".venv").resolve():
        return UNKNOWN, rf"{text}，但它不是安装目录里 .venv 的 Python，看板用的可能是另一个；请在安装目录里用 .\.venv\Scripts\python 运行本检查"
    return OK, text


def installed(tool: Tool) -> tuple[str, str]:
    """程序的位置和版本。只显示版本号，不显示输出原文。"""
    from nexus.chat import agents
    program, problem = agents.locate(tool.key)
    if problem or not program:  # problem：位置不可信，原因和办法都在里面
        return BAD, problem or f"找不到 {tool.key} 命令；请按官方说明安装 {tool.name}，并确认它在 PATH 里，然后重新打开终端"
    try:
        code, out = run([program, "--version"])
    except OSError:
        return BAD, f"{program} 启动不了；请重新安装 {tool.name}"
    if code:
        return BAD, f"{program} 运行失败（退出码 {code}）；请重新安装 {tool.name}"
    if not (found := re.search(r"\d+\.\d+(\.\d+)*", out)):
        return UNKNOWN, f"{program} 能运行，但认不出版本号；请在终端运行 --version 看看是不是装错了程序"
    return OK, f"版本 {found[0]}，位置 {program}"


def git() -> tuple[str, str]:
    from nexus import exe
    return installed(Tool(exe.GIT, "Git for Windows"))


def repository() -> tuple[str, str]:
    from nexus import exe
    if not os.path.lexists(INSTALL / ".git"):
        return BAD, f"{INSTALL} 里没有 .git，看板启动不了（下载 ZIP 解压的就会这样）；请改用 git clone 下载"
    try:
        code, out = run([exe.git(), "-C", str(INSTALL), "rev-parse", "--show-toplevel"])
    except (exe.NexusError, OSError):
        return UNKNOWN, f"Git 用不了，没法核对；请先处理「{GIT}」那一项"
    if code:
        return BAD, f"Git 不认 {INSTALL} 是仓库（退出码 {code}）；请在这个目录里运行 git status 看原因，或者重新 git clone"
    if exe._key(Path(out.strip().splitlines()[0])) != exe._key(INSTALL):  # Git 返回的内容只用来比较，不显示
        return BAD, f"{INSTALL} 不是仓库根目录，它在另一个仓库里面；请把 RelayTern 单独 git clone 到一个目录"
    return OK, f"{INSTALL} 是 Git 仓库根目录"


def data_dir() -> tuple[str, str]:
    from nexus.chat.files import SAFE_PATH
    root = Path(os.environ.get("NEXUS_DATA_DIR", "").strip() or INSTALL.parent / "NexusData")
    if not root.is_absolute():
        return BAD, f"NEXUS_DATA_DIR={root} 不是绝对路径；请改成绝对路径，例如 D:\\NexusData"
    if not SAFE_PATH.fullmatch(str(root.resolve())):
        return BAD, f"{root} 的完整路径里有空格、中文或其他特殊字符，群聊不能贴图；请把 NEXUS_DATA_DIR 设成只有英文、数字的路径，例如 D:\\NexusData"
    return OK, str(root)


def port() -> tuple[str, str]:
    raw = os.environ.get("NEXUS_WEB_PORT", "").strip() or "8765"
    if not re.fullmatch(r"[0-9]{1,5}", raw) or not 1 <= int(raw) <= 65535:
        return BAD, "NEXUS_WEB_PORT 不是 1 到 65535 之间的整数；请改掉，或者删除这个变量，使用默认的 8765"
    try:
        socket.create_server(("127.0.0.1", int(raw))).close()
    except OSError as e:
        from nexus.tools.launch import answers
        if answers(INSTALL, int(raw)):
            return OK, f"{raw}，RelayTern 看板正在使用它"
        if e.errno in (errno.EADDRINUSE, errno.EACCES):  # EACCES：被独占，或者在 Windows 保留的端口段里
            return BAD, f"{raw} 被别的程序占用，或者被 Windows 保留；请关掉占用它的程序，再启动看板"
        return UNKNOWN, f"{raw} 试用失败（错误码 {e.errno}）；请检查安全软件有没有拦截本机连接，再重试"
    return OK, f"{raw} 空闲"


def logged_in(tool: Tool) -> tuple[str, str]:
    """先从 --help 确认这个版本有查询登录状态的命令才运行它：没有的话，CLI 可能把参数当成提示词，去调用模型。"""
    from nexus.chat import agents
    program, todo = agents.locate(tool.key)[0], f"请自己在终端登录：{tool.login}"
    code, text = (0, "") if tool.group else run([program, "--help"])
    listed = "" if code else "".join(re.split(r"^.*commands:?\s*$", text, maxsplit=1, flags=re.M | re.I)[1:])  # 命令清单
    for group in [tool.group] if tool.group else re.findall(r"^[ \t]+(auth|login)(?=\s)", listed, re.M):
        code, text = run([program, group, "--help"])
        if code == 0 and re.search(rf"usage:\s+\S*{tool.key}\S*\s+{group}\b", text, re.I) and re.search(r"^[ \t]+status\b" + ("" if tool.group else READS_LOGIN), text, re.M | re.I):
            break
    else:
        return UNKNOWN, f"没能从这个版本的 --help 里确认有查询登录状态的命令；没登录过的话，{todo}"
    code, text = run([program, group, "status"])
    if re.search(tool.no, text, re.M | re.I):
        return BAD, f"没有登录；{todo}"
    if code == 0 and re.search(tool.yes, text, re.M | re.I):
        return OK, "已登录"
    return UNKNOWN, f"{tool.key} {group} status 没有给出明确的结果（退出码 {code}）；没登录过的话，{todo}"


def skips_local(project: Path) -> bool:
    """本机的 Claude Code 认不认 --setting-sources，也就是自动调用能不能不读 .claude/settings.local.json（T-154）。只看 claude --help，不调用模型。
    认的记到程序文件换了为止；没查成的按不认处理，下次再查。"""
    from nexus.auto.usage import _stamp
    from nexus.chat import agents
    program, problem = agents.locate("claude", (project,))
    if problem or not program:
        return False
    if (key := _stamp(program)) not in SKIPS:
        with suppress(Exception):  # 启动不了、超时
            code, text = run([program, "--help"])
            if code == 0 and re.search(r"(?m)^\s*--setting-sources(?!\S)", text):
                SKIPS.add(key)
    return key in SKIPS


def both(tool: Tool) -> list[tuple[str, str, str]]:
    first, name = checked(tool.name, installed, tool), f"{tool.name} 登录"
    if first[1] != OK:
        return [first, (name, UNKNOWN, f"{tool.name} 用不了，没有查询；处理好以后，请自己在终端登录：{tool.login}")]
    return [first, checked(name, logged_in, tool, hint=f"。没登录过的话，请自己在终端登录：{tool.login}")]


def pair(tools: list[list[tuple[str, str, str]]]) -> tuple[str, str]:
    """能用的命令行工具够不够两家：能运行、而且没有查出「没有登录」的算能用。"""
    ready = [a[0] for a, b in tools if a[1] == OK and b[1] != BAD]
    text = f"能用的命令行工具有 {len(ready)} 家" + (f"（{'、'.join(ready)}）" if ready else "")
    if len(ready) >= 2:
        return OK, text + ("；其中登录状态无法确认的，请自己确认已经登录" if any(a[0] in ready and b[1] == UNKNOWN for a, b in tools) else "")
    return (UNKNOWN if len(ready) + sum(a[1] == UNKNOWN for a, _ in tools) >= 2 else BAD), f"{text}，跨厂商评审至少要两家；请先处理上面没有通过的命令行工具"


def shown(text: str) -> str:
    """输出前的最后一道：用户目录（路径里有 Windows 账号名）换成 %USERPROFILE%，其他用户目录里的账号名和邮箱换成 ***。"""
    home = [re.escape(p) for p in re.split(r"[\\/]+", os.path.expanduser("~"))]
    if len(home) > 1 and home[-1]:
        text = re.sub(r"[\\/]+".join(home) + r"(?![A-Za-z0-9_.~-])", "%USERPROFILE%", text, flags=re.I)
    text = re.sub(r"([A-Z]:[\\/]+Users[\\/]+)(?!Public\b)[^\\/，；。（）\n]+", r"\1***", text, flags=re.I)
    return re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "***", text)


def inspect() -> dict:
    """运行全部检查。返回能不能用（ok）、结论（text）和每一项的名称、结果、说明（items），都已经去掉个人信息。命令行和看板都用它，两边逐项一致。"""
    items = [checked(name, check) for name, check in
             ((SYSTEM, windows), (PYTHON, python), (GIT, git), (REPO, repository), (DATA, data_dir), (PORT, port))]
    with ThreadPoolExecutor(len(TOOLS)) as pool:
        tools = list(pool.map(both, TOOLS))
    items += [item for two in tools for item in two] + [checked(PAIR, pair, tools)]
    rest = [name for name, state, _ in items if state != OK]
    if stop := [name for name in rest if name in REQUIRED]:
        text = f"结论：现在还不能用 RelayTern。原因见上面这几项：{'、'.join(stop)}。处理好以后再运行一次。"
    else:
        text = "结论：可以用 RelayTern。" + (f"另外请看一下这几项：{'、'.join(rest)}。" if rest else "")
    return {"ok": not stop, "text": text, "items": [{"name": name, "state": state, "text": shown(why)} for name, state, why in items]}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    print(say("正在检查，可能要一两分钟……"), flush=True)
    result = inspect()
    for item in result["items"]:
        print(f"[{say(item['state'])}] {say(item['name'])}{': ' if english() else '：'}{say(item['text'])}")
    print(f"\n{say(result['text'])}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
