"""群聊配置：读取 <项目>/.nexus/chat.toml，不存在时从 default.toml 复制生成（SPEC 第 12 节）。
项目群（kind=project）用成员的 command 和 role；通用群（kind=general）用 general_command 和 [general] 的角色与规则。"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path

from nexus.auto_config import DEFAULT_WINDOW
from nexus.db import NexusError

DEFAULT = Path(__file__).with_name("default.toml")
FORMATS = ("claude", "codex", "agy", "text")
GROUP_ID = re.compile(r"[A-Za-z0-9_-]+")  # 群 id（项目群和通用群同一套校验）：只能是 ASCII，用作文件名和目录名
RESERVED = re.compile(r"con|prn|aux|nul|(com|lpt)[0-9¹²³]", re.I)  # Windows 保留名称（含 COM¹ 这类上标数字的变体）
AVATAR = re.compile(r"(?!.*\.\.)\w[\w .()-]*\.(png|jpg|webp|svg)", re.I)  # 头像：纯文件名（没有 / \ : 和 ..），只允许这几种扩展名
MAX_IMAGES = 10  # [chat] max_images（每条消息最多贴几张图）的上限；默认 8（与 default.toml 一致）
MAX_INT = 2**53 - 1  # 页面（JavaScript 的 Number）能精确表示的最大整数：消息 id、续页游标和 token 数都不能超过它


@dataclass(frozen=True)
class Member:
    key: str
    name: str
    color: str
    aliases: tuple[str, ...]
    role: str
    command: tuple[str, ...]  # 只读命令：群聊成员一律只读，改代码必须走 nexus 任务
    format: str
    timeout_sec: float
    kind: str = "project"  # 所在群的类型（project / general），或自动流转的角色（review / implement，T-014）：白名单按它决定
    image: str = "none"  # 能不能看图：arg = 官方图片参数；path = 提示词里写路径并 --add-dir；none = 看不到
    avatar: str = ""  # 头像文件名（数据目录的 avatars/ 下）；没配置或不符合 AVATAR 时为空，页面显示字母头像
    extra: tuple[str, ...] = ()  # 校验之后追加的参数，只由 Nexus 自己给出（自动流转：Claude 的 --mcp-config、--add-dir）
    model: str = ""  # 校验之后换上的模型名，同样只由 Nexus 自己给出（API 接入里填的，T-141）；空串：用命令里原来的
    compact_window: int = DEFAULT_WINDOW  # 仅 Claude 子进程使用


@dataclass(frozen=True)
class ChatConfig:
    group: str
    max_consecutive_ai: int
    recent_messages: int
    summary_batch: int
    summarizer: str | None  # 摘要成员未启用时为 None：不做旧消息摘要
    everyone: tuple[str, ...]
    members: dict[str, Member]  # 只含通过只读校验、已启用的成员
    rejected: tuple[tuple[str, str], ...] = ()  # (成员 key, 拒绝原因)：命令不符合只读要求，未启用
    kind: str = "project"  # project | general
    rules: str = ""  # 通用群规则；项目群为空，用 runner.RULES
    max_images: int = 8  # 每条消息最多贴几张图（1–MAX_IMAGES）


# 参数取值（包括 --disallowedTools 的工具名、codex -c 的键和值）只允许这些字符：可执行文件只能写裸名称、由程序用 PATH
# 解析，实际启动的可能是 .cmd（例如 npm 装的 claude.cmd），这样 cmd.exe 也没有可利用的特殊字符（& | ^ % " < > 空格等）。
SAFE = re.compile(r"[A-Za-z0-9_.:-]+")
PROMPT = ("{prompt}",)  # 唯一的例外：agy 的 -p={prompt} 占位符（prompt 走参数时 invoke 拒绝 .cmd/.bat）
MODEL = re.compile(r"[A-Za-z0-9][\w.:-]*")  # 模型名：不能以 - 开头
EFFORT = ("low", "medium", "high", "xhigh", "max")
CODEX_NEXUS_APPROVAL = "mcp_servers.nexus.default_tools_approval_mode=approve"


def _tools(*allowed: str):
    """工具名（多个工具分开写）。allowed 为空 = 任意名字（只用于禁用列表：多禁用只会更严格）。"""
    return lambda v: not allowed or v in allowed


def _codex_config(v: str) -> bool:
    """codex -c key=value（value 不是合法 TOML 时按原样字符串处理，见 codex --help）：只允许下面列出的键和取值。"""
    if v == CODEX_NEXUS_APPROVAL:
        return True  # 群聊的写工具由 Nexus 服务按 NEXUS_CHAT 拒绝
    key, eq, val = v.partition("=")
    check = {"model_reasoning_effort": ("low", "medium", "high", "xhigh", "max", "ultra"),  # 经 codex debug models 核实
             "web_search": ("disabled", "cached", "indexed", "live"), "project_doc_max_bytes": re.compile(r"\d+")}.get(key)
    return bool(eq) and check is not None and SAFE.fullmatch(val) is not None and _ok(check, val)


# 只读白名单（SPEC 第 12 节，参数都经各家 --help 核实）：选项（别名用 | 分隔，第一个是正式名；末尾 ... 表示可变参数，一直取到下一个选项为止）→
# 允许的取值：None = 开关，元组 = 只能是其中之一，正则 = 整体匹配，函数 = 自定义校验。没列出的选项、取值和位置参数一律拒绝（例如 Claude 的 --worktree、Codex 的 --output-last-message 会让 CLI 自己写文件）。
ALLOW = {
    "claude": {"-p|--print": None, "--strict-mcp-config": None, "--safe-mode": None, "--no-session-persistence": None,
               "--output-format": ("json", "stream-json"), "--verbose": None, "--permission-mode": ("default",), "--effort": EFFORT, "--model": MODEL,
               "--disallowedTools|--disallowed-tools...": _tools(), "--tools...": _tools("WebSearch", "WebFetch")},
    "codex": {"--json": None, "--skip-git-repo-check": None, "--ephemeral": None, "--ignore-user-config": None,
              "--sandbox|-s": ("read-only",), "--model|-m": MODEL, "-c|--config": _codex_config,
              "--disable": ("plugins", "apps", "shell_tool", "skill_search")},
    "agy": {"--output-format": ("json",), "--mode": ("plan",), "-p|--print|--prompt": PROMPT,
            "--model": MODEL, "--effort": EFFORT, "--sandbox": None},  # 实测 --disable-slash-commands 会让 plan 失效
}
WRITE = {"claude": {"--permission-mode": ("default", "acceptEdits")}, "codex": {"--sandbox|-s": ("read-only", "workspace-write")}}
IMAGE = {"claude": ("path", "none"), "codex": ("arg", "none"), "agy": ("none",), "text": ("none",)}  # 第一个是默认值
REQUIRED = {"claude": ("-p", "--permission-mode", "--disallowedTools", "--strict-mcp-config"),
            "codex": ("--sandbox",), "agy": ("--mode", "-p")}
ALSO_DENIED = ("PowerShell", "Monitor")  # Claude 另外两个能运行命令的工具：配置里不要求写，启动时由 launch_command 补上（T-117）
GENERAL_REQUIRED = {"claude": ("--safe-mode",)}  # 通用群另外必需：不加载 CLAUDE.md、hook、插件和 MCP 服务器


def _ok(check, v: str) -> bool:
    if isinstance(check, tuple):
        return v in check
    return check.fullmatch(v) is not None if isinstance(check, re.Pattern) else check(v)


def _scan(allow: dict, args: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """按白名单解析参数（支持「--x v」和「--x=v」），返回 ({正式名: [取值…]}, 位置参数)；不在白名单里抛 ValueError。"""
    spec: dict[str, tuple] = {}
    for key, check in allow.items():
        names = key.removesuffix("...").split("|")
        spec.update(dict.fromkeys(names, (names[0], key.endswith("..."), check)))
    found: dict[str, list[str]] = {}
    pos: list[str] = []
    i = 0
    while i < len(args):
        a, i = args[i], i + 1
        if a == "-" or not a.startswith("-"):
            pos.append(a)
            continue
        name, eq, val = a.partition("=")
        if name not in spec:
            raise ValueError(f"不允许使用 {name}（不在只读白名单里）")
        canon, many, check = spec[name]
        if check is None and eq:
            raise ValueError(f"{name} 是开关，不能带值")
        vals = [val] if eq else []
        if check is not None and not eq:
            if i >= len(args) or args[i].startswith("-"):
                raise ValueError(f"{name} 缺少取值")
            vals, i = [args[i]], i + 1
        while many and i < len(args) and not args[i].startswith("-"):
            vals, i = vals + [args[i]], i + 1
        if bad := [v for v in vals if not _ok(check, v)]:  # 用列表判断：空字符串取值也要拒绝
            raise ValueError(f"{canon} {'必须是' if len(check) == 1 else '只能是'} {' / '.join(check)}，当前有 {bad[0]!r}"
                             if isinstance(check, tuple) else f"{canon} 的取值 {bad[0]!r} 不在只读白名单里")
        if bad := [v for v in vals if check not in (PROMPT, _codex_config) and not SAFE.fullmatch(v)]:
            raise ValueError(f"{canon} 的取值 {bad[0]!r} 含有不允许的字符（只能是字母、数字和 _ . : -）")
        found.setdefault(canon, []).extend(vals)
    return found, pos


def readonly_problem(fmt: str, command: tuple[str, ...], kind: str = "project") -> str | None:
    """按白名单检查成员的实际命令（SPEC 第 12 节）：确认只读返回 None，否则返回原因。kind=review（自动评审）与项目群相同；
    kind=implement（自动返工，SPEC 第 14 节）只多允许 WRITE 里写文件的取值，Claude 也不必禁用 Edit Write NotebookEdit Bash。"""
    if fmt not in ALLOW:
        return f"format={fmt!r} 无法确认命令是否只读（只支持 claude / codex / agy）"
    if command[0] != fmt:  # 实际路径由 invoke 用 shutil.which 解析
        return f"可执行文件只能写裸名称 {fmt}（不能带路径或扩展名），当前是 {command[0]!r}"
    args = list(command[1:])
    if fmt == "codex" and args[:1] != ["exec"]:
        return "必须是 codex exec …（不允许其他子命令，也不允许把选项放在 exec 前面）"
    try:
        found, pos = _scan({**ALLOW[fmt], **WRITE.get(fmt, {})} if kind == "implement" else ALLOW[fmt], args[1:] if fmt == "codex" else args)
    except ValueError as e:
        return str(e)
    if fmt == "claude" and ("stream-json" in found.get("--output-format", [])) != ("--verbose" in found):
        return "stream-json 与 --verbose 必须一起使用"
    if kind == "general" and CODEX_NEXUS_APPROVAL in found.get("-c", []):
        return "RelayTern 工具免审批只允许用于项目群"
    if extra := [p for p in pos if not (fmt == "codex" and p == "-")]:  # 只有 codex 的 -（从 stdin 读 prompt）
        return f"不允许位置参数 {extra[0]!r}"
    if missing := next((n for n in REQUIRED[fmt] + GENERAL_REQUIRED.get(fmt, ()) * (kind == "general")
                        if n not in found and (kind, n) != ("implement", "--disallowedTools")), None):
        return f"缺少 {missing}"
    denied = set(found.get("--disallowedTools", []))
    if fmt == "claude" and kind != "implement" and (lack := [t for t in ("Edit", "Write", "NotebookEdit", "Bash") if t not in denied]):
        return f"--disallowedTools 缺少 {' '.join(lack)}"
    return None


def _with_model(command: tuple[str, ...], model: str) -> tuple[str, ...]:
    """去掉 Claude、Codex 命令里原来的模型名，换成 model（api.MODEL 核对过：没有空格和 cmd.exe 的特殊字符，不以 - 开头）。"""
    head, out, skip = 2 if command[0] == "codex" else 1, [], False
    for a in command[head:]:
        name, eq, _ = a.partition("=")
        if skip or name in ("--model", "-m"):
            skip = not skip and not eq  # 「--model X」分开写时，下一个参数是它的取值
        else:
            out.append(a)
    return (*command[:head], "--model", model, *out)


def launch_command(m: Member) -> tuple[str, ...]:
    """实际启动用的命令（T-117）：只读的 Claude（自动评审、项目群、通用群）在 --disallowedTools 里补上 ALSO_DENIED 中没写的工具，
    所以旧配置不用改；返工、第一次实现（kind=implement）和其他 CLI 原样返回。启动（agents.invoke）和调用日志都用这里的结果。
    「--disallowedTools=X」拆成两个参数：写成 = 时，后面的工具名不一定会被当作它的取值。"""
    command = _with_model(m.command, m.model) if m.model else m.command
    if m.format != "claude" or m.kind == "implement":
        return command
    out, denied, end, on = [], set(), None, False
    for a in command:
        parts = [a]
        if a.startswith("-"):
            name, eq, val = a.partition("=")
            on = name in ("--disallowedTools", "--disallowed-tools")
            parts = [name, val] if on and eq else parts
        out += parts
        if on:
            denied.update(parts)
            end = len(out)
    if end is not None:  # 没有这个选项的命令过不了 readonly_problem，不会启动
        out[end:end] = [t for t in ALSO_DENIED if t not in denied]
    return tuple(out)


def _member(key: str, m: dict, kind: str = "project") -> Member:
    command = tuple(m.get("command") or ())
    if not command:
        raise NexusError(f"群聊配置里成员 {key} 缺少 command；请在 .nexus/chat.toml 里补上。")
    fmt = m.get("format", "text")
    if fmt not in FORMATS:
        raise NexusError(f"成员 {key} 的 format={fmt!r} 无效；只能是 {' / '.join(FORMATS)}。")
    timeout = float(m.get("timeout_sec", 180 if fmt == "agy" else 600))
    if timeout <= 0:
        raise NexusError(f"成员 {key} 的 timeout_sec 必须大于 0。")
    if (image := m.get("image", IMAGE[fmt][0])) not in IMAGE[fmt]:
        raise NexusError(f"成员 {key} 的 image={image!r} 无效；format={fmt} 只能是 {' / '.join(IMAGE[fmt])}。")
    avatar = a if isinstance(a := m.get("avatar"), str) and AVATAR.fullmatch(a) else ""  # 不合格不报错，群聊照常启动
    return Member(key=key, name=m.get("name", key), color=m.get("color", "#888888"), aliases=tuple(m.get("aliases") or (key,)),
                  role=m.get("role", "").strip(), command=command, format=fmt, timeout_sec=timeout, kind=kind, image=image, avatar=avatar)


def _general(data: dict) -> tuple[dict, str]:
    """通用群：成员改用 general_command 和中性角色，规则换成通用群规则；chat.toml 没写的取 default.toml。"""
    base = tomllib.loads(DEFAULT.read_text(encoding="utf-8"))
    gen = {**base["general"], **data.get("general", {})}
    members = {k: {**m, "role": gen["role"].replace("{name}", m.get("name", k)),
                   "command": m.get("general_command") or base["members"].get(k, {}).get("general_command") or m.get("command")}
               for k, m in data.get("members", {}).items()}
    return {**data, "members": members}, gen["rules"].strip()


def parse(data: dict, kind: str = "project") -> ChatConfig:
    data, rules = _general(data) if kind == "general" else (data, "")
    chat = data.get("chat", {})
    configured = {k: _member(k, v, kind) for k, v in data.get("members", {}).items()}
    if not configured:
        raise NexusError("群聊配置里没有任何成员；请检查 .nexus/chat.toml 的 [members.*]。")
    problems = {k: readonly_problem(m.format, m.command, kind) for k, m in configured.items()}
    members = {k: m for k, m in configured.items() if not problems[k]}
    summarizer = str(chat.get("summarizer", next(iter(configured))))
    if summarizer not in configured:
        raise NexusError(f"summarizer={summarizer!r} 不是群成员；请改成 {' / '.join(configured)} 之一。")
    cfg = ChatConfig(
        group=str(chat.get("group", "main")), kind=kind, rules=rules, members=members, max_images=chat.get("max_images", 8),
        max_consecutive_ai=int(chat.get("max_consecutive_ai", 3)), recent_messages=int(chat.get("recent_messages", 20)),
        summary_batch=int(chat.get("summary_batch", 20)), summarizer=summarizer if summarizer in members else None,
        everyone=tuple(chat.get("everyone", ("所有人", "all"))), rejected=tuple((k, p) for k, p in problems.items() if p))
    if cfg.max_consecutive_ai < 1 or cfg.recent_messages < 1 or cfg.summary_batch < 1:
        raise NexusError("群聊配置里 max_consecutive_ai、recent_messages、summary_batch 都必须大于 0。")
    if type(cfg.max_images) is not int or not 1 <= cfg.max_images <= MAX_IMAGES:
        raise NexusError(f"群聊配置里 max_images={cfg.max_images!r} 无效：每条消息最多贴几张图，只能是 1 到 {MAX_IMAGES} 之间的整数。")
    if not valid_id(cfg.group):
        raise NexusError(f"群名 {cfg.group!r} 只能包含 ASCII 字母、数字、- 和 _，也不能是 Windows 保留名称（CON、NUL、COM1 等）。")
    return cfg


def number(v, what: str = "", *, real: bool = False, text: bool = False) -> int | float | None:
    """数值字段的统一校验（接口参数、历史记录、CLI 报告的用量共用）。默认必须是 0 到 2^53-1 的整数，bool、浮点和字符串都不算（text=True 时
    URL 里的纯 ASCII 数字也算）；real=True 时必须是有限的非负数（费用 cost_usd）。不合格时返回 None（记为空，不保留原值）；给了 what（接口参数的名字）就抛 NexusError，接口返回 400。"""
    if text and isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= 16:
        v = int(v)
    ok = (type(v) in (int, float) and 0 <= v < math.inf) if real else (type(v) is int and 0 <= v <= MAX_INT)
    if not ok and what:
        raise NexusError(f"{what} 必须是 0 到 {MAX_INT} 之间的整数（收到的是 {v!r:.40}）。")
    return v if ok else None


def valid_id(gid: str) -> bool:
    """群 id 的校验（项目群和通用群同一套）：ASCII 字母数字、- 和 _，不能是 Windows 保留名称。"""
    return GROUP_ID.fullmatch(gid) is not None and RESERVED.fullmatch(gid) is None


def group_id(name: str) -> str:
    """由显示名生成通用群 id（ASCII，用作目录名）：字母数字转小写，其余连续字符变成 -；名字里有非 ASCII 字符，或者结果是 Windows 保留名称（CON、NUL、COM1 等）时加上名字的短哈希，得到稳定、合法、能建目录的 id。"""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24].strip("-")
    plain = name.isascii() and valid_id(base)
    return base if plain else f"{base or 'g'}-{hashlib.sha1(name.encode()).hexdigest()[:6]}"


def load(project: Path) -> dict:
    """（看板启动时调用）读 chat.toml 并按项目群校验一遍，返回原始数据（各个群再按自己的 kind 解析）。"""
    path = project / ".nexus" / "chat.toml"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(DEFAULT, path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise NexusError(f"{path} 不是合法的 TOML：{e}；请修正后重启看板。") from None
    parse(data)
    return data
