"""流程配置和规则来源（T-099，docs/design/github-flow.md 第 1.1、7.2 节）。

自动流转（auto.toml 和模板）、提醒（notify.toml）、流程配置（flow.toml）和追加的受保护路径都只读已提交的版本，读取都经过 show()。
- rules() 定下这一次用哪个提交（规则提交），之后都从这个提交读，不会混用两个版本。
- 规则提交就是主目录的 HEAD，与主分支叫什么无关。启用任务目录后（worktree = true，T-107）是目标分支的提交，主目录不在目标分支上就读不了。
- 读不到、格式不对就抛 NexusError，不退回去读工作区。工作区里的文件只用来提示「还没提交」「有未提交改动」，内容不采用。
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass

from nexus.db import NexusError
from nexus.gitops import Git

FLOW, AUTO, NOTIFY = ".nexus/flow.toml", ".nexus/auto.toml", ".nexus/notify.toml"
TEMPLATE = ".nexus/auto/{}.md"  # 提示词模板：review、implement、first
FILES = (FLOW, AUTO, *map(TEMPLATE.format, ("review", "implement", "first")), NOTIFY)
# git 的分支名规则（git check-ref-format），远程名也用它：不能以 - 开头，不能有 ..、@{、//、空白和 ~^:?*[\，每一段不能以 . 开头或以 .lock 结尾
NAME = re.compile(r"(?![-/])(?!(HEAD|@)$)(?!.*(\.\.|@\{|//))(?!(.*/)?\.)(?!.*\.lock(/|$))[^\x00-\x20\x7f~^:?*\[\\]+(?<![/.])")
PENDING = "还没提交，提交后才生效"
CACHE_MAX = 256
_cache: dict[tuple[str, str, str], bytes | None] = {}  # (目录, 提交号, 路径) → 内容：同一个提交的内容不会变，不用失效


class NoCommit(NexusError):
    """拿不到 HEAD：通常是一个提交都没有。"""


@dataclass(frozen=True)
class Flow:
    worktree: bool = False  # false：任务共用主目录；true：新任务用自己的任务目录
    mode: str = "solo"  # solo 个人模式；team 团队模式
    target: str = "main"  # 目标分支
    remote: str = "origin"  # 只有团队模式用


def show(git: Git, commit: str, rel: str) -> bytes | None:
    """提交 commit 里 rel 的内容，没有这个文件返回 None。按提交号缓存：看板反复刷新时不重复启动 git。出错不缓存，抛 NexusError。"""
    key = (str(git.project), commit, rel)
    if key not in _cache:
        entry = git._run("ls-tree", "-z", commit, "--", rel).decode("utf-8", "replace")  # 「<mode> <type> <sha>\t<path>」
        if entry and entry.split(" ")[0] not in ("100644", "100755"):
            raise NexusError(f"提交 {commit[:12]} 里的 {rel} 不是普通文件")
        raw = git._run("show", "--no-textconv", f"{commit}:./{rel}") if entry else None
        if len(_cache) >= CACHE_MAX:
            _cache.clear()
        _cache[key] = raw
    return _cache[key]


@dataclass(frozen=True)
class Rules:
    """一次读取用的规则：所有文件都来自同一个提交。"""
    git: Git
    commit: str
    flow: Flow = Flow()

    def text(self, rel: str) -> str | None:
        try:
            return None if (raw := show(self.git, self.commit, rel)) is None else raw.decode("utf-8")
        except ValueError as e:
            raise NexusError(f"读不了提交 {self.commit[:12]} 里的 {rel}（{e}）") from None

    def toml(self, rel: str) -> dict | None:
        try:
            return None if (text := self.text(rel)) is None else tomllib.loads(text)
        except ValueError as e:
            raise NexusError(f"读不了提交 {self.commit[:12]} 里的 {rel}（{e}）：不是合格的 TOML，请修好并提交") from None

    def absent(self, rel: str, why: str) -> str:
        """已提交的版本里没有 rel 时的原因：工作区里有就是还没提交，否则是 why。"""
        return f"{rel} {PENDING}（文件只在工作区里有）" if os.path.lexists(self.git.project / rel) else why

    def notes(self) -> list[str]:
        """工作区里和规则提交不同的配置文件，只供显示。直接比较内容，不启动 git；换行符不同不算改动。"""
        out = []
        for rel in FILES:
            try:
                raw, path = show(self.git, self.commit, rel), self.git.project / rel
                now = path.read_bytes() if os.path.lexists(path) else None
            except (NexusError, OSError) as e:
                out.append(f"{rel} 无法比较（{e}）")
                continue
            if raw is None and now is not None:
                out.append(f"{rel} {PENDING}")
            elif raw is not None and (now is None or now.replace(b"\r\n", b"\n") != raw.replace(b"\r\n", b"\n")):
                out.append(f"{rel} 有未提交改动，用的仍是已提交的版本")
        return out


def rules(git: Git) -> Rules:
    """定下规则提交并校验 flow.toml。传入工作目录的 git 时也按主目录算：任务分支里改的规则不采用。"""
    main = git if git.project == git.main else type(git)(git.main)
    try:
        head = main.head()
    except NexusError as e:
        raise NoCommit(str(e)) from None
    flow = _parse(Rules(main, head).toml(FLOW))
    if flow.worktree and target_commit(main, flow.target) != head:
        return rules(main)  # 刚读完 HEAD 又有新提交：整个重读，不混用两个版本
    return Rules(main, head, flow)


def current(main: Git) -> Flow:
    """主目录 HEAD 里的流程配置，不管主目录在不在目标分支上。给看板刷新和领取任务用：提交号直接从 .git 里的文件读，
    同一个提交只在第一次读 flow.toml 时启动 git。认不出提交号时（.git 不是目录、引用换了存法等）才问 git。"""
    folder = main.project / ".git"
    try:
        head = (folder / "HEAD").read_text(encoding="utf-8").strip()
        if (ref := head.removeprefix("ref: ")) != head:
            if (folder / ref).is_file():
                head = (folder / ref).read_text(encoding="utf-8").strip()
            else:
                packed = (folder / "packed-refs").read_text(encoding="utf-8").splitlines()  # 「<提交号> <引用>」
                head = next((line.split(" ")[0] for line in packed if line.endswith(f" {ref}")), "")
    except (OSError, ValueError):
        head = ""
    return _parse(Rules(main, head if re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", head) else main.head()).toml(FLOW))


def _parse(data: dict | None) -> Flow:
    """校验 flow.toml。None（没有这个文件）和没写的键用默认值；有任何问题都抛 NexusError。"""
    table = (data or {}).get("flow", {})
    if extra := sorted(set(data or {}) - {"flow"}):
        raise NexusError(f"{FLOW} 只能写 [flow] 这一段，多了：{'、'.join(extra)}。")
    if not isinstance(table, dict):
        raise NexusError(f"{FLOW} 的 flow 必须是一段 [flow]。")
    if extra := sorted(set(table) - set(Flow.__dataclass_fields__)):
        raise NexusError(f"{FLOW} 的 [flow] 只能写 worktree、mode、target、remote，多了：{'、'.join(extra)}。")
    flow = Flow(**table)
    if type(flow.worktree) is not bool:
        raise NexusError(f"{FLOW} 的 worktree 必须是 true 或 false（不加引号）。")
    if flow.mode not in ("solo", "team"):
        raise NexusError(f'{FLOW} 的 mode 只能是 "solo" 或 "team"。')
    for key, what in (("target", "分支名"), ("remote", "远程名")):
        value = getattr(flow, key)
        if not (isinstance(value, str) and NAME.fullmatch(value)):
            raise NexusError(f"{FLOW} 的 {key}={value!r:.80} 无效：必须是一个合法的{what}。")
    if flow.mode == "team":
        raise NexusError(f'{FLOW} 的 mode = "team"（团队模式）还没有实现，请改回 "solo"。')
    return flow


def target_commit(git: Git, target: str) -> str:
    """目标分支的提交号，启用任务目录后就是规则提交。主目录必须正在目标分支上，Nexus 不替人切换。git 要指向主目录。"""
    try:
        now = git._text("symbolic-ref", "-q", "HEAD").strip()
    except NexusError:  # 游离的 HEAD 时 git 以非零退出
        now = ""
    if now != f"refs/heads/{target}":
        where = f"在分支 {now.removeprefix('refs/heads/')} 上" if now else "没有检出任何分支"
        raise NexusError(f"主目录现在{where}，不在目标分支 {target} 上：请先切换到 {target}，RelayTern 不替你切换。")
    try:
        return git._text("rev-parse", "--verify", f"refs/heads/{target}^{{commit}}").strip()
    except NexusError as e:
        raise NexusError(f"目标分支 {target} 还没有提交，或者读不到它（{e}）。") from None
