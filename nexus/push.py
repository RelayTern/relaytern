"""看板「推送」（T-035，SPEC 第 5 节「一键推送」、第 6 节）。

nexus 里第二个、也是最后一个执行 git 写操作的地方，只有这一条（CONFIRMED.md T-035 裁定）：
  git -c push.followTags=false push --porcelain --recurse-submodules=no <远程名> refs/heads/<当前分支>:refs/heads/<上游分支>
远程名和上游分支取自 branch.<当前分支>.remote / .merge；环境见 _env()。保留 pre-push 钩子；不同步远程、不合并、不重试；不读取、不保存凭据，
返回给看板的文字先脱敏（_safe）。status / preview 只读、不联网（preview 只用 gh 只读 GET 查可见性）。推送前重新做前置检查；和 T-034 共用 commit._lock。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from typing import Any

from pydantic import BaseModel

from nexus import commit, exe as lookup, integrity
from nexus.chat import agents
from nexus.db import VIA, Denied, NexusError
from nexus.gitops import Git

TIMEOUT, GH_TIMEOUT = 120, 15  # 推送、gh 查询的超时（秒）
MAX_COMMITS, MAX_FILES, OUT_MAX = 100, 200, 2000
HEADS = "refs/heads/"
REPO = re.compile(r"(?=[A-Za-z0-9-]{1,39}/)[A-Za-z0-9]+(-[A-Za-z0-9]+)*/(?!\.\.?$)[A-Za-z0-9._-]{1,100}")  # owner/name，同 auto/notify.py
GITHUB = re.compile(r"(?:git@github\.com:|ssh://git@github\.com/|https://(?:[^/@]+@)?github\.com/)([^/]+/[^/]+?)(?:\.git)?/?", re.I)
USERINFO = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^/@\s]+@", re.I)  # 地址里的用户信息（可能含密码或令牌）
TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})")  # GitHub 令牌
REJECTED = "远程拒绝了推送（可能有本地没有的新提交），请在命令行处理"
_text = lambda out, err: ((out or b"") + b"\n" + (err or b"")).decode("utf-8", "replace").strip()  # noqa: E731
CHANGED = "推送目标（分支、远程地址、上游分支）或要推送的提交在打开确认框之后变了，请关掉确认框重新打开"
MOVED = "推送地址变了，请重新预览"  # gh 查询之后、推送之前再读一次推送地址，和确认时的不一致（或读不到）
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # 有效的提交号（SHA-1 / SHA-256）


class PushIn(BaseModel):
    confirmed: Any = False  # 只认 JSON true（不让 pydantic 把 "true"、1 转成 True）
    public_ok: Any = False
    target: Any = None  # preview 返回的 target：人在确认框里看到的目标和提交，推送时必须一致


def _try(git: Git, *args: str) -> str | None:
    """只读查询；git 退出码非 0（如配置项不存在、引用不存在）时返回 None。"""
    try:
        return git._text(*args).strip()
    except NexusError:
        return None


def _state(git: Git) -> dict:
    """前置检查 1–4（只读、不联网）。另带内部用的 track（本地的远程跟踪分支）和 problems。"""
    s: dict = {"branch": None, "remote": None, "upstream": None, "ahead": 0, "behind": 0, "track": None, "problems": []}
    out = s["problems"]
    try:
        lookup.git(git.project)
    except NexusError as e:  # _try 不区分失败原因：git 找不到或不可信时先说明，不误报成 detached HEAD
        out.append(str(e))
        return s
    ref = _try(git, "symbolic-ref", "-q", "HEAD")
    if not ref or not ref.startswith(HEADS):
        out.append("当前不在任何分支上（detached HEAD），请在命令行切换到要推送的分支")
        return s
    b = s["branch"] = ref[len(HEADS):]
    remote, merge = _try(git, "config", "--get", f"branch.{b}.remote"), _try(git, "config", "--get", f"branch.{b}.merge")
    s["remote"] = remote
    if not remote or remote == "." or remote.startswith("-") or not merge or not merge.startswith(HEADS):
        out.append(f"分支 {b} 没有设置上游远程分支（branch.{b}.remote / branch.{b}.merge），请在命令行设置")
        return s
    s["upstream"] = up = merge[len(HEADS):]
    if _try(git, "config", "--type=bool", "--get", f"remote.{remote}.mirror") == "true":
        out.append(f"远程 {remote} 设置了镜像推送（remote.{remote}.mirror），不能在看板上推送")
    track = (_try(git, "for-each-ref", "--format=%(upstream)", ref) or "").split("\n")[0]
    counts = _try(git, "rev-list", "--left-right", "--count", f"{track}...HEAD") if track else None
    if not counts:
        out.append(f"本地没有 {remote}/{up} 的远程跟踪分支，无法比较，请在命令行处理")
        return s
    s["track"] = track
    s["behind"], s["ahead"] = (int(x) for x in counts.split())
    if s["ahead"] == 0:
        out.append("没有要推送的提交")
    if s["behind"]:
        out.append(f"按本地记录，{remote}/{up} 有 {s['behind']} 个本地没有的提交，请先在命令行拉取并合并")
    return s


def _public(s: dict) -> dict:
    return {**{k: s[k] for k in ("branch", "remote", "upstream", "ahead", "behind")}, "problem": "；".join(s["problems"]) or None}


def status(git: Git) -> dict:
    """看板徽标用：{branch, remote, upstream, ahead, behind, problem}。只读、不联网。"""
    return _safe(_public(_state(git)))


def _safe(x: Any) -> Any:
    """返回给浏览器的一切文字（字符串，或 dict / list 里的字符串）先脱敏：地址里的用户信息和 GitHub 令牌显示为 ***。
    branch.<分支>.remote 等配置值本身也可能是带密码的地址，原始值只用于内部判断和 git 参数；git / 钩子 / gh 输出先脱敏再截断。"""
    if isinstance(x, dict):
        return {k: _safe(v) for k, v in x.items()}
    return [_safe(v) for v in x] if isinstance(x, list) else TOKEN.sub("***", USERINFO.sub(r"\1***@", x)) if isinstance(x, str) else x


def parse_github(url: str) -> str | None:
    """git@github.com:owner/repo(.git) 或 https://github.com/owner/repo(.git) → owner/repo；其他返回 None。"""
    m = GITHUB.fullmatch(url.strip())
    return m.group(1) if m and REPO.fullmatch(m.group(1)) else None


def visibility(git: Git, urls: list[str]) -> tuple[str, str]:
    """("private" | "public" | "unknown", 中文原因)。只在远程是 github.com 时用 gh 只读查询。"""
    if len(urls) != 1:
        return "unknown", "远程有多个推送地址，无法确认" if urls else "没有远程地址"
    if not (name := parse_github(urls[0])):
        return "unknown", "远程地址不是 github.com 的仓库地址（或解析不出 owner/repo），无法查询"
    exe, problem = agents.locate("gh", (git.project,))  # 与 auto/notify.py 同一套解析
    if problem or not exe:
        return "unknown", problem or "找不到 gh 命令（GitHub 官方命令行），无法查询"
    env = {k: v for k, v in os.environ.items() if k != "GH_HOST"}  # 只查 github.com，不跟随 GH_HOST 指向别的主机
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1")
    try:
        p = subprocess.run([exe, "api", "--hostname", "github.com", f"repos/{name}", "--jq", ".private"], cwd=git.project,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=GH_TIMEOUT, env=env)
    except (subprocess.TimeoutExpired, OSError) as e:
        return "unknown", f"gh 查询 {name} 超过 {GH_TIMEOUT} 秒" if isinstance(e, subprocess.TimeoutExpired) else f"无法运行 gh：{e}"
    ans = p.stdout.decode("utf-8", "replace").strip()
    if p.returncode == 0 and ans in ("true", "false"):
        return ("private", f"GitHub 仓库 {name} 是私有的") if ans == "true" else ("public", f"GitHub 仓库 {name} 是公开的")
    err = _safe((p.stderr or p.stdout or b"").decode("utf-8", "replace").strip())[-300:]
    return "unknown", f"gh 查询 {name} 失败（退出码 {p.returncode}，可能没装好、没登录或没有权限）：{err or '无输出'}"


def preview(git: Git) -> dict:  # 确认框用（只读），已脱敏
    return _safe(_preview(git))


def _preview(git: Git) -> dict:
    """status 加 remote_url、commits、files、visibility，problems 为空才允许推送。原始值，只给 _push 内部用。"""
    s = _state(git)
    problems = s["problems"]
    out = {**_public(s), "remote_url": None, "commits": [], "more_commits": 0, "files": [], "more_files": 0,
           "visibility": "unknown", "visibility_reason": "没有远程地址", "problems": problems}
    urls: list[str] = []
    if s["upstream"]:
        urls = (_try(git, "remote", "get-url", "--push", "--all", s["remote"]) or "").splitlines()
        out["remote_url"] = "\n".join(urls) or None
        if not urls:
            problems.append(f"找不到远程 {s['remote']} 的地址（git remote get-url），请在命令行检查")
        out["visibility"], out["visibility_reason"] = visibility(git, urls)
    if s["track"]:
        try:
            log = git._text("log", f"-n{MAX_COMMITS}", "--format=%h%x09%s", f"{s['track']}..HEAD")
            files = integrity._split(git._run("diff", "--name-only", "-z", s["track"], "HEAD"))
        except NexusError as e:  # 和推送失败一样：中文原因 + 先脱敏再截断的最后 2000 字
            raise NexusError(f"读取要推送的提交或文件失败，没有执行推送，请在命令行检查。git 输出：\n{_safe(str(e))[-OUT_MAX:]}") from None
        out["commits"] = [dict(zip(("hash", "subject"), line.split("\t", 1))) for line in log.splitlines() if line]
        out["more_commits"] = max(0, s["ahead"] - len(out["commits"]))
        out["files"], out["more_files"] = files[:MAX_FILES], max(0, len(files) - MAX_FILES)
    heads = (_try(git, "rev-parse", "HEAD", *([s["track"]] if s["track"] else [])) or "").split()
    if s["track"] and not (len(heads) == 2 and all(OID.fullmatch(h) for h in heads)):  # 读不到就无法确认要推送哪些提交
        problems.append(f"读取不到 HEAD 或远程跟踪分支 {s['remote']}/{s['upstream']} 的有效提交号，请在命令行检查")
    seen = [s["branch"], s["remote"], s["upstream"], *urls, *heads]  # 目标 + 要推送的提交范围（HEAD、远程跟踪分支）
    out["target"] = hashlib.sha256("\0".join(x or "" for x in seen).encode("utf-8")).hexdigest()
    out["problem"] = "；".join(problems) or None
    return out


def _env(git: Git) -> dict:
    """需要输入密码或登录时直接失败、不卡住（GIT_ASKPASS 为空：不再调用 core.askPass / SSH_ASKPASS）；已有的自定义 ssh 命令不覆盖。"""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_ASKPASS": "", "SSH_ASKPASS_REQUIRE": "never"}
    if not any(k in os.environ for k in ("GIT_SSH_COMMAND", "GIT_SSH")) and _try(git, "config", "--get", "core.sshCommand") is None:
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return env


def push(git: Git, confirmed: Any, public_ok: Any, target: Any) -> dict:
    if not commit._lock.acquire(blocking=False):  # 和 T-034 的提交共用一把锁
        raise NexusError("另一个提交或推送正在进行；请等它结束后再试。")
    try:
        return _push(git, confirmed, public_ok, target)
    finally:
        commit._lock.release()


def _push(git: Git, confirmed: Any, public_ok: Any, target: Any) -> dict:
    p = _preview(git)  # 重新做前置检查 1–4，不用确认框里的结果（原始值：用于 git 参数和比对 target）
    problems = list(p["problems"]) + ([] if target == p["target"] else [CHANGED])
    if confirmed is not True:
        problems.append("没有勾选「我已确认要推送这些提交」")
    if p["visibility"] != "private" and (via := VIA.get()):  # 有推送授权的专用密钥也只能推到确认是私有的仓库（T-135），勾选不算
        why = f"仓库不是私有（{p['visibility_reason']}），「{via.name}」只能推送到确认是私有的仓库，要由本人来推"
        if not problems:  # 只差这一条，本人就能推：记进「等你确认」（T-136）
            raise Denied(_safe(f"不能推送：{why}。没有执行推送。"), ["仓库没有确认是私有的"])
        problems.append(why)
    elif p["visibility"] != "private" and public_ok is not True:
        problems.append(f"仓库不是私有（{p['visibility_reason']}），没有勾选「仓库不是私有（或无法确认），仍然推送」")
    if problems:
        raise NexusError(_safe("不能推送：" + "；".join(problems) + "。没有执行推送。"))
    now = _try(git, "remote", "get-url", "--push", "--all", p["remote"])  # gh 查询可能很慢：推送前按远程名再读一次实际地址
    if now is None or now.splitlines() != (p["remote_url"] or "").splitlines():
        raise NexusError(f"{MOVED}。没有执行推送。")
    argv = [lookup.git(git.project), "-c", "push.followTags=false", "push", "--porcelain", "--recurse-submodules=no",
            p["remote"], f"{HEADS}{p['branch']}:{HEADS}{p['upstream']}"]
    try:
        r = subprocess.run(argv, cwd=git.project, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT, env=_env(git))
    except subprocess.TimeoutExpired as e:
        out = _safe(_text(e.stdout, e.stderr))[-OUT_MAX:]  # 先脱敏再截断
        raise NexusError(f"git push 超过 {TIMEOUT} 秒未完成（可能在等待登录或网络），没有重试" +
                         (f"。已捕获的输出：\n{out}" if out else "")) from None
    except OSError as e:
        raise NexusError(f"无法运行 git：{e}") from None
    full = _text(r.stdout, r.stderr)
    if r.returncode or any(line.startswith("!") for line in r.stdout.decode("utf-8", "replace").splitlines()):
        why = REJECTED if "rejected]" in full else "推送失败，没有重试，请在命令行处理"  # 按完整输出判断，只返回末尾
        raise NexusError(f"{why}。git 输出：\n{_safe(full)[-OUT_MAX:] or f'git 退出码 {r.returncode}'}")
    return {**status(git), "pushed": p["ahead"]}
