"""将已安装的 Nexus 接入另一个 Git 项目：python -m nexus.tools.attach PATH [--port N] [--name NAME]。"""
# 分成两步：plan() 只算出要改什么，write() 才写。命令行两步连着做；看板先给人看第一步的结果，确认后再写（nexus/setup.py）。

import argparse
import json
import os
import re
import shlex
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import NamedTuple

from nexus import exe
from nexus.chat.config import DEFAULT as CHAT_TEMPLATE
from nexus.config import project_slug
from nexus.db import NexusError
from nexus.lang import say

INSTALL = Path(__file__).resolve().parents[2]
PYTHON = (INSTALL / ".venv/Scripts/python.exe").as_posix()
PORT = 8766  # 写进 start-nexus.bat 的默认端口，只在单独启动时用；总入口启动子看板时自动分配
LOCAL = ".claude/settings.local.json"  # Claude Code 在这台电脑上的设置，不提交；自动调用不读它（T-154）
# 只忽略运行时数据、群聊记录和本机设置；.nexus/ 下的任务卡、CONFIRMED.md、auto.toml 需要提交。
GITIGNORE = f"runtime/\n.nexus/chat/\n{LOCAL}\n"
KINDS = ((".mcp.json", "连接 nexus 服务的配置"), (".codex/", "Codex 的项目配置"), (".claude/", "Claude Code 的项目配置"), (".agents/", "Antigravity 的项目配置"),
         (".gemini/", "Gemini 的项目配置"), (".nexus/", "RelayTern 的项目配置"), ("agents.", "写给 AI 的项目规则"), ("claude.", "写给 AI 的项目规则"), ("gemini.", "写给 AI 的项目规则"))


def append_block(old, block):
    if not block:
        return old
    separator = "\n" if old and not old.endswith("\n") else ""
    return old + separator + block.rstrip("\n") + "\n"


def add_lines(old, block):
    existing = set(old.splitlines())
    return append_block(old, "\n".join(line for line in block.splitlines() if line not in existing))


def reject_unsafe(text, module):
    # python -m 会先从当前目录（目标项目）导入。旧版本生成的原样内容已先替换，剩下没有 -P 的都是人改过的。
    # 先去掉引号、转义和续行符：-m "nexus.web"、-um nexus.web、-mnexus.web 等写法与原命令等价，都要认出来。
    plain = re.sub(r"[\"'`^\\]", "", text)
    # 第 1 组是紧挨在 -m 前面的 Python 选项，第 2 组是和 m 合写的选项字母（如 -Pm）。
    for found in re.finditer(rf"((?:\s+-(?:[XW]\s+)?\S+)*)\s+-([A-Za-z]*)m\s*{re.escape(module)}\b", plain):
        if "P" not in found[2] and not re.search(r"\s-[A-VYZa-z]*P", found[1]):
            raise ValueError(f"已有的 {module} 启动命令没有 -P，又不是旧版本生成的原样内容，与接入配置冲突；请人工加上 -P 或删除后重试")


def launcher(old, target, port, name=None):
    # 批处理里的双引号保护空格，%% 表示字面百分号。
    start = "@rem nexus.tools.attach\n@echo off\nsetlocal DisableDelayedExpansion\nchcp 65001 >nul\n"
    start += f'"{PYTHON.replace("%", "%%")}"'
    command = f' -m nexus.web --project "{target.replace("%", "%%")}" --port '
    name_arg = f' --name "{name}"' if name is not None else ""
    block = f"{start} -P{command}{port}{name_arg}\nendlocal\n"
    previous = re.compile(  # 旧版本生成的没有 -P
        r"(?m)^" + re.escape(start) + "(?: -P)?" + re.escape(command) + r'\d+(?: --name "[a-z0-9-]+")?\nendlocal(?:\n|$)'
    )
    reject_unsafe(previous.sub("", old, count=1), "nexus.web")
    if previous.search(old):
        return previous.sub(lambda _: block, old, count=1)
    return block + old


def is_legacy(current, server):
    """current 是否完全等于旧版本生成的 MCP 配置：只差 args 开头的 -P（最早的 Codex 配置也没有 env_vars）。"""
    if server.get("args", [])[:1] != ["-P"]:
        return False
    old = {**server, "args": server["args"][1:]}
    return current in (old, {k: v for k, v in old.items() if k != "env_vars"})


def merge_fields(current, required, on_add=None, path=()):
    for key, value in required.items():
        if key not in current:
            current[key] = value
            if on_add:
                on_add((*path, key), value)
        elif isinstance(current[key], dict) and isinstance(value, dict):
            if key == "nexus" and is_legacy(current[key], value):
                current[key]["args"].insert(0, "-P")
                if on_add:
                    on_add((*path, key, "args"), "-P")
            merge_fields(current[key], value, on_add, (*path, key))
        elif on_add and key == "env_vars" and isinstance(value, list) and isinstance(current[key], list):
            for name in value:
                if not any(item in current[key] for item in (name, {"name": name}, {"name": name, "source": "local"})):
                    current[key].insert(0, name)
                    on_add((*path, key), name)
        elif current[key] != value:
            raise ValueError(f"已有配置 {'.'.join((*path, key))} 与接入配置冲突")


def json_config(old, required=None, *, hook=None, allow=(), deny=()):
    data = json.loads(old) if old else {}
    if not isinstance(data, dict):
        raise ValueError("JSON 配置必须是对象")
    before = json.dumps(data)
    if required is not None:
        merge_fields(data, required)
    else:
        permissions = data.setdefault("permissions", {})
        # mcp__nexus 是接入的前提，即使模板的 allow 里没有也要保证存在。
        for key, rules in (("allow", ["mcp__nexus", *allow]), ("deny", deny)):
            entries = permissions.setdefault(key, [])
            entries.extend(rule for rule in rules if rule not in entries)
        groups = data.setdefault("hooks", {}).setdefault("PreToolUse", [])
        matcher = "Edit|Write|MultiEdit|NotebookEdit"
        matching = [group for group in groups if group.get("matcher") == matcher]
        legacy = {**hook, "command": hook["command"].replace(" -P -m nexus.hook_guard ", " -m nexus.hook_guard ", 1)}
        for group in matching:
            if legacy in group.get("hooks", []):
                group["hooks"][group["hooks"].index(legacy)] = hook
        for item in (item for group in groups for item in group.get("hooks", [])):
            if isinstance(item, dict):
                reject_unsafe(str(item.get("command", "")), "nexus.hook_guard")
        if not matching:
            groups.append({"matcher": matcher, "hooks": [hook]})
        elif not any(hook in group.get("hooks", []) for group in matching):
            matching[0].setdefault("hooks", []).append(hook)
        servers = data.setdefault("enabledMcpjsonServers", [])  # 写了它，信任目录以后不再问要不要启用 nexus，也就不会写 LOCAL（T-154）
        if not isinstance(servers, list):
            raise ValueError("enabledMcpjsonServers 必须是列表")
        servers.extend(name for name in ("nexus",) if name not in servers)
    return old if json.dumps(data) == before else json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def toml_value(value):
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k} = {toml_value(v)}" for k, v in value.items()) + "}"
    return json.dumps(value, ensure_ascii=False)


def insert_toml(old, keys, value, expected):
    # 既有表可能使用表头、点号键或内联表。只接受解析后恰好增加所需字段的插入。
    fields = [f"{'.'.join(keys[start:])} = {toml_value(value)}" for start in range(len(keys))]
    if keys in (("mcp_servers",), ("mcp_servers", "nexus")):
        fields.insert(0, "[mcp_servers.nexus]\n" + "\n".join(
            f"{k} = {toml_value(v)}" for k, v in expected["mcp_servers"]["nexus"].items()))
    positions = [(len(old), "\n" if old else "", "\n"), (0, "", "\n")]
    positions.extend((m.end(), "\n", "\n") for m in re.finditer(r"(?m)^\s*\[[^\n]+$", old))
    positions.extend((m.end(), "", "" if old[m.end():].lstrip().startswith("}") else ", ")
                     for m in re.finditer(r"\{", old))
    if keys[-1] in ("args", "env_vars") and isinstance(value, str):  # 往已有数组开头插入一项
        positions = [(m.end(), "", ", ") for m in re.finditer(r"\[", old)]
        fields = [toml_value(value)]
    for pos, left, right in positions:
        for field in fields:
            candidate = old[:pos] + left + field + right + old[pos:]
            try:
                if tomllib.loads(candidate) == expected:
                    return candidate
            except tomllib.TOMLDecodeError:
                continue
    raise ValueError(f"无法合并 TOML 配置 {'.'.join(keys)}")


def codex_config(old, server):
    data = tomllib.loads(old)

    def add_field(path, value):
        nonlocal old
        old = insert_toml(old, path, value, data)

    merge_fields(data, {"mcp_servers": {"nexus": server}}, add_field)
    return old


def advice(git, changed, task_dir=False):
    """自动流转因为受保护的文件停下以后，写给普通用户看的处理办法：每个文件是什么、能不能删（T-154）。changed 来自 scheduler.changes，
    git 是查出这些改动的目录，task_dir 表示它是任务目录。查不到文件提交过没有时，按不能删写。"""
    out = []
    for item in dict.fromkeys(re.sub(r"（(已提交|索引标记.*)）$", "", c) for c in changed[:8]):
        name = re.sub(r"(?s)（运行期间[从被].*）$|^（git 检查失败.*", "", item)  # 只去掉附加的说明：文件名里可以有括号
        try:
            old = name != "HEAD" and bool(name) and bool(git._text("ls-tree", "-z", "--name-only", "HEAD", "--", name))
        except NexusError:
            old = True
        if name == "HEAD":
            out.append("运行期间有新的提交：看一下最近的提交，没有问题就不用改")
        elif name == LOCAL and not old:
            out.append(f"{name} 是 Claude Code 在这台电脑上的设置，不用提交，可以删；" + (
                "看过内容没有问题，也可以留着" if name != item else "想留着，要先把 Claude Code 升级到支持 --setting-sources 的版本"))
        elif name:
            what = next((text for head, text in KINDS if name.casefold().startswith(head)), ".nexus/auto.toml 里写明要保护的文件")
            out.append(f"{name} 是{what}，" + ("请在任务目录里还原，要改规则请在主目录里改" if task_dir else "提交过，不要删；想留下改动就提交，不想要就还原" if old
                                             else "还没提交过；不需要就可以删，要留下就提交"))
    return "".join(f"{x}。" for x in out)


class Change(NamedTuple):
    path: Path
    before: bytes | None  # 原来的内容，没有这个文件是 None
    after: bytes | None  # 要写进去的内容，不用写的是 None
    status: str  # 新建 / 合并 / 跳过


class Plan(NamedTuple):
    project: Path
    slug: str
    plugin: str  # 由人执行的 Antigravity 插件安装命令
    changes: list[Change]


def plugin_command(project: Path, slug: str) -> str:
    return f'agy plugin install "{(project / f".agents/plugins/nexus-{slug}").as_posix()}"'


def plan(project, port, *, name=None, final=None) -> Plan:
    """第一步：只读，算出要改什么。目标不合要求、和已有配置冲突时抛 ValueError。
    final：文件先写在 project、以后整个搬到这里时（新建空项目，nexus/projects.py），写进配置的路径和名称按它算。"""
    project = project.resolve(strict=True)
    home = final or project
    git = subprocess.run([exe.git(project), "rev-parse", "--show-toplevel"], cwd=project, capture_output=True, encoding="utf-8", timeout=30)
    if git.returncode or Path(git.stdout.rstrip("\r\n")).resolve() != project or not (project / ".git").exists():
        raise ValueError("目标必须是 Git 仓库根目录")
    if not 1 <= port <= 65535:
        raise ValueError("端口应在 1 到 65535 之间")
    target = home.as_posix()
    slug = project_slug(home, name=name)
    if not slug:
        raise ValueError("目录名需包含 ASCII 字母或数字，或用 --name 指定包含 ASCII 字母或数字的项目名")
    pname = f"nexus-{slug}"
    plugin = f".agents/plugins/{pname}"

    def mcp(agent):
        # -P：不从当前目录（目标项目）导入，项目里的 mcp.py、nexus/ 等同名文件不会被加载
        return {"command": PYTHON, "args": ["-P", "-m", "nexus.mcp_server"],
                "env": {"NEXUS_AGENT": agent, "NEXUS_PROJECT": target}}

    permissions = json.loads((INSTALL / "templates/claude-settings.json").read_text(encoding="utf-8"))["permissions"]
    hook = {"type": "command",
            "command": f"{shlex.quote(PYTHON)} -P -m nexus.hook_guard --agent claude --project {shlex.quote(target)}"}
    template = (INSTALL / "templates/AGENTS.md").read_text(encoding="utf-8")

    def agent_protocol(old):
        for line in template.splitlines():
            if "<项目名>" in line:
                pattern = re.escape(line).replace("<项目名>", "[a-z0-9-]+")
                old = re.sub(rf"(?m)^{pattern}$", lambda _: line.replace("<项目名>", slug), old)
        return add_lines(old, template.replace("<项目名>", slug))

    confirmed = "# 已确认的事实与决策\n\n本文件只由人工维护，记录已确认的事实和决策；agent 只读。\n"
    files = {
        ".mcp.json": lambda old: json_config(old, {"mcpServers": {"nexus": mcp("claude")}}),
        ".codex/config.toml": lambda old: codex_config(old, {**mcp("codex"), "env_vars": ["NEXUS_CHAT"]}),
        f"{plugin}/plugin.json": lambda old: json_config(old, {"name": pname, "version": "1.0.0"}),
        f"{plugin}/mcp_config.json": lambda old: json_config(old, {"mcpServers": {"nexus": mcp("agy")}}),
        "AGENTS.md": agent_protocol,
        "CLAUDE.md": lambda old: add_lines(old, "@AGENTS.md"),
        ".claude/settings.json": lambda old: json_config(
            old, hook=hook, allow=permissions.get("allow", []), deny=permissions.get("deny", [])),
        ".nexus/CONFIRMED.md": lambda old: old or confirmed,
        ".gitignore": lambda old: add_lines(old, GITIGNORE),
        "start-nexus.bat": lambda old, custom=name: launcher(old, target, port, slug if custom is not None else None),
        ".nexus/chat.toml": CHAT_TEMPLATE,  # 看板首次启动也会生成，随接入文件一起提交才不会触发保护检查
        **{f".nexus/{f}": INSTALL / "templates" / f for f in ("auto.toml", "auto/first.md", "auto/implement.md", "auto/review.md")},
    }
    changes = []
    for name, render in files.items():
        path = project / name
        if path.resolve() != path or path.is_symlink():
            raise ValueError(f"{name} 经过链接，无法安全写入")
        if path.parent.exists() and not path.parent.is_dir():
            raise ValueError(f"{name} 的父路径不是目录")
        original = path.read_bytes() if path.exists() else None
        if isinstance(render, Path):  # 只补缺失的模板，已有文件（包括空文件）原样保留
            changes.append(Change(path, None, render.read_bytes(), "新建") if original is None else Change(path, original, None, "跳过"))
            continue
        raw = (original or b"").decode("utf-8-sig")
        old = raw.replace("\r\n", "\n")
        try:
            new = render(old)
        except (ValueError, TypeError, AttributeError) as err:
            raise ValueError(f"{name}: {err}") from err
        content = None
        if new != old or original is None:
            if "\r\n" in raw or (original is None and name.endswith(".bat")):
                new = new.replace("\n", "\r\n")
            encoding = "utf-8-sig" if (original or b"").startswith(b"\xef\xbb\xbf") else "utf-8"
            content = new.encode(encoding)
        changes.append(Change(path, original, content, "新建" if original is None else "跳过" if content is None else "合并"))
    return Plan(project, slug, plugin_command(home, slug), changes)


def write(change: Change) -> None:
    """第二步：写一个文件。先写临时文件再替换，不会留下只写了一半的文件；不用写的什么都不做。"""
    path = change.path
    if change.after is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(change.after)
        if path.exists():
            os.chmod(tmp.name, path.stat().st_mode)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def attach(project, port, *, name=None):
    planned = plan(project, port, name=name)
    for change in planned.changes:
        write(change)
        print(f"{say(change.status)} {change.path.relative_to(planned.project).as_posix()}")
    print(say("请先检查并提交接入文件（含 .nexus/auto.toml、.nexus/auto/ 下的三个模板和 .nexus/chat.toml），再开启自动流转。"))
    print(say(f"请人工执行：{planned.plugin}"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--name", help="指定用于插件和服务命名的项目名")
    args = parser.parse_args(argv)
    try:
        attach(args.project, args.port, name=args.name)
    except (NexusError, OSError, ValueError, subprocess.SubprocessError) as err:
        parser.exit(1, f"{say(str(err))}\n")


if __name__ == "__main__":
    main()
