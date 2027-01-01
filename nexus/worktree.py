"""任务目录 <主目录>-wt/T-xxx 和体检目录 <主目录>-wt/_check 的建立、清理（T-101，SPEC 第 6 节，docs/design/github-flow.md 1.2、1.3）。
第三个执行 git 写操作的模块，只有这四种（CONFIRMED.md G3 裁定），不加 --force，不运行 hooks：
  worktree add -b task/T-xxx <路径> <提交号>、worktree add --detach <路径> <提交号>、worktree remove <路径>、branch -d task/T-xxx
路径、分支名、提交号都在这里生成；体检目录由 auto/health.py 使用，任务目录由 prepare 建立：人在看板上点「准备工作目录」（T-107），或者调度器在自动开工之前（T-108）。
不该清理时抛 NexusError，删不掉（多半是被占用）时返回「待清理」，可以再试。只读的 git_for()（T-104）给出任务该用哪个目录，look()（T-105）记下一个目录现在的样子。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

from nexus import db, exe, flow
from nexus.db import NexusError
from nexus.gitops import TIMEOUT, Git

Busy = type("Busy", (NexusError,), {})  # 另一个提交、合并、清理等操作正拿着锁：什么都没做，等一会儿再试就行（T-108）


class Repo(Git):
    def _run(self, *args: str, flags: tuple[str, ...] = (), timeout: int = TIMEOUT) -> bytes:
        argv = [exe.git(self.project, self.main), "-c", "core.quotepath=false", "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-c", "status.showUntrackedFiles=all", *flags, *args]
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "NEXUS_HOOKS": "false"}
        try:
            p = subprocess.run(argv, cwd=self.project, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=env)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise NexusError(f"git {args[0]} 无法运行或超时：{e}") from None
        if p.returncode:
            raise NexusError(f"git {' '.join(args[:2])} 失败：{p.stderr.decode('utf-8', 'replace').strip()[-2000:]}")
        return p.stdout

    def write(self, *args: str) -> None:
        """git 2.54 起 hook 也能写在配置里（hook.<名称>.command），core.hooksPath 关不掉，要逐个关。大仓库检出、删除可能很慢。"""
        keys = self._text("config", "--null", "--name-only", "--list").split("\0")  # hook.<名称>.<选项>
        names = {k[5:].rpartition(".")[0] for k in keys if k.startswith("hook.")} - {""}
        self._run(*args, flags=tuple(f"--config-env=hook.{n}.enabled=NEXUS_HOOKS" for n in names), timeout=600)

    def entry(self, path: Path | None = None) -> dict | None:
        """path 的登记，没有返回 None。不传 path 时返回主工作目录（总是第一条）。"""
        blocks = self._text("worktree", "list", "--porcelain", "-z").split("\0\0")
        items = [dict(line.partition(" ")[::2] for line in b.split("\0") if line) for b in blocks if b.strip("\0")]
        return next((e for e in items if path is None or exe._key(e["worktree"]) == exe._key(path)), None)

    def vacant(self, path: Path) -> None:
        entry, there = self.entry(path), os.path.lexists(path)
        why = ("已经存在" if there else "目录已经没了") + ("，git 里还有它的登记" if entry else "")
        if entry or there:
            raise NexusError(f"{path} {why}，没有新建，也没有覆盖；请先清理，或人工看过内容后移走，再重新建立。")

    def add(self, undo, path: Path, *args: str) -> None:
        try:
            self.write("worktree", "add", *args)
        except NexusError as e:  # 清掉已经建出来的部分，清不掉的写明
            try:
                undo()
            except (NexusError, OSError) as left:
                e = f"{e}\n留下的部分没有清掉：{left}"
            raise NexusError(f"没有建成 {path}：{e}") from None

    def owns(self, path: Path, entry: dict | None) -> bool:
        """path 确实是这个仓库登记的工作目录，没有被换成别的仓库。"""
        ask = ("rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel")
        return bool(entry) and {*map(exe._key, Repo(path, self.main)._text(*ask).splitlines())} == {exe._key(self.main / ".git"), exe._key(path)}

    def confirm(self, path: Path, entry: dict | None) -> None:
        if not self.owns(path, entry):
            raise NexusError(f"{path} 还在，但不是这个仓库登记的工作目录，没有清理；请人工确认后删掉目录，再清理一次。")

    def unsaved(self) -> list[str]:
        """未提交的改动、未跟踪的文件、子模块，以及用索引标记藏起来的文件（assume-unchanged，或 skip-worktree 但文件还在）。"""
        status = self._text("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none", "--no-renames")
        out = [f"{'未跟踪' if s[:2] == '??' else '未提交'} {s[3:]}" for s in status.split("\0") if s]
        for line in filter(None, self._text("ls-files", "-z", "-s", "-v").split("\0")):  # 「<标记> <mode> <sha> <stage>\t<路径>」
            info, _, rel = line.partition("\t")
            hidden = info[0].islower() or info[0] == "S" and os.path.lexists(self.project / rel)
            if hidden or info[2:8] == "160000":
                out.append(f"{'索引标记' if hidden else '子模块'} {rel}")
        return out


def _place(repo: Repo, name: str) -> tuple[Path, Path, Path | None]:
    """(<主目录>-wt/<name>, 旁边的 <name>.nexus, 路径上的第一个链接或目录联接)。"""
    path = repo.main.with_name(repo.main.name + "-wt") / name
    side = path.with_name(name + ".nexus")
    return path, side, next((p for p in (side, path, *path.parents) if p.is_symlink() or p.is_junction()), None)


@contextmanager
def _open(git: Git, name: str):
    """取得和提交、推送共用的锁，确认主目录是仓库根目录、位置不经过链接。给出 (git, <主目录>-wt/<name>, 旁边的 <name>.nexus)。"""
    from nexus import commit  # commit 会带上 scheduler 等模块；领取任务（MCP 服务）只用 git_for，不需要它们
    if not commit._lock.acquire(blocking=False):
        raise Busy("另一个提交、推送或独立目录操作正在进行；请等它结束后再试。")
    try:
        repo = Repo(os.path.abspath(git.main))
        if exe._key((top := repo.entry())["worktree"]) != exe._key(repo.main) or "bare" in top or not repo.main.name:
            raise NexusError(f"{repo.main} 不是仓库根目录（git 的主工作目录是 {top['worktree']}），不能建立或清理独立目录。")
        path, side, link = _place(repo, name)
        if link:
            raise NexusError(f"{link} 是链接或目录联接，独立目录不能经过它，没有做任何改动；请人工检查。")
        yield repo, path, side
    except OSError as e:
        raise NexusError(f"读写独立目录失败：{e}") from None
    finally:
        commit._lock.release()


def record(dbp: Path, task_id: int | str) -> dict | None:
    """任务的独立目录记录（task_git 表）。没有记录的任务就是在主目录里做，返回 None。"""
    with db._read(dbp) as conn:
        row = conn.execute("SELECT * FROM task_git WHERE task_id=?", (db._task(conn, db.parse_id(task_id))["id"],)).fetchone()
    return dict(row) if row else None


def git_for(dbp: Path, git: Git, task_id: int | str) -> Git:
    """任务在哪个目录里做，就返回指向哪个目录的 Git（T-104）：没有 task_git 记录时原样返回传入的（主目录），有记录时返回任务目录的。
    看板、MCP 服务和自动流转都用它（多数经过 db.py）。目录和记录、git 登记、任务分支有一项对不上就抛 db.Moved，绝不退回主目录。"""
    if not (row := record(dbp, task_id)):
        return git
    key, main = db.fmt_id(row["task_id"]), Repo(os.path.abspath(git.main))
    (path, _, link), branch = _place(main, key), f"task/{key}"

    def moved(why: str) -> db.Moved:
        return db.Moved(f"{key} 的任务目录 {path} {why}。没有改用主目录，也没有改动任何文件；请人工检查，恢复原样后再试。")

    if link:
        raise moved(f"经过链接或目录联接 {link}")
    if row["branch"] != branch or exe._key(row["worktree"]) != exe._key(path):
        raise moved(f"和任务库里的记录（{row['worktree']}，分支 {row['branch']}）对不上")
    if not path.is_dir():
        raise moved("不见了")
    entry = main.entry(path)
    if not (path / ".git").is_file() or not main.owns(path, entry):  # 独立目录的 .git 是文件；换成了别的仓库时是目录
        raise moved("不是这个仓库登记的那个工作目录")
    now = Repo(path, main.main)._text("rev-parse", "--symbolic-full-name", "HEAD").strip() if entry.get("branch") else ""
    if {entry.get("branch"), now} != {f"refs/heads/{branch}"}:  # 登记的和目录里实际的都要看：两个独立目录可能被对调
        raise moved(f"现在不在任务分支 {branch} 上")
    return Git(path, git.main, git.name, branch, row["sync_commit"])


def look(git: Git, hidden=()) -> dict:
    """提交、分支、每处没提交的改动（连同大小和修改时间：改过的文件再改也看得出来）。hidden：git status 看不到、另外要看的路径。"""
    files, out = {}, git._text("status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    for code, rel in [(e[:2], e[3:]) for e in out.split("\0") if e] + [("!!", p) for p in hidden]:
        try:
            at = (s := os.lstat(git.project / rel)).st_mtime_ns, s.st_size
        except OSError:  # 已经删掉
            at = None
        files.setdefault(rel, (code, at))
    return {"head": git.head(), "branch": git._text("rev-parse", "--symbolic-full-name", "HEAD").strip(), "files": files}


def prepare(dbp: Path, git: Git, task_id: int | str) -> dict:
    """看板上的「准备工作目录」（T-107），调度器在自动开工之前也用它（T-108）：项目启用了任务目录、任务还没开始做，才建立。MCP 工具里没有。"""
    if not flow.rules(git).flow.worktree:
        raise NexusError(f"这个项目没有启用任务目录（{flow.FLOW} 的 worktree 不是 true），没有建立；任务在主目录里做。")
    return create_task(dbp, git, task_id, new=True)


def board(dbp: Path, git: Git, tasks: list[dict]) -> dict:
    """看板状态接口用（T-107，只读）：有没有启用任务目录、目标分支、现在不能准备的原因；给每个任务标上 prepare：现在能不能准备工作目录。"""
    out, have = {"worktree": False, "target": "", "problem": ""}, set()
    try:
        now = flow.current(git)  # 没启用时到此为止，不多启动 git
        out.update(worktree=now.worktree, target=now.target)
        if now.worktree:
            with db._read(dbp) as conn:
                have = {r[0] for r in conn.execute("SELECT task_id FROM task_git")}
            flow.target_commit(git, now.target)
    except (NexusError, OSError) as e:
        out["problem"] = str(e)
    for t in tasks:
        t["prepare"] = out["worktree"] and not out["problem"] and t["id"] not in have and db.unstarted(t)
    return out


def tip(main: Git, target: str) -> str:
    """目标分支现在的提交，给看板刷新用（T-113）：直接从 .git 里的文件读，认不出来（引用换了存法等）才问 git。"""
    loose, ref = main.main / ".git" / "refs" / "heads" / target, re.escape(f"refs/heads/{target}")
    try:  # packed-refs 每行是「<提交号> <引用>」
        text = (loose if loose.is_file() else main.main / ".git" / "packed-refs").read_text(encoding="utf-8")
    except (OSError, ValueError):
        text = ""
    return found[1] if (found := re.search(rf"^([0-9a-f]{{40,64}})( {ref})?$", text, re.M)) else flow.target_commit(main, target)


def create_task(dbp: Path, git: Git, task_id: int | str, new: bool = False) -> dict:
    """从目标分支现在的提交建立任务目录和任务分支，返回 task_git 记录。主目录必须正在目标分支上。new：任务必须还没开始做。"""
    with _open(git, key := db.fmt_id(db.parse_id(task_id))) as (repo, path, probe):
        if record(dbp, task_id):
            raise NexusError(f"{key} 已经有独立目录的记录，没有新建；要重建请先清理。")
        repo.vacant(path)
        branch = f"task/{key}"
        heads = repo._text("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/").split()
        if clash := [h for h in heads if h.casefold() in (branch.casefold(), "task")]:  # 有 task 分支时建不了 task/T-xxx
            raise NexusError(f"分支 {'、'.join(clash)} 已经存在，没有覆盖；请人工确认后改名或删除它。")
        start = flow.target_commit(repo, target := flow.rules(repo).flow.target)
        db.set_task_git(dbp, task_id, (str(path), branch, target, start), new)  # 先记录再建：中途断电也能用 clean_task 清理
        repo.add(lambda: _clean_task(repo, path, probe, dbp, task_id), path, "-b", branch, str(path), start)
        return record(dbp, task_id)


def create_check(git: Git) -> dict:
    """在主目录现在的 HEAD 上建立体检目录，不建分支。返回 {"worktree", "commit"}。"""
    with _open(git, "_check") as (repo, path, mark):
        head = repo.head()
        repo.vacant(path)
        path.parent.mkdir(exist_ok=True)
        mark.write_text(str(path), encoding="utf-8")  # 说明这个目录是 Nexus 建的，清理时要核对
        repo.add(lambda: _clean_check(repo, path, mark), path, "--detach", str(path), head)
        return {"worktree": str(path), "commit": head}


def clean_task(dbp: Path, git: Git, task_id: int | str) -> dict:
    """清理任务目录和已合并的任务分支。没合并的分支连同记录一起留下（branch_kept），合并后可以再清理一次。"""
    return _clean(git, db.fmt_id(db.parse_id(task_id)), _clean_task, dbp, task_id)


def clean_check(git: Git) -> dict:
    """删掉体检目录并注销登记。里面只是提交内容的副本和测试产物，不检查改动；没有体检目录时也算已清理。"""
    return _clean(git, "_check", _clean_check)


def _clean(git: Git, name: str, clean, *args) -> dict:
    with _open(git, name) as where:
        try:
            return {"status": "已清理", "reason": None, "branch_kept": clean(*where, *args)}
        except OSError as e:
            return {"status": "待清理", "reason": f"多半是有文件或目录被占用，关掉占用它的程序后再试：{e}", "branch_kept": None}


def _clean_task(repo: Repo, path: Path, probe: Path, dbp: Path, task_id: int | str) -> str | None:
    row, branch = record(dbp, task_id), f"task/{path.name}"
    if not row or row["branch"] != branch or exe._key(row["worktree"]) != exe._key(path):
        raise NexusError(f"{path.name} 没有独立目录的记录，或者记录的位置不是 {path}，没有清理。")
    if os.path.lexists(probe) and not os.path.lexists(path):
        os.rename(probe, path)  # 上次试改名后没能改回来
    entry = repo.entry(path)
    if entry and entry.get("branch") != f"refs/heads/{branch}":
        raise NexusError(f"{path} 现在不在分支 {branch} 上，没有清理；请人工检查里面的提交。")
    if os.path.lexists(path):
        repo.confirm(path, entry)
        if left := Repo(path, repo.main).unsaved():
            raise NexusError(f"{path} 里有还没提交的内容，没有清理（共 {len(left)} 项）：{'、'.join(left[:50])}")
        os.rename(path, probe)  # 里面有东西被占用时改不了名。不先试的话，git 会删掉一半并注销登记，之后就没法核对了
        os.rename(probe, path)
        for folder, dirs, _ in os.walk(path):  # 被忽略的目录联接（如 node_modules）只删联接本身：git 遇到它会删不干净
            for link in filter(os.path.isjunction, [os.path.join(folder, d) for d in dirs]):
                os.unlink(link)
    if entry:
        repo.write("worktree", "remove", str(path))
    if os.path.lexists(path):
        raise OSError(f"git 没有删完 {path}")
    try:
        if repo._run("for-each-ref", f"refs/heads/{branch}"):
            repo.write("branch", "-d", branch)
    except NexusError as e:
        return f"分支 {branch} 没有删，留着（多半是还没合并）：{e}"
    db.set_task_git(dbp, task_id, None)


def _clean_check(repo: Repo, path: Path, mark: Path) -> None:
    entry, there = repo.entry(path), os.path.lexists(path)
    if entry or there:
        made = mark.is_file() and mark.read_text(encoding="utf-8", errors="replace") == str(path)
        if not (made and entry and "detached" in entry):
            raise NexusError(f"{path} 不是 RelayTern 建的、已登记的体检目录，没有清理；请人工检查。")
        if os.path.lexists(path / ".git"):  # 没有 .git：上次删到一半，凭登记和标记继续删
            repo.confirm(path, entry)
        if there:
            shutil.rmtree(path, onexc=_writable)  # 遇到链接和目录联接只删它本身
        repo.write("worktree", "remove", str(path))  # 目录已经没了，这里只注销登记
    mark.unlink(missing_ok=True)


def _writable(func, name, exc: OSError) -> None:
    """Windows 上只读文件要先去掉只读属性才能删；还是删不掉就停下。"""
    if func not in (os.unlink, os.rmdir) or os.path.islink(name) or os.path.isjunction(name):
        raise exc
    os.chmod(name, 0o700)
    func(name)
